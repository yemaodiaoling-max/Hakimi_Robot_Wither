# Wake beacons and the trigger-queue flush that publishes a turn to the
# turn coordinator (mention context prewarm, delivery-in-progress check).
#
# Part of hakimi.bridge.bridge_daemon. It runs inside that module's namespace
# (bridge_daemon._load_parts) and is not imported on its own: names such as engine,
# BASE_DIR and load_config come from there, and tests patch them as bridge_daemon.<name>.


def enqueue_wake_beacon(session_key: str, mode: str, score: float, reasons: list[str], cfg: dict, group_theme_info: dict | None = None, continuation_selection=None):
    """将唤醒请求加入优先级队列（被@即时唤醒优先插队，同群去重合并）"""
    is_instant = "即时唤醒" in mode
    direct = []
    if is_instant:
        rows = engine.context_windows.get(session_key, ())
        mentioned = {row[2] for row in engine.conversation_scheduler.group(session_key).pending if row[5]} if adaptive_enabled(cfg) else set()
        direct = [dict(row) for row in rows if str(row.get('message_id')) in mentioned][-3:]
        if not direct and rows and rows[-1].get("user_id") != "SELF":
            direct = [dict(rows[-1])]
    if is_instant:
        engine.clear_study_attention(session_key)
    # 检查队列中是否已有同一 session_key 的待处理项
    for item in list(engine.trigger_queue):
        if item.get("directed_turn"):
            if item["session_key"] == session_key:
                return
            continue
        if item["session_key"] == session_key:
            if is_instant and "即时唤醒" not in item["mode"]:
                item["mode"] = mode
                engine.trigger_queue.remove(item)
                engine.trigger_queue.appendleft(item)
            item["score"] = max(item["score"], score)
            item["reasons"] = list(dict.fromkeys(item["reasons"] + reasons))[-6:]
            if direct:
                anchors = item.get("direct_messages", []) + direct
                by_id = {str(row.get("message_id")): row for row in anchors}
                item["direct_messages"] = list(by_id.values())[-3:]
            print(f"   [唤醒队列合并] {session_key} ({mode}) 已合并至待处理队列 (当前队列长度: {len(engine.trigger_queue)})")
            _prewarm_mention_context(item, cfg)
            flush_trigger_queue_if_waiting()
            return

    entry = {
        "session_key": session_key,
        "mode": mode,
        "score": score,
        "reasons": reasons,
        "group_theme_info": group_theme_info,
    }
    if continuation_selection is not None:
        entry["continuation_selection"] = continuation_selection
    if direct:
        entry["direct_messages"] = direct
    _prewarm_mention_context(entry, cfg)
    if is_instant:
        engine.trigger_queue.appendleft(entry)
    else:
        engine.trigger_queue.append(entry)
    from hakimi.chat.message_lifecycle import entry as audit_entry
    audit_entry(BASE_DIR,entry,'queued_local')
    print(f"   ★ [{mode}] 已入队 -> {session_key} ({' | '.join(reasons)}) [队列长度: {len(engine.trigger_queue)}]")
    flush_trigger_queue_if_waiting()


def _mention_inputs(entry, cfg, now):
    from hakimi.chat.interaction_policy import ignored, ignored_text
    session_key = entry["session_key"]
    rows = [row for row in engine.context_windows.get(session_key, [])
            if not ignored(row.get('user_id'), BASE_DIR, cfg, session=session_key)
            and not ignored_text(row.get('text', ''), cfg)]
    anchors = [row for row in entry.get("direct_messages", [])
               if row.get("session_key") == session_key
               and not ignored(row.get('user_id'), BASE_DIR, cfg, session=session_key)
               and not ignored_text(row.get('text', ''), cfg)
               and type(row.get("received_at")) in (int, float)
               and 0 <= now-row["received_at"] <= 600]
    if entry.get("directed_turn"):
        # Later ambient context is useful, but a queued independent question has its own reply.
        other_questions = {str(row["message_id"]) for queued in engine.trigger_queue
                           if queued is not entry and queued["session_key"] == session_key
                           for row in queued.get("direct_messages", ())}
        rows = [row for row in rows if str(row.get("message_id")) not in other_questions]
    if anchors:
        recent_ids = {str(row.get("message_id")) for row in rows}
        missing = [row for row in anchors if str(row.get("message_id")) not in recent_ids]
        if missing:
            rows = missing + rows[-(80-len(missing)):]
            rows.sort(key=lambda row: row.get("received_at", now))
    return rows, anchors


def _prewarm_mention_context(entry, cfg):
    """Overlap context review with the short mention collection window."""
    session_key = entry["session_key"]
    if not session_key.startswith('group:') or not entry["mode"].startswith('即时唤醒'):
        return
    if entry.get("mention_review") is not None or len(entry.get("direct_messages", ())) > 1:
        return
    rows, anchors = _mention_inputs(entry, cfg, time.time())
    if anchors:
        from hakimi.bridge.conversation_judge import mention_context
        state = engine.conversation_scheduler.group(session_key)
        mention_context(entry, rows, anchors, BASE_DIR,
                        previous_reply=state.listen_reply, own_message_ids=list(state.own_ids),
                        on_ready=engine.study_schedule_event.set)


def delivery_in_progress():
    """Keep the current context reservation until its outbox is consumed."""
    try:
        state = json.loads(DELIVERY_STATE_FILE.read_text(encoding="utf-8")) if DELIVERY_STATE_FILE.exists() else {}
        if state.get("pending"):
            return True
        cursor = state.get("cursor", 0)
        return OUTBOX_FILE.exists() and OUTBOX_FILE.stat().st_size > cursor
    except (OSError, ValueError, TypeError):
        return True


def flush_trigger_queue_if_waiting(entry=None):
    """Publish one durable turn; primary gets first chance, dsh can recover it."""
    global LAST_WAKE_WAS_PROACTIVE
    if not engine.trigger_queue:
        return
    cfg = load_config()
    coordinator = coordinator_for(BASE_DIR, cfg)
    if entry is None:
        entry = next((item for item in engine.trigger_queue if item.get("replace_trigger_id")), None)
        if entry is None:
            # Skip past an author whose previous turn is still open, without
            # blocking other sessions or authors behind it.
            entry = next((item for item in engine.trigger_queue
                          if not author_waiting(item, coordinator)), None)
            if entry is None:
                return
    replace_trigger_id = entry.get("replace_trigger_id")
    if not replace_trigger_id and not WAITING_FLAG.exists() and not cfg.get("fallback", {}).get("enabled", False):
        return
    from hakimi.chat.message_lifecycle import entry as audit_entry
    session_key = entry["session_key"]
    mode = entry["mode"]
    reply_lane = engine.conversation_scheduler.group(session_key).reply_lane
    probe = {'session_key': session_key, 'wake_mode': mode, 'conversation_lane': reply_lane}
    if not replace_trigger_id and (coordinator.available_lane(probe) is None
            or (delivery_in_progress() and not mode.startswith('即时唤醒'))):
        return
    score = entry["score"]
    reasons = entry["reasons"]
    group_theme_info = entry["group_theme_info"]

    now = time.time()
    if not session_is_allowed(session_key, cfg):
        audit_entry(BASE_DIR,entry,'cancelled',reason='session_not_allowed')
        engine.trigger_queue.remove(entry)
        return
    if entry.get("directed_turn"):
        if not replace_trigger_id and session_key.startswith("group:") and adaptive_enabled(cfg):
            delay = engine.conversation_scheduler._setting(
                cfg.get("conversation_scheduler", {}), "mention_buffer_seconds", 1, 0, 1)
            if now < entry["direct_messages"][0]["received_at"] + delay:
                return
    elif mode.startswith("即时唤醒") and adaptive_enabled(cfg):
        decision = engine.conversation_scheduler.decide(session_key, cfg, now)
        if decision.mode == "mention" and not decision.ready:
            return
    from hakimi.transport.group_capabilities import can_autonomous
    if not mode.startswith("即时唤醒") and (not can_autonomous(BASE_DIR, session_key)
            or engine.conversation_scheduler.group(session_key).cooldown_until > now):
        audit_entry(BASE_DIR,entry,'cancelled',reason='autonomous_unavailable')
        engine.trigger_queue.remove(entry)
        return
    if mode==COLD_MODE and cold_store(str(BASE_DIR)).due(cfg,now)!=session_key:
        audit_entry(BASE_DIR,entry,'cancelled',reason='cold_opportunity_expired')
        engine.trigger_queue.remove(entry)
        return
    adaptive_turn = mode in ("上下文积累判断", "相关话题续聊", "被@后监听窗口")
    if adaptive_turn:
        decision = engine.conversation_scheduler.decide(session_key, cfg, now)
        if not adaptive_enabled(cfg) or not decision.ready:
            audit_entry(BASE_DIR,entry,'cancelled',reason='decision_not_ready')
            engine.trigger_queue.remove(entry)
            return
        mode = "即时唤醒(被@/私聊)" if decision.mode == "mention" else (
            "被@后监听窗口" if decision.mode == "listening" else "相关话题续聊" if decision.mode == "continuation" else "上下文积累判断")
        score = decision.score
        selection = entry.get('continuation_selection')
        if mode == '被@后监听窗口' and selection is not None:
            state = engine.conversation_scheduler.group(session_key)
            if (selection['through'] != state.listen_cutoff
                    or selection.get('listen_trigger_id') != state.listen_trigger_id
                    or now > state.listen_due):
                audit_entry(BASE_DIR,entry,'cancelled',reason='window_expired')
                engine.trigger_queue.remove(entry)
                engine.clear_unread(session_key, through=selection['through'])
                engine.conversation_scheduler.reject_window_batch(session_key, selection['through'], now)
                return
            score = selection['score']  # Reuse the reviewed batch; only its lifecycle is rechecked.
    # Scored adaptive batches/continuations already carry the extra social cost.
    # Listening, cold-topic and legacy opportunities pass the same final gate.
    if (session_key == 'group:1142791485379513241'
            and mode != '即时唤醒(被@/私聊)'
            and mode not in ('上下文积累判断', '相关话题续聊', '被@后监听窗口')):
        from hakimi.social.social_behavior import behavior_for, group_initiative_score
        rows = entry.get('continuation_selection', {}).get('rows', []) if isinstance(entry.get('continuation_selection'), dict) else []
        rows = rows or engine.context_windows.get(session_key, [])
        author = next((row.get('user_id') for row in reversed(rows)
                       if row.get('user_id') and row.get('user_id') != 'SELF'), None)
        social = behavior_for(BASE_DIR, author, session_key, now=now, config=cfg)
        baseline = (.45 if mode == '被@后监听窗口' else
                    engine.get_group_weight_info(session_key.split(':', 1)[1], cfg)['min_score'])
        # Legacy warm/exploration paths may have waived their old score floor.
        # Preserve that original eligibility at unit gain.
        adjusted = group_initiative_score(session_key, max(score, baseline), social)
        if adjusted < baseline:
            audit_entry(BASE_DIR,entry,'cancelled',reason='participation_score_low')
            engine.trigger_queue.remove(entry)
            return
        score = adjusted
    from hakimi.chat.reply_format import group_reply_rules
    probability = group_reply_rules(session_key, cfg).get('proactive_probability', 1)
    if mode not in ("即时唤醒(被@/私聊)", "被@后监听窗口", "相关话题续聊") and probability < 1:
        # Sample once per queued opportunity, never once per polling tick.
        if entry.setdefault('initiative_sample', random.random()) >= probability:
            if mode == COLD_MODE:
                store = cold_store(str(BASE_DIR))
                skipped = 'probability-' + uuid.uuid4().hex
                store.offered(session_key, skipped, now)
                store.progress({'trigger_id': skipped, 'status': 'completed', 'outcome': 'no_reply'}, now)
            audit_entry(BASE_DIR,entry,'cancelled',reason='participation_probability')
            engine.trigger_queue.remove(entry)
            engine.clear_unread(session_key)
            return
    if mode == "低频尝试参与":
        timestamps = engine.recent_msg_timestamps.get(session_key, ())
        last_human_at = timestamps[-1] if timestamps else 0
        if (not cfg.get("lurker_schedule", {}).get("enable_random_window_peek", True)
                or not exploration_context_allowed(session_key, last_human_at, now, cfg)
                or engine.unread_counts.get(session_key, 0) <= 0
                or now < engine.cooldown_until.get(session_key, 0)
                or not study_reply_allowed(session_key, now, cfg, BASE_DIR,
                                           engine.last_replied_at.get(session_key, 0))):
            audit_entry(BASE_DIR,entry,'cancelled',reason='exploration_expired')
            engine.trigger_queue.remove(entry)
            print(f"   [低频机会过期] {session_key} 已无新鲜未读消息或正在冷却，保持静默")
            return
        # Reserve only when actually dispatching. If publish temporarily refuses,
        # the queued marker prevents a retry from charging the same attempt twice.
        if "exploration_reserved_at" not in entry:
            if not reserve_exploration(session_key, last_human_at, now, cfg, BASE_DIR):
                audit_entry(BASE_DIR,entry,'cancelled',reason='exploration_budget')
                engine.trigger_queue.remove(entry)
                print(f"   [低频机会取消] {session_key} 本轮探索额度不可用，保持静默")
                return
            entry["exploration_reserved_at"] = now
    engine.last_any_wake_time = now
    LAST_WAKE_WAS_PROACTIVE = (mode == "冷场主动抛话题")
    engine.last_wake_info = {"session_key": session_key, "time": now, "mode": mode}

    kind, target_id = session_key.split(":", 1)
    recent_msgs, anchors = _mention_inputs(entry, cfg, now)
    if entry.get("directed_turn") and len(anchors) != len(entry["direct_messages"]):
        audit_entry(BASE_DIR,entry,'cancelled',reason='invalid_directed_sources')
        engine.trigger_queue.remove(entry)
        return
    if (session_key.startswith('group:') and mode.startswith('即时唤醒') and anchors
            and (not entry.get("directed_turn") or len(anchors) == 1)):
        from hakimi.bridge.conversation_judge import mention_context
        state=engine.conversation_scheduler.group(session_key)
        reviewed=mention_context(entry,recent_msgs,anchors,BASE_DIR,
            previous_reply=state.listen_reply,own_message_ids=list(state.own_ids),
            on_ready=engine.study_schedule_event.set)
        if reviewed is None:
            audit_entry(BASE_DIR,entry,'reviewing')
            return
        audit_entry(BASE_DIR,entry,'context_ready')
        recent_msgs=reviewed
    listening = engine.conversation_scheduler.listening_context(session_key, now) if mode == "被@后监听窗口" else None
    selection = entry.get("continuation_selection") if mode == "被@后监听窗口" else None
    if selection is not None:
        recent_msgs = [dict(row) for row in selection["rows"]] + [row for row in recent_msgs if row.get("user_id") == "SELF"][-2:]
        recent_msgs.sort(key=lambda row: row.get("received_at", now))
    if selection is not None:
        chosen = set(selection["message_ids"])
        listening["selected_message_ids"] = list(selection["message_ids"])
        recent_msgs = [row for row in recent_msgs if str(row.get("message_id", "")) in chosen or row.get("user_id") == "SELF"]
        allowed_images = set(selection.get("image_message_ids", []))
        import re as _image_re
        cleaned = []
        for row in recent_msgs:
            if row.get("user_id") != "SELF" and str(row.get("message_id", "")) not in allowed_images:
                row = dict(row)
                row.pop("image_paths", None)
                row["text"] = _image_re.sub(r"\[CQ:image,[^\]]*\]|\[(?:群友发图|表情包图片)[^\]]*\]", "", str(row.get("text", "")))
            cleaned.append(row)
        recent_msgs = cleaned
    recent_msgs, last_msg = select_context({"session_key": session_key,
        "recent_context_messages": recent_msgs,
        "listening_window": listening,
        "pending_explicit_question_ids": [str(row["message_id"]) for row in anchors],
        "reply_target_message_id": str(anchors[-1]["message_id"]) if anchors else ""})
    if anchors:
        # Preserve full source rows even if context review or trimming dropped one.
        anchor_rows = {str(row["message_id"]): row for row in anchors}
        last_msg = anchors[-1]
        recent_msgs = [row for row in recent_msgs if str(row.get("message_id")) not in anchor_rows]
        recent_msgs.extend(anchor_rows.values())
        recent_msgs.sort(key=lambda row: row.get("received_at", 0))
    from hakimi.bridge.image_initiative import image_candidates, decide as roll_image
    if adaptive_enabled(cfg):
        pending_ids = {r[2] for r in engine.conversation_scheduler.group(session_key).pending}
    else:
        unread = engine.unread_counts.get(session_key, 0)
        pending_ids = {str(r.get('message_id','')) for r in recent_msgs[-unread:]} if unread else set()
    pictures = image_candidates(session_key, mode, recent_msgs, pending_ids)
    if pictures and selection is None:
        from hakimi.social.social_behavior import behavior_for
        person = str(pictures[-1].get('user_id', ''))
        social = behavior_for(BASE_DIR, person, session_key, now=now, config=cfg)
        affinity = social.get('affinity')
        if affinity is None:
            affinity = cfg.get('user_bias', {}).get('users', {}).get(person, {}).get('affinity', 50)
        fresh_roll = 'image_roll' not in entry
        sample = roll_image(entry, affinity, random.random() if fresh_roll else 0)
        if fresh_roll:
            audit = dict(sample, at=now, session=session_key, source_message_id=str(pictures[-1].get('message_id','')))
            try:
                with (BASE_DIR/'state/image_initiative.jsonl').open('a',encoding='utf-8') as stream:
                    stream.write(json.dumps(audit,ensure_ascii=False)+'\n')
            except OSError:
                pass
        if not sample['accepted']:
            audit_entry(BASE_DIR,entry,'cancelled',reason='image_probability')
            engine.trigger_queue.remove(entry)
            engine.clear_unread(session_key)
            return
    if selection is not None and not any(row.get("user_id") != "SELF" for row in recent_msgs):
        audit_entry(BASE_DIR,entry,'cancelled',reason='empty_selection')
        engine.trigger_queue.remove(entry)
        return
    uid = str(last_msg.get("user_id", ""))
    u_info = cfg["user_bias"].get("users", {}).get(uid, {
        "nickname": last_msg.get("nickname", ""),
        "affinity": cfg["user_bias"].get("default_affinity", 50),
        "attitude": "普通群友",
    })
    gw_info = group_theme_info or (engine.get_group_weight_info(target_id, cfg) if kind == "group" else {})

    trigger_payload = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "wake_mode": mode,
        "bot_persona": cfg["bot_profile"]["persona"],
        "session_key": session_key,
        "message_type": kind,
        "group_id": int(target_id) if kind == "group" and target_id.isdigit() else target_id,
        "group_theme_and_weight": gw_info,
        "interest_score": round(score, 3),
        "decision_reasons": reasons,
        "last_sender_profile": u_info,
        "recent_context_messages": recent_msgs,
        "reply_target_message_id": str(last_msg.get("message_id", "")),
    }
    if mode==COLD_MODE:
        trigger_payload['cold_topic_request']=cold_store(str(BASE_DIR)).context(session_key,cfg)
        trigger_payload['is_proactive']=True
        trigger_payload['recent_context_messages']=recent_msgs[-4:]
        trigger_payload['reply_target_message_id']=''
    memory_nodes=[]
    if mode!='被@后监听窗口':
        try:
            from hakimi.memory.memory_store import store
            memory_nodes=store(str(BASE_DIR)).topic_signature(session_key,str(last_msg.get('text','')))
        except (OSError,sqlite3.Error):
            pass
    if anchors:
        trigger_payload["pending_explicit_question_ids"] = [str(row["message_id"]) for row in anchors]
        if entry.get("directed_turn") and len(anchors) > 1:
            trigger_payload["merged_followup"] = True
        if entry.get("after_own_reply"):
            trigger_payload["after_own_reply"] = True
    if listening:
        trigger_payload["listening_window"] = listening
    if mode in ('被@后监听窗口', '相关话题续聊'):
        trigger_payload['conversation_lane'] = reply_lane
    published = (coordinator.publish(trigger_payload, replace_trigger_id=replace_trigger_id)
                 if replace_trigger_id else coordinator.publish(trigger_payload))
    if not published["accepted"]:
        if replace_trigger_id and published.get("reason") in ("replacement_unavailable", "source_already_answered"):
            # The previous reply committed during ingestion. Answer the new message
            # through the ordinary queue, with the older messages as context.
            entry.pop("replace_trigger_id")
            old_count = entry.pop("prior_source_count")
            for row in entry["direct_messages"][:old_count]:
                key = (session_key, str(row["user_id"]), str(row["message_id"]))
                if engine.directed_sources.get(key) is entry:
                    engine.directed_sources.pop(key)
            entry["direct_messages"] = entry["direct_messages"][old_count:]
            engine.study_schedule_event.set()
            return
        if published.get('reason') == 'source_already_answered':
            engine.trigger_queue.remove(entry)
            through = selection['through'] if selection is not None else last_msg.get('received_at')
            if through is not None:
                if selection is not None:
                    engine.conversation_scheduler.reject_window_batch(session_key, through, now)
                else:
                    engine.conversation_scheduler.consume(session_key, through=through)
            return
        if published.get('reason') == 'user_reply_limit':
            engine.trigger_queue.remove(entry)
            engine.clear_unread(session_key)
            engine.conversation_scheduler.stop_listening(session_key)
        return
    if mode==COLD_MODE:
        cold_store(str(BASE_DIR)).offered(session_key,published['trigger_id'],now)
    window_state = engine.conversation_scheduler.group(session_key)
    if selection is not None:
        # All messages in this frozen batch have already been considered by DSH.
        window_state.context_high_water = max(window_state.context_high_water, selection['through'])
    if entry.get('mention_review'):
        window_state.context_high_water=max(window_state.context_high_water,entry['mention_review']['through'])
    if adaptive_enabled(cfg):
        engine.conversation_scheduler.offered_turn(session_key, now, published["trigger_id"], messages=recent_msgs, wake_mode=mode,memory_nodes=memory_nodes,reply_author=str(last_msg.get("user_id", "")),conversation_lane=published.get("conversation_lane", ""))
    known = {str(row.get("message_id", "")) for row in window_state.window_messages}
    window_state.window_messages.extend(dict(row) for row in engine.context_windows.get(session_key, ())
        if row.get("user_id") != "SELF" and row.get("received_at", 0) > window_state.context_high_water
        and str(row.get("message_id", "")) not in known)
    engine.trigger_queue.remove(entry)
    if entry.get("directed_turn"):
        entry["trigger_id"] = published["trigger_id"]
        entry["conversation_lane"] = published["conversation_lane"]
        remember_directed({key: entry[key] for key in
                           ("session_key", "direct_messages", "trigger_id", "conversation_lane")})
    trigger_payload["trigger_id"] = published["trigger_id"]
    temp = PENDING_TRIGGER.with_suffix(".tmp")
    temp.write_text(json.dumps(trigger_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(PENDING_TRIGGER)
    consumed_through = selection["through"] if selection is not None else max([0, *[float(row.get("received_at", 0)) for row in recent_msgs if row.get("user_id") != "SELF"]])
    if entry.get("directed_turn"):
        consumed_through = anchors[-1]["received_at"]
    elif entry.get('mention_review'):
        consumed_through=max(consumed_through,entry['mention_review']['through'])
    engine.clear_unread(session_key, through=consumed_through)
    print(f"   🚀 [信标已派发给 Flash] -> {session_key} ({mode}, 剩余排队: {len(engine.trigger_queue)})")
