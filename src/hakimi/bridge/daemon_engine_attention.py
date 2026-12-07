# DynamicHakimiEngine mixins: study-group attention windows,
# unread restore after a restart, reply reviews and post-reply bookkeeping.
#
# Part of hakimi.bridge.bridge_daemon. It runs inside that module's namespace
# (bridge_daemon._load_parts) and is not imported on its own: names such as engine,
# BASE_DIR and load_config come from there, and tests patch them as bridge_daemon.<name>.


class StudyAttentionMixin:
    """DynamicHakimiEngine: study-group attention windows and unread restore."""

    def _study_attention_eligible(self, session_key, cfg, now, base=BASE_DIR):
        """Cheap scheduling prefilter; full reply-history checks remain at selection."""
        supplied = cfg.get("participation_policy", {})
        if not isinstance(supplied, dict):
            return False
        targets = supplied.get("study_attention_groups", [])
        if (not isinstance(targets, (list, tuple)) or len(targets) > 10000
                or session_key not in {f"group:{group}" for group in targets}
                or not cfg.get("lurker_schedule", {}).get("enable_random_window_peek", True)
                or self.unread_counts.get(session_key, 0) <= 0
                or now < self.cooldown_until.get(session_key, 0)
                or any(item["session_key"] == session_key for item in self.trigger_queue)):
            return False
        timestamps = self.recent_msg_timestamps.get(session_key, ())
        policy = _policy_and_context(session_key, timestamps[-1] if timestamps else 0, now, cfg)
        if policy is None or not policy["is_study"]:
            return False
        last_reply = self.last_replied_at.get(session_key, 0)
        if last_reply and now - last_reply < policy["study_min_reply_interval_seconds"]:
            return False
        path = Path(base) / "state" / "participation_state.json"
        try:
            # Reuse the policy's bounded checkpoint parsing and quota rules;
            # this path does not read outbox bodies or reserve an attempt.
            return not path.with_suffix(".lock").exists() and _within_budget(
                session_key, now, policy, _read_attempts(path, now))
        except (OSError, ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
            return False

    def arm_study_attention(self, session_key, cfg, received_at=None, *, now=None, base=BASE_DIR, immediate=False):
        if session_key in self.study_attention_deadlines:
            return False  # A later message must never postpone the first receipt.
        now = time.time() if now is None else now
        received_at = now if received_at is None else received_at
        if (type(received_at) not in (int, float) or not math.isfinite(received_at)
                or not 0 <= now - received_at <= 600
                or not self._study_attention_eligible(session_key, cfg, now, base)):
            return False
        remaining = 0 if immediate else max(0, STUDY_ATTENTION_SECONDS - (now - received_at))
        self.study_attention_deadlines[session_key] = time.monotonic() + remaining
        self.study_schedule_event.set()
        return True

    def clear_study_attention(self, session_key=None):
        if session_key is None:
            changed = bool(self.study_attention_deadlines)
            self.study_attention_deadlines.clear()
        else:
            changed = self.study_attention_deadlines.pop(session_key, None) is not None
        if changed:
            self.study_schedule_event.set()

    def next_study_attention_deadline(self, cfg, *, now=None, base=BASE_DIR):
        now = time.time() if now is None else now
        for session in list(self.study_attention_deadlines):
            if not self._study_attention_eligible(session, cfg, now, base):
                self.study_attention_deadlines.pop(session, None)
        return min(self.study_attention_deadlines.values(), default=None)

    def restore_recent_study_unread(self, cfg: dict, base=BASE_DIR, now=None):
        """Restore only validated study messages; never replay receive-side effects."""
        from hakimi.bridge.study_recovery import recover_study_messages
        now = time.time() if now is None else now
        recovery_cfg = cfg
        if adaptive_enabled(cfg):
            configured = set(cfg.get("group_weights", {}))
            for key in ("active_groups", "low_frequency_groups", "random_peek_groups"):
                configured.update(str(v) for v in cfg.get("bot_profile", {}).get(key, []))
            recovery_cfg = {**cfg, "participation_policy": {**cfg.get("participation_policy", {}),
                                                          "study_groups": sorted(configured)}}
        recovered = recover_study_messages(base, recovery_cfg, now, reply_watermarks=not adaptive_enabled(cfg))
        if not recovered:
            return 0
        count = 0
        for row in recovered["messages"]:
            session = row["session_key"]
            message_id = str(row["message_id"])
            event_key = (session, message_id)
            if event_key in RECENT_EVENT_IDS:
                continue
            if any(str(item.get("message_id")) == message_id
                   for item in self.context_windows.get(session, ())):
                continue
            message = {key: row[key] for key in
                       ("time", "message_id", "session_key", "user_id", "nickname", "text")}
            message["image_paths"] = []
            self.context_windows.setdefault(session, deque(maxlen=80)).append(message)
            self.msg_lookup[message_id] = message
            self.unread_counts[session] = self.unread_counts.get(session, 0) + 1
            self.recent_msg_timestamps.setdefault(session, deque(maxlen=20)).append(row["received_at"])
            self.window_interest_score[session] = min(0.5, self.window_interest_score.get(session, 0) + 0.1)
            self.window_hit_reasons[session] = ["重启恢复新鲜学习群未读"]
            self.last_msg_is_self[session] = False
            RECENT_EVENT_IDS[event_key] = row["received_at"]
            count += 1
        while len(self.msg_lookup) > 500:
            self.msg_lookup.pop(next(iter(self.msg_lookup)))
        while len(RECENT_EVENT_IDS) > 500:
            RECENT_EVENT_IDS.popitem(last=False)
        for session, at in recovered["last_replied_at"].items():
            self.last_replied_at[session] = max(self.last_replied_at.get(session, 0), at)
            if adaptive_enabled(cfg):
                state = self.conversation_scheduler.group(session)
                if not state.last_reply:
                    if state.at <= at:
                        self.conversation_scheduler.sent_reply(session, "", at)
                    else:
                        state.last_reply = at
        if adaptive_enabled(cfg):
            for row in recovered["messages"]:
                session = row["session_key"]
                if row["received_at"] > self.conversation_scheduler.group(session).last_offer:
                    mentioned = direct_attention({"raw_message": row["text"], "message_type": "group", "user_id": row["user_id"], "group_id": session.split(":",1)[1]}, cfg)
                    targets = re.findall(r"\[CQ:at,qq=([0-9]+)\]", row["text"])
                    self.conversation_scheduler.observe(session, row["text"], row["user_id"], row["message_id"], row["received_at"],
                        mentioned=mentioned, addressed_other=bool(targets) and not mentioned)
            self.study_schedule_event.set()
            self.recovered_unread_pending = self.recovered_unread_pending or count > 0
            return count
        for session in {row["session_key"] for row in recovered["messages"]}:
            self.arm_study_attention(session, cfg, now=now, base=base, immediate=True)
        self.recovered_unread_pending = self.recovered_unread_pending or count > 0
        return count

    def restore_listening_unread(self, now=None):
        """Recover only active listening windows from the existing local inbox."""
        now = time.time() if now is None else now
        scheduler = self.conversation_scheduler
        active = {key for key, state in scheduler.groups.items() if state.listen_round}
        if not active:return
        for row in (item for session in active for item in conversation_window_rows(
                session, scheduler.group(session).listen_started, now)):
            session, at = row.get("session_key"), row.get("received_at")
            if (session not in active or row.get("user_id") == "SELF" or type(at) not in (int, float)
                    or not 0 <= now-at <= 600):continue
            state = scheduler.group(session)
            if at <= state.listen_started:continue
            state.window_messages.append(dict(row))
            window = self.context_windows.setdefault(session, deque(maxlen=80))
            if str(row.get("message_id")) not in {str(item.get("message_id")) for item in window}:
                window.append(row)
                self.unread_counts[session] = self.unread_counts.get(session, 0)+1
            text = str(row.get("text", ""))
            scheduler.observe(session, text, str(row.get("user_id", "")), row.get("message_id", ""), at,
                mentioned=direct_attention({'raw_message':text,'message_type':'group',
                    'user_id':row.get('user_id'),'group_id':session.split(':',1)[1]}, load_config()),
                image=bool(row.get("image_paths")))
        self.study_schedule_event.set()


class ReplyBookkeepingMixin:
    """DynamicHakimiEngine: reply reviews and post-reply state."""

    def close_reply_review(self, session, delivering=False):
        try:
            from hakimi.curation.post_reply_review import close
            close(BASE_DIR,session,time.time(),delivering=delivering,
                  humans=list(self.context_windows.get(session, ())))
            self.reply_review_event.set()
        except Exception:
            report_fault(BASE_DIR,'post_reply_review',code='REVIEW_CLOSE_FAILED')

    def record_reply_review(self, session, receipt_id, text, message_id, trigger, now, targets):
        try:
            from hakimi.curation.post_reply_review import receipt
            receipt(BASE_DIR,session,receipt_id,text,message_id,trigger,now,
                    humans=list(self.context_windows.get(session, ())),target_ids=targets)
        except Exception:
            report_fault(BASE_DIR,'post_reply_review',code='REVIEW_RECEIPT_FAILED')

    def finish_reply_review(self, session, now,trigger_id=''):
        from hakimi.memory.voice_receipts import scoped_turn
        if scoped_turn(BASE_DIR,session,trigger_id):return
        try:
            from hakimi.curation.post_reply_review import delivery_finished
            state=self.conversation_scheduler.groups.get(session)
            delivery_finished(BASE_DIR,session,now,listening=bool(state and state.listen_round),
                              humans=list(self.context_windows.get(session, ())))
            self.reply_review_event.set()
        except Exception:
            report_fault(BASE_DIR,'post_reply_review',code='REVIEW_DELIVERY_FAILED')

    def mark_replied(self, session_key: str, cfg: dict, is_proactive: bool = False, *, reply_text="", message_id=None, trigger_id=""):
        now = time.time()
        source=self.conversation_scheduler.offer_sources.get(trigger_id,{})
        from hakimi.memory.voice_receipts import scoped_turn
        if adaptive_enabled(cfg) and reply_text and trigger_id and source.get('session')==session_key and not scoped_turn(BASE_DIR,session_key,trigger_id):
            try:
                from hakimi.memory.memory_store import store
                question=' '.join(self.msg_lookup[mid]['text'] for mid in source.get('message_ids',[])
                                  if mid in self.msg_lookup and self.msg_lookup[mid].get('session_key')==session_key)
                nodes=store(str(BASE_DIR)).dialogue_signature(session_key,trigger_id,question,reply_text,now)
                source['memory_nodes']=list(dict.fromkeys(nodes+source.get('memory_nodes',[])))[:6]
            except (OSError,sqlite3.Error) as exc:
                report_fault(BASE_DIR,'topic_memory',exc)
        if is_proactive and cold_settings(cfg).get('enable',False):
            try:
                cold_store(str(BASE_DIR)).sent(session_key,trigger_id,reply_text,message_id,cfg,now)
            except (OSError,sqlite3.Error) as exc:
                report_fault(BASE_DIR,'cold_topic_memory',exc)
        adaptive = adaptive_enabled(cfg)
        if adaptive:
            self.conversation_scheduler.sent_reply(session_key, reply_text, now, message_id, trigger_id, cfg=cfg)
        if adaptive or session_key.startswith('private:'):
            self.last_replied_at[session_key] = now
            self.last_any_wake_time = now
            self.last_msg_is_self[session_key] = True
            self.last_wake_info = None
            # Keep human messages that arrived while the model was generating.
            self.study_schedule_event.set()
            return
        if now - self.last_replied_at.get(session_key, 0) <= 120:
            self.active_streak_count[session_key] = self.active_streak_count.get(session_key, 0) + 1
        else:
            self.active_streak_count[session_key] = 1

        streak = self.active_streak_count[session_key]
        base_cd = cfg.get("lurker_schedule", {}).get("cooldown_per_group_seconds", 300)
        if streak >= 3:
            cd = base_cd + random.randint(0, 240)
            self.cooldown_until[session_key] = now + cd
            self.active_streak_count[session_key] = 0
            print(f"   [动态冷却] {session_key} 已连续互动 {streak} 回合，进入 {cd}s 潜水冷却期~")
        else:
            self.cooldown_until[session_key] = now + 12

        self.last_replied_at[session_key] = now
        self.last_msg_is_self[session_key] = True
        self.last_any_wake_time = now
        self.last_wake_info = None

        pro_cfg = cfg.get("lurker_schedule", {}).get("proactive_topic", {})
        self.next_proactive_threshold = random.uniform(
            pro_cfg.get("min_global_idle_seconds", 2400),
            pro_cfg.get("max_global_idle_seconds", 4800),
        )
        self.pending_feedback[session_key] = {
            "time": now,
            "msgs_since": 0,
            "is_proactive": is_proactive,
        }
        self.clear_unread(session_key)
