# Directed (@/private) questions: remember unanswered ones, merge follow-ups
# from the same author, and enqueue them as instant wake beacons.
#
# Part of hakimi.bridge.bridge_daemon. It runs inside that module's namespace
# (bridge_daemon._load_parts) and is not imported on its own: names such as engine,
# BASE_DIR and load_config come from there, and tests patch them as bridge_daemon.<name>.


def followup_text(text):
    text = re.sub(r"\[CQ:[^\]]*\]", "", text)
    return re.sub(r"^\s*@哈基米[，,:：\s]*", "", text).strip()


def forget_directed(entry):
    latest = entry["direct_messages"][-1]
    key = (entry["session_key"], str(latest["user_id"]))
    if engine.directed_turns.get(key) is entry:
        engine.directed_turns.pop(key)
    for source in entry["direct_messages"]:
        source_key = (*key, str(source["message_id"]))
        if engine.directed_sources.get(source_key) is entry:
            engine.directed_sources.pop(source_key)


def remember_directed(entry):
    row = entry["direct_messages"][-1]
    key = (entry["session_key"], str(row["user_id"]))
    now = time.time()
    for _ in range(min(16, len(engine.directed_sources))):
        stale = next(iter(engine.directed_sources.values()), None)
        if stale is None or now - stale["direct_messages"][-1]["received_at"] <= 600:
            break
        forget_directed(stale)
    for source in entry["direct_messages"]:
        source_key = (*key, str(source["message_id"]))
        engine.directed_sources[source_key] = entry
        engine.directed_sources.move_to_end(source_key)
    while len(engine.directed_sources) > 500 * MAX_FOLLOWUP_SOURCES:
        engine.directed_sources.popitem(last=False)
    previous = engine.directed_turns.get(key)
    if previous is not None and previous["direct_messages"][-1]["received_at"] > row["received_at"]:
        return
    engine.directed_turns[key] = entry
    engine.directed_turns.move_to_end(key)
    while len(engine.directed_turns) > 500:
        engine.directed_turns.popitem(last=False)


def directed_active(state):
    return (state.get("status") in ("queued", "primary_active", "fallback_active")
            and not state.get("reply_id") and not state.get("reply_intent"))


def restore_directed_turns(coordinator):
    for lane in coordinator.lane_ids():
        state = coordinator.for_lane(lane).snapshot()
        if not directed_active(state):
            continue
        payload = state.get("payload", {})
        ids = [str(mid) for mid in payload.get("pending_explicit_question_ids", ())]
        session = payload.get("session_key")
        if not session or not ids or not payload.get("wake_mode", "").startswith("即时唤醒"):
            continue
        by_id = {str(row.get("message_id")): row for row in payload.get("recent_context_messages", ())
                 if row.get("session_key") == session and type(row.get("received_at")) in (int, float)}
        anchors = [by_id[mid] for mid in ids if mid in by_id]
        if (len(anchors) == len(ids) and len({row.get("user_id") for row in anchors}) == 1
                and str(anchors[-1].get("message_id")) == str(payload.get("reply_target_message_id"))):
            remember_directed({"session_key": session, "direct_messages": anchors,
                               "trigger_id": state["trigger_id"], "conversation_lane": lane})


def unanswered_directed(session_key, user_id, cfg, source_id=None):
    table = engine.directed_sources if source_id else engine.directed_turns
    key = (session_key, user_id, source_id) if source_id else (session_key, user_id)
    pending = table.get(key)
    if pending is None:
        return None
    if pending.get("trigger_id"):
        coordinator = coordinator_for(BASE_DIR, cfg)
        state = coordinator.for_lane(pending["conversation_lane"]).snapshot()
        active = state.get("trigger_id") == pending["trigger_id"] and directed_active(state)
    else:
        active = any(item is pending for item in engine.trigger_queue)
    if not active or time.time() - pending["direct_messages"][-1]["received_at"] > 600:
        forget_directed(pending)
        # Supersession can leave an old alias until the current lookup.
        table.pop(key, None)
        return None
    return pending


AUTHOR_DELIVERY_WAIT = 20


def pending_dispatch(prior, cfg):
    """True while the prior turn has not reached the main conversation model."""
    if not prior.get("trigger_id"):
        return any(item is prior for item in engine.trigger_queue)
    from hakimi.bridge.turn_coordinator import undispatched
    state = coordinator_for(BASE_DIR, cfg).for_lane(prior.get("conversation_lane", "")).snapshot()
    return state.get("trigger_id") == prior["trigger_id"] and undispatched(state)


def undispatched_author_turn(session_key, user_id, cfg):
    """A published turn whose sources are all this author's and which is not yet dispatched.

    Covers turns the directed table does not track, such as a listening-window
    reply, so a new direct message can still join it instead of racing it.
    """
    from hakimi.bridge.turn_coordinator import author_of, undispatched
    coordinator = coordinator_for(BASE_DIR, cfg)
    status = getattr(coordinator, "author_turn", None)
    busy = status(session_key, user_id)["busy"] if status else None
    if not busy or not busy["undispatched"]:
        return None
    state = coordinator.for_lane(busy["conversation_lane"]).snapshot()
    payload = state.get("payload") or {}
    if (state.get("trigger_id") != busy["trigger_id"] or not undispatched(state)
            or author_of(payload) != str(user_id)):
        return None
    ids = [str(mid) for mid in payload.get("pending_explicit_question_ids") or ()]
    if not ids:
        window = payload.get("listening_window") if isinstance(payload.get("listening_window"), dict) else {}
        ids = [str(mid) for mid in window.get("selected_message_ids") or ()] or [str(payload.get("reply_target_message_id", ""))]
    by_id = {str(row.get("message_id")): row for row in payload.get("recent_context_messages", ())
             if isinstance(row, dict) and row.get("session_key", session_key) == session_key}
    rows = [dict(by_id[mid], session_key=session_key) for mid in ids if mid in by_id]
    if (len(rows) != len(ids) or len(rows) >= MAX_FOLLOWUP_SOURCES
            or any(type(row.get("received_at")) not in (int, float) for row in rows)):
        return None
    rows.sort(key=lambda row: row["received_at"])
    return {"session_key": session_key, "direct_messages": rows,
            "trigger_id": state["trigger_id"], "conversation_lane": busy["conversation_lane"]}


def author_waiting(item, coordinator, now=None):
    """Hold a directed turn while the same author's previous turn is still being answered.

    Once that reply is committed, wait briefly for delivery so the new turn's
    prompt can see what was just said.
    """
    if not item.get("directed_turn") or item.get("replace_trigger_id"):
        return False
    status = getattr(coordinator, "author_turn", None)
    if status is None:
        return False
    status = status(item["session_key"], str(item["direct_messages"][-1]["user_id"]))
    replied = status.get("replied_at")
    waiting = bool(status["busy"]) or bool(
        replied and (now or time.time()) - replied < AUTHOR_DELIVERY_WAIT and delivery_in_progress())
    if waiting:
        # This message arrived before the previous answer reached the author.
        item["after_own_reply"] = True
    elif item.get("after_own_reply") and not (
            replied and replied >= item["direct_messages"][0]["received_at"] - 5):
        item.pop("after_own_reply")  # The open turn ended without replying.
    return waiting


def enqueue_directed(session_key, row, score, reasons, cfg, prior=None):
    """Keep independent directed turns queued and append a follow-up to its source."""
    if prior is not None and not prior.get("trigger_id"):
        prior["direct_messages"].append(dict(row))
        prior.pop("mention_review", None)
        prior["score"] = max(prior["score"], score)
        prior["reasons"] = list(dict.fromkeys(prior["reasons"] + reasons))[-6:]
        remember_directed(prior)
        flush_trigger_queue_if_waiting()
        return

    entry = {
        "session_key": session_key,
        "mode": "即时唤醒(被@/私聊)",
        "score": score,
        "reasons": reasons,
        "group_theme_info": None,
        "direct_messages": [dict(row)],
        "directed_turn": True,
    }
    if prior is not None:
        entry["replace_trigger_id"] = prior["trigger_id"]
        entry["prior_source_count"] = len(prior["direct_messages"])
        entry["direct_messages"] = prior["direct_messages"] + entry["direct_messages"]
    engine.clear_study_attention(session_key)
    # Keep same-session directed entries in arrival order ahead of autonomous wakes.
    position = next((index for index, queued in enumerate(engine.trigger_queue)
                     if queued["session_key"] == session_key and not queued.get("directed_turn")), None)
    if position is not None:
        engine.trigger_queue.remove(engine.trigger_queue[position])
    position = next((index for index, queued in enumerate(reversed(engine.trigger_queue))
                     if queued.get("directed_turn") and queued["session_key"] == session_key), None)
    engine.trigger_queue.insert(0 if position is None else len(engine.trigger_queue) - position, entry)
    remember_directed(entry)
    _prewarm_mention_context(entry, cfg)
    from hakimi.chat.message_lifecycle import entry as audit_entry
    audit_entry(BASE_DIR, entry, 'queued_local')
    flush_trigger_queue_if_waiting(entry if prior is not None else None)
