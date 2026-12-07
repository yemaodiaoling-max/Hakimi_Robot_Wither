# DynamicHakimiEngine: per-session context windows, message scoring,
# the wake trigger queue and peek/proactive session selection.
#
# Part of hakimi.bridge.bridge_daemon. It runs inside that module's namespace
# (bridge_daemon._load_parts) and is not imported on its own: names such as engine,
# BASE_DIR and load_config come from there, and tests patch them as bridge_daemon.<name>.


class DynamicHakimiEngine(StudyAttentionMixin, ReplyBookkeepingMixin):
    def __init__(self):
        self.context_windows: dict[str, deque] = {}
        self.msg_lookup: dict[str, dict] = {}
        self.recent_msg_timestamps: dict[str, deque] = {}
        self.unread_counts: dict[str, int] = {}
        self.window_interest_score: dict[str, float] = {}
        self.window_hit_reasons: dict[str, list[str]] = {}

        # 动态阈值与状态追踪
        self.group_score_threshold: dict[str, float] = {}
        self.cooldown_until: dict[str, float] = {}
        self.last_replied_at: dict[str, float] = {}
        self.active_streak_count: dict[str, int] = {}
        self.last_msg_is_self: dict[str, bool] = {}

        self.last_any_wake_time: float = time.time()
        self.next_proactive_threshold: float = random.uniform(2400, 4800)

        self.last_wake_info: dict | None = None
        self.pending_feedback: dict[str, dict] = {}
        self.recovered_unread_pending = False
        self.fast_peek_event = asyncio.Event()
        self.study_schedule_event = asyncio.Event()
        self.study_attention_deadlines: dict[str, float] = {}
        self.conversation_scheduler = ConversationScheduler()
        self.reply_review_event = asyncio.Event()
        self.conversation_scheduler.on_window_closed = self.close_reply_review
        # 待消费唤醒队列（避免多群并发唤醒丢失）
        self.trigger_queue: deque[dict] = deque()
        self.directed_turns: OrderedDict[tuple[str, str], dict] = OrderedDict()
        self.directed_sources: OrderedDict[tuple[str, str, str], dict] = OrderedDict()

    def get_group_weight_info(self, group_id: str, cfg: dict) -> dict:
        gw = cfg.get("group_weights", {}).get(group_id, {})
        return {
            "name": gw.get("name", f"群{group_id}"),
            "weight": float(gw.get("weight", 0.35)),
            "min_score": float(gw.get("min_score", self.group_score_threshold.get(f"group:{group_id}", 0.20))),
            "theme": gw.get("theme", "日常闲聊、二次元、学习或游戏吐槽"),
        }

    def update_group_dynamic_params(self, group_id: str, weight_delta: float, score_thresh_delta: float, reason: str):
        try:
            cfg = load_config()
            gw_map = cfg.setdefault("group_weights", {})
            info = gw_map.setdefault(group_id, {
                "name": f"群{group_id}",
                "weight": 0.4,
                "min_score": 0.20,
                "theme": "日常群聊话题"
            })
            old_w = float(info.get("weight", 0.4))
            old_s = float(info.get("min_score", 0.20))
            ceiling = float(cfg.get("lurker_schedule", {}).get("adaptive_weight_ceiling", 1.5))
            new_w = round(max(0.10, min(ceiling, old_w + weight_delta)), 2)
            new_s = round(max(0.10, min(1.20, old_s + score_thresh_delta)), 2)
            info["weight"] = new_w
            info["min_score"] = new_s
            self.group_score_threshold[f"group:{group_id}"] = new_s
            save_config(cfg)
            print(f"   [动态参数自整定] 群 {group_id}({info.get('name')}): weight {old_w:.2f}->{new_w:.2f}, 唤醒门槛 {old_s:.2f}->{new_s:.2f} ({reason})")
        except Exception as e:
            print(f"动态调整参数出错: {e}")

    def record_and_score(self, event: dict, cfg: dict, clean_text: str | None = None,
                         image_paths: list[str] | None = None, memory_nodes=(),
                         addressed: bool | None = None) -> tuple[bool, list[str], str]:
        msg_type = event.get("message_type", "group")
        user_id = str(event.get("user_id", ""))
        self_id = str(event.get("self_id", cfg["bot_profile"].get("self_qq", bot_identity.SELF_QQ)))
        group_id = str(event.get("group_id", "")) if msg_type == "group" else "private"
        session_key = f"{msg_type}:{group_id if msg_type == 'group' else user_id}"

        active_groups = [str(g) for g in cfg["bot_profile"].get("active_groups", [])]
        ignored_groups = [str(g) for g in cfg["bot_profile"].get("ignored_groups", [])]
        if msg_type == "group":
            if active_groups and group_id not in active_groups:
                return False, ["非白名单群"], ""
            if group_id in ignored_groups:
                return False, ["黑名单忽略群"], ""
        elif not cfg["bot_profile"].get("allow_private_chat", True):
            return False, ["私聊已关闭"], ""

        raw_text = event.get("raw_message", "").strip()
        topic_cfg = cfg["topic_bias"]
        now = time.time()
        nickname = event.get("sender", {}).get("card") or event.get("sender", {}).get("nickname", f"QQ_{user_id}")
        msg_id = str(event.get("message_id", int(now * 1000)))
        if image_paths is None:
            image_paths = []
        if clean_text is None:
            clean_text = format_clean_message(raw_text, self_id, msg_id, self.msg_lookup, image_paths, session_key)

        reply_ref=re.search(r"\[CQ:reply,id=(-?\d+)\]",raw_text)
        reply_id=reply_ref[1] if reply_ref else ''
        msg_item = {
            "self_id":self_id,
            "direct_targets":sorted(set(re.findall(r"\[CQ:at,qq=(\d+)\]",raw_text))),
            "reply_to":reply_id,
            "reply_user_id":str(self.msg_lookup.get(reply_id,{}).get('user_id','')),
            "time": time.strftime("%H:%M:%S"),
            "received_at": RECENT_EVENT_IDS.get((session_key, str(event.get("message_id"))), now),
            "message_id": event.get("message_id", msg_id),
            "session_key": session_key,
            "user_id": user_id,
            "nickname": nickname,
            "text": clean_text,
            "image_paths": list(dict.fromkeys(image_paths)),
        }
        if event.get('qq_prior_messages'):
            # The attached excerpt travels with the mention. Only the actual message is scored and indexed.
            msg_item['qq_prior_messages'] = event['qq_prior_messages']
        self.msg_lookup[msg_id] = msg_item
        if len(self.msg_lookup) > 500:
            oldest_k = next(iter(self.msg_lookup))
            del self.msg_lookup[oldest_k]

        if session_key not in self.context_windows:
            self.context_windows[session_key] = deque(maxlen=80)
        self.context_windows[session_key].append(msg_item)
        window_state = self.conversation_scheduler.group(session_key)
        if window_state.window_collecting and msg_item["received_at"] > window_state.context_high_water:
            window_state.window_messages.append(dict(msg_item))
        self.unread_counts[session_key] = self.unread_counts.get(session_key, 0) + 1
        self.last_msg_is_self[session_key] = False

        if addressed is None:
            addressed = direct_attention(event, cfg)
        from hakimi.chat.bot_registry import cooling
        if cooling(BASE_DIR,user_id,now):return False,['机器人接话冷却，仅记录上下文'],clean_text
        ts_q = self.recent_msg_timestamps.setdefault(session_key, deque(maxlen=20))
        ts_q.append(now)
        msgs_in_60s = sum(1 for t in ts_q if now - t <= 60)

        if adaptive_enabled(cfg):
            reply_match = re.search(r"\[CQ:reply,id=(-?\d+)\]", raw_text)
            received_at = RECENT_EVENT_IDS.get((session_key, str(event.get("message_id"))), now)
            at_targets = re.findall(r"\[CQ:at,qq=([0-9]+)\]", raw_text)
            self.conversation_scheduler.observe(session_key, event.get('_voice_semantic') or clean_text, user_id, msg_id, received_at,
                mentioned=addressed, image=bool(image_paths), reply_to=reply_match.group(1) if reply_match else None,
                addressed_other=bool(at_targets) and not addressed,memory_nodes=memory_nodes)
            decision = self.conversation_scheduler.decide(session_key, cfg, now)
            self.conversation_scheduler.audit_decision(session_key, decision, now)
            self.window_interest_score[session_key] = decision.score
            self.study_schedule_event.set()
            instant = decision.mode == "mention"
            return instant, ["明确提问立即提交" if instant else "本地积累上下文，统一参与评分"], clean_text

        if msg_type == "private":
            return True, ["私聊即时唤醒"], clean_text
        if session_key in self.pending_feedback and msg_type == "group":
            fb = self.pending_feedback[session_key]
            fb["msgs_since"] += 1
            if addressed:
                self.update_group_dynamic_params(group_id, +0.03, -0.01, "发言后被明确提及")
                del self.pending_feedback[session_key]

        gw_info = self.get_group_weight_info(group_id, cfg) if msg_type == "group" else {"weight": 1.0, "min_score": 0.15}
        g_weight = gw_info["weight"]
        score_delta = 0.10 * g_weight
        reasons = []

        u_info = cfg["user_bias"].get("users", {}).get(user_id, {})
        u_bonus = u_info.get("prob_bonus", 0.0)
        if u_bonus != 0:
            score_delta += u_bonus * g_weight
            reasons.append(f"熟人[{nickname}]({u_bonus:+.2f})")

        for kw, kw_bonus in topic_cfg.get("favorite_keywords", {}).items():
            if kw.lower() in clean_text.lower():
                score_delta += kw_bonus * g_weight
                reasons.append(f"话题[{kw}](+{kw_bonus:.2f}×w{g_weight:.1f})")

        since_last_reply = now - self.last_replied_at.get(session_key, 0)
        can_peek = msg_type != "group" or group_id in {str(g) for g in cfg["bot_profile"].get("random_peek_groups", [])}
        streak = self.active_streak_count.get(session_key, 0)
        already_pending = (
            (self.last_wake_info and self.last_wake_info.get("session_key") == session_key)
            or any(item["session_key"] == session_key for item in self.trigger_queue)
        )
        if can_peek and 0 < since_last_reply <= 90 and streak < 3 and now >= self.cooldown_until.get(session_key, 0) and not already_pending:
            score_delta += 0.45
            reasons.append(f"热聊余温期({int(since_last_reply)}s内接话, 第{streak+1}/3回合)")
            self.fast_peek_event.set()

        if can_peek and msgs_in_60s >= 6 and now >= self.cooldown_until.get(session_key, 0) and not already_pending:
            score_delta += 0.25
            reasons.append(f"群聊流速爆发(60s内{msgs_in_60s}条)")
            self.fast_peek_event.set()

        from hakimi.social.social_behavior import behavior_for
        social = behavior_for(BASE_DIR, user_id, session_key, now=now, config=cfg)
        score_delta *= social['initiative_multiplier']
        self.window_interest_score[session_key] = self.window_interest_score.get(session_key, 0.0) + score_delta
        if reasons:
            self.window_hit_reasons.setdefault(session_key, []).extend(reasons)

        lurk_cfg = cfg.get("lurker_schedule", {})

        # 防恶意刷屏骚扰：对持续无意义刷屏 @ 的群友不触发即时唤醒（owner.json: local.no_instant_wake_ids）
        from hakimi.core.owner import local_terms
        if user_id in local_terms("no_instant_wake_ids"):
            return False, reasons, clean_text

        if lurk_cfg.get("instant_wake_on_at_or_private", True):
            if addressed and random.random() < lurk_cfg.get("at_me_prob", 0.95):
                return True, ["群内被@即时唤醒"] + reasons, clean_text

        return False, reasons, clean_text

    def check_skip_and_expired_feedback(self):
        if adaptive_enabled(load_config()):
            return  # Only actual coordinator outcomes count as silence, not a timer.
        now = time.time()
        if self.last_wake_info and not PENDING_TRIGGER.exists():
            if now - self.last_wake_info["time"] > 75:
                sk = self.last_wake_info["session_key"]
                mode = self.last_wake_info["mode"]
                if sk.startswith("group:") and mode == "随机时间窗窥屏":
                    gid = sk.split(":", 1)[1]
                    self.update_group_dynamic_params(gid, -0.04, +0.10, "Flash窥屏后判定话题无聊跳过(Skip)")
                self.last_wake_info = None

        for sk, fb in list(self.pending_feedback.items()):
            if now - fb["time"] > 1800:
                if fb["msgs_since"] == 0 and fb.get("is_proactive") and sk.startswith("group:"):
                    gid = sk.split(":", 1)[1]
                    self.update_group_dynamic_params(gid, -0.08, +0.05, "主动抛话题30分钟内无人接话")
                del self.pending_feedback[sk]

    def pick_session_for_random_peek(self, cfg: dict, fast_only: bool = False) -> tuple[str | None, float, list[str]]:
        now = time.time()
        lurk_cfg = cfg.get("lurker_schedule", {})
        default_min_msgs = lurk_cfg.get("min_new_messages_to_peek", 2)

        candidates = []
        for sk, unread in list(self.unread_counts.items()):
            if not session_is_allowed(sk, cfg):
                continue
            gid = sk.split(":", 1)[1] if sk.startswith("group:") else ""
            standard_groups = {str(g) for g in cfg.get("bot_profile", {}).get("random_peek_groups", [])}
            group_weight = float(cfg.get("group_weights", {}).get(gid, {}).get("weight", 0.35))
            low_groups = {str(g) for g in cfg.get("bot_profile", {}).get("low_frequency_groups", [])}
            explore = bool(gid and (gid not in standard_groups or gid in low_groups or group_weight <= 0.8))
            timestamps = self.recent_msg_timestamps.get(sk, deque())
            last_human_at = timestamps[-1] if timestamps else 0
            if explore and fast_only:
                continue
            if now < self.cooldown_until.get(sk, 0):
                continue
            in_warm_window = 0 < (now - self.last_replied_at.get(sk, 0)) <= 90 and self.active_streak_count.get(sk, 0) < 3
            ts_q = self.recent_msg_timestamps.get(sk, deque())
            msgs_in_60s = sum(1 for t in ts_q if now - t <= 60)
            is_burst = msgs_in_60s >= 6
            if fast_only and not (in_warm_window or is_burst):
                continue

            req_msgs = 1 if in_warm_window or explore else default_min_msgs
            if unread < req_msgs:
                continue

            score = self.window_interest_score.get(sk, 0.1)
            gid = sk.split(":", 1)[1] if sk.startswith("group:") else ""
            min_score = self.get_group_weight_info(gid, cfg)["min_score"] if gid else 0.15
            if score < min_score and not in_warm_window and not explore:
                continue

            candidates.append((sk, min(score, 0.5) if explore else score, unread, in_warm_window, explore))

        if not candidates:
            if not fast_only:
                self.clear_study_attention()
            return None, 0.0, []

        # An ordinary due slot can replace one hot-group peek with a fair
        # exploration opportunity. This neither adds a model turn nor forces a reply.
        by_session = {c[0]: c for c in candidates}
        fair_sessions = rank_exploration_candidates(
            [(c[0], self.recent_msg_timestamps.get(c[0], [0])[-1]
              if self.recent_msg_timestamps.get(c[0]) else 0) for c in candidates if c[4]],
            now, cfg, BASE_DIR, last_replied_at=self.last_replied_at,
        )
        if not fast_only:
            # Full history checks can reject a group the cheap receive-side
            # prefilter admitted. Consume that local check instead of letting
            # its past deadline repeatedly accelerate unrelated hot groups.
            for pending in list(self.study_attention_deadlines):
                if pending not in fair_sessions:
                    self.clear_study_attention(pending)
        if fair_sessions:
            chosen = by_session[fair_sessions[0]]
        else:
            candidates = [c for c in candidates if not c[4]]
            if not candidates:
                return None, 0.0, []
            total_score = sum(max(0.05, c[1]) for c in candidates)
            r = random.uniform(0, total_score)
            upto = 0.0
            chosen = candidates[0]
            for c in candidates:
                w = max(0.05, c[1])
                if upto + w >= r:
                    chosen = c
                    break
                upto += w

        sk, score, unread, in_warm, explore = chosen
        tag = "低频尝试参与" if explore else ("余温顺势接话" if in_warm else "随机时间窗抽中")
        reasons = [f"{tag}(未读{unread}条, 兴趣分{score:.2f})"] + self.window_hit_reasons.get(sk, [])[-5:]
        return sk, score, reasons

    def pick_group_for_proactive_topic(self, cfg: dict) -> tuple[str | None, dict, list[str]]:
        now = time.time()
        pro_cfg = cfg.get("lurker_schedule", {}).get("proactive_topic", {})
        if not pro_cfg.get("enable", True):
            return None, {}, []

        idle_sec = now - self.last_any_wake_time
        if idle_sec < self.next_proactive_threshold:
            return None, {}, []

        min_quiet = pro_cfg.get("min_group_quiet_seconds", 1800)
        gw_map = cfg.get("group_weights", {})
        candidates = []
        for gid, info in gw_map.items():
            if str(gid) not in {str(g) for g in cfg["bot_profile"].get("random_peek_groups", [])}:
                continue
            sk = f"group:{gid}"
            w = float(info.get("weight", 0.3))
            if w <= 0.1:
                continue
            if now - self.last_replied_at.get(sk, 0) < min_quiet:
                continue
            if pro_cfg.get("require_last_msg_not_self", True) and self.last_msg_is_self.get(sk, False):
                continue
            candidates.append((sk, gid, w, info))

        if not candidates:
            return None, {}, []

        total_w = sum(c[2] for c in candidates)
        r = random.uniform(0, total_w)
        upto = 0.0
        chosen = candidates[0]
        for c in candidates:
            if upto + c[2] >= r:
                chosen = c
                break
            upto += c[2]

        sk, gid, w, info = chosen
        reasons = [
            f"全服已静默 {int(idle_sec/60)} 分钟，触发【冷场主动抛话题】",
            f"按动态群权重抽中: {info.get('name')} (weight={w:.2f})",
            f"该群主题印象: {info.get('theme')}"
        ]
        return sk, info, reasons

    def clear_unread(self, session_key: str, through=None):
        self.unread_counts[session_key] = 0
        self.window_interest_score[session_key] = 0.0
        self.window_hit_reasons[session_key] = []
        self.clear_study_attention(session_key)
        self.conversation_scheduler.consume(session_key, through=through)
