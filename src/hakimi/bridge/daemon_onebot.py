# OneBot link: HTTP calls, image cache and message formatting, the reverse
# WebSocket (send, ack, receive) and the outbox/simulation delivery watcher.
#
# Part of hakimi.bridge.bridge_daemon. It runs inside that module's namespace
# (bridge_daemon._load_parts) and is not imported on its own: names such as engine,
# BASE_DIR and load_config come from there, and tests patch them as bridge_daemon.<name>.


def onebot_http_post(endpoint: str, payload: dict, timeout: float = 6.0) -> dict:
    return onebot_media.http_post(HTTP_API, endpoint, payload, timeout)


def cache_qq_image_to_jpg(file_Param: str, url_param: str, tag_id: str) -> str | None:
    return onebot_media.cache_image_to_jpg(
        file_Param, url_param, tag_id, cache_dir=IMG_CACHE_DIR, post=onebot_http_post,
    )


def format_clean_message(raw_text: str, self_id: str, msg_id: str | int, msg_lookup: dict[str, dict],
                         image_paths: list[str] | None = None, session_key: str | None = None,
                         _forward_depth=0, _media_budget=None) -> str:
    # The official lane supplies its own image and history providers here.
    return onebot_media.format_clean_message(
        raw_text, self_id, msg_id, msg_lookup, image_paths, session_key, _forward_depth, _media_budget,
        post=onebot_http_post, cache_image=cache_qq_image_to_jpg, register_image=register_cached_image,
        normalize_cards=normalize_cards,
    )


async def send_via_onebot(session_key: str, text: str, timeout: float = 12) -> dict:
    if not ACTIVE_WS_CLIENTS:
        return {"status": "offline"}

    if text.startswith('[CQ:file,name=_drawing_'):
        from hakimi.tools.drawing_delivery import onebot_image
        try:
            text = onebot_image(BASE_DIR, session_key, text)
        except (OSError, ValueError):
            return {'status': 'file_error'}
    return await onebot_websocket.send_message(
        session_key, text, timeout, clients=ACTIVE_WS_CLIENTS, pending_acks=PENDING_ACKS,
    )


def resolve_onebot_ack(event: dict, websocket) -> bool:
    return onebot_websocket.resolve_onebot_ack(event, websocket, PENDING_ACKS)


async def onebot_ws_handler(websocket):
    await onebot_websocket.receive_events(
        websocket, clients=ACTIVE_WS_CLIENTS, pending_acks=PENDING_ACKS,
        incoming_events=INCOMING_EVENTS, online_status_file=ONLINE_STATUS_FILE, resolve_ack=resolve_onebot_ack,
    )


async def watch_simulation_and_outbox():
    guard = DeliveryGuard(DELIVERY_STATE_FILE, OUTBOX_FILE, load_config().get("delivery_policy", {}))
    sim_pos = SIM_INPUT_FILE.stat().st_size if SIM_INPUT_FILE.exists() else 0

    while True:
        # 持续检查 wait_next_event.py 是否已就绪等待，若就绪则立即派发队列中的信标
        flush_trigger_queue_if_waiting()

        if SIM_INPUT_FILE.exists():
            cur_size = SIM_INPUT_FILE.stat().st_size
            if cur_size < sim_pos:
                sim_pos = cur_size
            if cur_size > sim_pos:
                with open(SIM_INPUT_FILE, "rb") as f:
                    f.seek(sim_pos)
                    while True:
                        line = f.readline()
                        if not line or not line.endswith(b"\n"):
                            break
                        sim_pos = f.tell()
                        if line.strip():
                            try:
                                event = json.loads(line.decode("utf-8"))
                                if isinstance(event, dict):
                                    INCOMING_EVENTS.put_nowait(event)
                            except (ValueError, UnicodeError, asyncio.QueueFull):
                                print("[模拟输入格式错误或接收积压] 已隔离该行。")

        cfg = load_config()
        guard.configure(cfg.get("delivery_policy", {}))
        previous_delivery_event = guard.state.get("last_event")
        message = guard.next_message()
        if message:
            session_key, text = message
            if not session_is_allowed(session_key, cfg):
                guard.reject_pending()
            elif not ACTIVE_WS_CLIENTS:
                guard.note_offline()
            else:
                first_segment = guard.pending["next_segment"] == 0
                is_proactive = guard.pending["is_proactive"]
                reply_text = " ".join(guard.pending.get("segments", []))
                trigger_id = guard.pending.get("trigger_id", "")
                # Preserve the actual tool-selected target before finish_attempt clears pending.
                actual_target_id = str(guard.pending.get("reply_target_id", ""))
                reply_source = engine.conversation_scheduler.offer_sources.get(trigger_id, {})
                target_author = reply_source.get("message_authors", {}).get(actual_target_id, "")
                if actual_target_id and not target_author:
                    target_row = engine.msg_lookup.get(actual_target_id, {})
                    if target_row.get("session_key") == session_key and target_row.get("user_id") != "SELF":
                        from hakimi.bridge.conversation_scheduler import actor
                        target_author = actor(target_row.get("user_id", ""))
                starts_conversation = reply_source.get("wake_mode") != "被@后监听窗口"
                interaction=guard.pending.get('interaction')
                receipt=f"{guard.pending.get('reply_id')}:{guard.pending['next_segment']}"
                provider=guard.pending.get('provider')
                guard.begin_attempt()
                result = await send_via_onebot(session_key, text, guard.policy["ack_timeout_seconds"])
                guard.finish_attempt(result["status"])
                if result["status"] == "success":
                    text=result.get("sent_text",text)
                    from hakimi.chat.interaction_policy import delivered
                    delivered(session_key,receipt,interaction,first_segment,BASE_DIR,text=text,provider=provider,
                              trigger_id=trigger_id,message_id=result.get('message_id'),
                              sticker_digest=result.get('sticker_digest'))
                    sent_at = time.time()
                    engine.context_windows.setdefault(session_key, deque(maxlen=80)).append({
                        "time": time.strftime("%H:%M:%S", time.localtime(sent_at)),
                        "received_at": sent_at,
                        "message_id": result.get("message_id") or "SELF",
                        "session_key": session_key,
                        "user_id": "SELF",
                        "nickname": cfg["bot_profile"]["name"],
                        "text": text,
                    })
                    if first_segment:
                        engine.mark_replied(session_key, cfg, is_proactive=is_proactive,
                                            reply_text=reply_text, message_id=result.get("message_id"), trigger_id=trigger_id)
                        if adaptive_enabled(cfg) and starts_conversation and target_author:
                            engine.conversation_scheduler.group(session_key).first_reply_author = target_author
                    elif adaptive_enabled(cfg) and result.get("message_id") is not None:
                        engine.conversation_scheduler.group(session_key).own_ids.append(str(result["message_id"]))
                        engine.conversation_scheduler.save()
                    engine.record_reply_review(session_key,receipt,text,result.get('message_id'),trigger_id,sent_at,
                        [actual_target_id] if actual_target_id else reply_source.get('message_ids',[]))
                    if adaptive_enabled(cfg):
                        engine.conversation_scheduler.observe_reply(session_key, time.time())
                    from hakimi.chat.bot_registry import cooling
                    bot=(interaction or {}).get('bot_target')
                    if bot and cooling(BASE_DIR,bot):
                        scheduler=engine.conversation_scheduler
                        scheduler.stop_listening(session_key,save=False)
                        group=scheduler.group(session_key)
                        group.pending=[row for row in group.pending if str(row[1])!=bot]
                        scheduler.save()
                    print(f"[发送已确认] {session_key}, {len(text)} 字符")
                else:
                    report_fault(BASE_DIR, "delivery", code="send_" + str(result["status"]))
                    print(f"[发送停止] {session_key}: {result['status']}；不会盲目重发。")

        ended = guard.state.get("last_event", {})
        if (not guard.pending and ended is not previous_delivery_event and adaptive_enabled(cfg)
                and ended.get("session_key") in engine.conversation_scheduler.groups):
            engine.conversation_scheduler.delivery_finished(ended["session_key"], time.time())
            engine.study_schedule_event.set()
        if not guard.pending and ended is not previous_delivery_event and ended.get('session_key'):
            engine.finish_reply_review(ended['session_key'],time.time(),ended.get('trigger_id',''))

        await asyncio.sleep(0.4)
