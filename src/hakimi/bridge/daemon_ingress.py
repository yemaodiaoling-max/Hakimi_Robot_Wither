# Incoming QQ events: session allow-list, direct attention, chat history
# logging and scoring of each event, and the receive loop.
#
# Part of hakimi.bridge.bridge_daemon. It runs inside that module's namespace
# (bridge_daemon._load_parts) and is not imported on its own: names such as engine,
# BASE_DIR and load_config come from there, and tests patch them as bridge_daemon.<name>.


def direct_attention(event, cfg):
    raw = str(event.get("raw_message", ""))
    self_id = str(event.get('self_id', cfg.get("bot_profile", {}).get("self_qq", bot_identity.SELF_QQ)))
    if event.get('message_type') == 'private':
        return True
    mentioned = f"[CQ:at,qq={self_id}]" in raw or "@哈基米" in raw
    if mentioned and event.get('user_id') is not None:
        from hakimi.social.social_behavior import should_reject_at
        session = 'group:' + str(event.get('group_id', ''))
        if should_reject_at(BASE_DIR, session, str(event['user_id']), config=cfg):
            return False
    return mentioned


def conversation_window_rows(session, started, through, cached=()):
    """Read the whole durable time window; runtime cache survives inbox rotation."""
    by_id = {}
    with HISTORY_IO_LOCK:
        try:
            with INBOX_LOG.open("r", encoding="utf-8") as stream:
                for line in stream:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if (isinstance(row, dict) and row.get("session_key") == session
                            and row.get("user_id") != "SELF"
                            and started < float(row.get("received_at", 0)) <= through):
                        by_id[str(row.get("message_id", ""))] = row
        except OSError:
            pass
    for row in cached:
        if started < float(row.get("received_at", 0)) <= through and row.get("user_id") != "SELF":
            by_id[str(row.get("message_id", ""))] = dict(row)
    cfg = load_config()
    from hakimi.chat.interaction_policy import ignored, ignored_text
    return sorted([row for row in by_id.values() if not ignored(row.get("user_id"), BASE_DIR, cfg, session=session)
                   and not ignored_text(row.get("text", ""), cfg)], key=lambda row: row.get("received_at", 0))


async def process_incoming_event(event: dict):
    if event.get("post_type") == "meta_event":
        self_id = event.get("self_id")
        if self_id and not ONLINE_STATUS_FILE.exists():
            ONLINE_STATUS_FILE.write_text(
                json.dumps({"self_qq": self_id, "connected_at": time.strftime("%Y-%m-%d %H:%M:%S")}, indent=2),
                encoding="utf-8",
            )
            print(f"★ 已成功识别并绑定登录的 QQ 账号: {self_id}")
        return

    if event.get("post_type") != "message":
        return

    cfg = load_config()
    user_id = str(event.get("user_id", ""))
    self_id = str(event.get("self_id", cfg["bot_profile"].get("self_qq", bot_identity.SELF_QQ)))
    ignored_users = {str(uid) for uid in cfg["bot_profile"].get("ignored_user_ids", [])}
    from hakimi.chat.interaction_policy import known_ai
    if user_id == self_id or user_id in ignored_users and not known_ai(user_id,cfg):
        return

    msg_type = event.get("message_type", "group")
    group_id = str(event.get("group_id", "")) if msg_type == "group" else "private"
    session_key = f"{msg_type}:{group_id if msg_type == 'group' else user_id}"
    if not session_is_allowed(session_key, cfg):
        return
    if msg_type=='group' and known_ai(user_id,cfg):
        from hakimi.chat.bot_registry import platform
        platform(BASE_DIR,user_id,event.get('sender',{}).get('nickname',''),session_key)
    from hakimi.chat.interaction_policy import ignored
    if ignored(user_id,BASE_DIR,cfg,bot_cooldown=False,session=session_key):return
    message_id = event.get("message_id")
    if event.get('_voice_attachments') and not event.get('_voice_done'):
        from hakimi.memory.voice_receipts import enqueue
        from hakimi.chat.interaction_policy import ignored_text
        native_raw=str(event.get('raw_message',''))
        if ignored_text(native_raw,cfg):return
        enqueue(BASE_DIR,event,priority=msg_type=='private' or direct_attention(event,cfg))
        return
    if message_id is not None:
        event_key = (session_key, str(message_id))
        if event_key in RECENT_EVENT_IDS:
            RECENT_EVENT_IDS.move_to_end(event_key)
            return
        RECENT_EVENT_IDS[event_key] = event.get('_voice_received_at',time.time()) if event.get('_voice_done') else time.time()
        if len(RECENT_EVENT_IDS) > 500:
            RECENT_EVENT_IDS.popitem(last=False)
    nickname = event.get("sender", {}).get("card") or event.get("sender", {}).get("nickname", f"QQ_{user_id}")
    raw_text = event.get("raw_message", "").strip()
    from hakimi.chat.interaction_policy import ignored_text
    if ignored_text(raw_text,cfg):return
    addressed = direct_attention(event, cfg)
    prior = None
    if (session_key, user_id) in engine.directed_turns or "[CQ:reply," in raw_text:
        # A directed quote can identify an older unanswered turn from this author.
        targets = re.findall(r"\[CQ:at,qq=([^,\]]+)\]", raw_text)
        reference = re.search(r"\[CQ:reply,id=(-?\d+)\]", raw_text)
        if not any(target != self_id for target in targets):
            if reference:
                prior = unanswered_directed(session_key, user_id, cfg, source_id=reference[1])
                quoted = engine.msg_lookup.get(reference[1], {})
                if (prior is None and quoted.get("session_key") == session_key
                        and quoted.get("user_id") in ("SELF", self_id)):
                    prior = unanswered_directed(session_key, user_id, cfg)
            elif addressed or not targets:
                prior = unanswered_directed(session_key, user_id, cfg)
    # Image downloads / get_msg may take seconds; do not block WS acknowledgements.
    image_paths = []
    cleaned = await asyncio.to_thread(
        format_clean_message, raw_text, self_id,
        message_id if message_id is not None else int(time.time() * 1000), engine.msg_lookup.copy(),
        image_paths, session_key,
    )
    if event.get('_voice_ref'):
        cleaned += " [语音消息：自动转写原文仅在本会话可读，voice.read message_id="+str(message_id)+"]"
    if event.get('_voice_ref'):
        # Commit the single semantic source receipt before a fast model can
        # claim the wake.  No transcript is copied into the general memory.
        try:
            from hakimi.memory.memory_store import store as voice_memory_store
            from hakimi.memory.voice_receipts import acknowledge as acknowledge_voice
            voice_source={'session_key':session_key,'message_id':str(message_id),'user_id':user_id,'nickname':nickname,'received_at':event['_voice_received_at'],'text':cleaned,'channel':'voice','direct_targets':sorted(set(re.findall(r'\[CQ:at,qq=([0-9]+)\]',raw_text))),'self_id':str(self_id)}
            native_ref=re.search(r'\[CQ:reply,id=(-?[0-9]{1,20})\]',raw_text)
            voice_source['reply_to']=native_ref[1] if native_ref else ''
            await asyncio.to_thread(voice_memory_store(str(BASE_DIR)).observe,voice_source)
            acknowledge_voice(BASE_DIR,session_key,str(message_id))
        except (OSError,sqlite3.Error):
            RECENT_EVENT_IDS.pop((session_key,str(message_id)),None)
            return {'voice_deferred':True}
    memory_nodes=[]
    state=engine.conversation_scheduler.groups.get(session_key)
    if (state and state.last_reply and 0<=time.time()-state.last_reply<=300
            and not state.listen_round and not addressed):
        try:
            from hakimi.memory.memory_store import store
            memory_nodes=await asyncio.to_thread(store(str(BASE_DIR)).topic_signature,session_key,cleaned)
        except (OSError,sqlite3.Error):
            pass
    instant_wake, reasons, clean_text = engine.record_and_score(
        event, cfg, cleaned, image_paths, memory_nodes, addressed=addressed)
    if not clean_text and not instant_wake and reasons:
        return
    if cold_settings(cfg).get('enable',False):
        try:
            reference=re.search(r'\[CQ:reply,id=(-?\d+)\]',raw_text)
            cold_store(str(BASE_DIR)).on_message(session_key,clean_text,user_id,message_id,cfg,time.time(),
                                               reference[1] if reference else '')
        except (OSError,sqlite3.Error) as exc:
            report_fault(BASE_DIR,'cold_topic_memory',exc)

    try:
        record_interaction(raw_text, session_key, user_id, message_id, BASE_DIR, self_id=self_id)
    except (OSError, ValueError) as exc:
        report_fault(BASE_DIR, "feeding", exc)

    with HISTORY_IO_LOCK, open(INBOX_LOG, "a", encoding="utf-8") as f:
        direct_targets = sorted(set(re.findall(r"\[CQ:at,qq=([0-9]+)\]", raw_text)))
        reply_ref = re.search(r"\[CQ:reply,id=(-?[0-9]{1,20})\]", raw_text)
        history_row = {
            "time": time.strftime("%H:%M:%S"),
            "received_at": RECENT_EVENT_IDS.get((session_key, str(message_id)), time.time()),
            "session_key": session_key,
            "message_id": event.get("message_id"),
            "user_id": user_id,
            "nickname": nickname,
            "text": clean_text or raw_text,
            "image_paths": list(dict.fromkeys(image_paths)),
            "direct_targets": direct_targets,
            "reply_to": reply_ref.group(1) if reply_ref else "",
            "self_id": str(self_id),
        }
        if event.get('_voice_ref'):
            history_row.update(voice_ref=str(message_id),channel='voice')
        f.write(json.dumps(history_row, ensure_ascii=False) + "\n")

    unread = engine.unread_counts.get(session_key, 0)
    score = engine.window_interest_score.get(session_key, 0.0)
    print(f"[{time.strftime('%H:%M:%S')}] {session_key} (未读:{unread} 兴趣:{score:.2f}) | 消息:{message_id} 文本:{len(clean_text or raw_text)}字 图片:{len(image_paths)}")

    row = engine.msg_lookup.get(str(message_id)) if message_id is not None else None
    followup = False
    independent_question = False
    semantic_text = followup_text(event.get("_voice_semantic") or raw_text) if prior is not None else ""
    if (prior is not None and row and row["session_key"] == session_key and clean_text
            and row["received_at"] >= prior["direct_messages"][-1]["received_at"]
            and cfg.get("lurker_schedule", {}).get("instant_wake_on_at_or_private", True)):
        from hakimi.chat.bot_registry import cooling
        from hakimi.core.owner import local_terms
        if not (cooling(BASE_DIR, user_id) or user_id in local_terms("no_instant_wake_ids")):
            from hakimi.bridge.followup_native import is_continuation
            previous = "\n".join(source.get("followup_text", followup_text(source["text"]))
                                 for source in prior["direct_messages"])
            followup = is_continuation(previous, semantic_text)
            independent_question = bool(re.match(
                r"^(?:另外(?:问|再问|还想问)|还有个问题|换个问题|顺便问|你(?:能|可以|知道|觉得)|帮我|哈基米)"
                r"[，,:：\s]*.*[?？]$", semantic_text, re.DOTALL))
    if (row and (instant_wake and addressed or followup or independent_question)
            and (not event.get('_voice_done') or time.time()-event['_voice_received_at']<=210)):
        # The raw semantic text excludes CQ wrappers and expanded quotes. Keep
        # voice transcripts in the existing voice store.
        if not event.get("_voice_ref"):
            row = dict(row, followup_text=followup_text(raw_text))
        if (prior is None and instant_wake and addressed
                and all(target == self_id for target in re.findall(r"\[CQ:at,qq=([^,\]]+)\]", raw_text))):
            # A turn the directed table does not track (e.g. a listening-window
            # reply to this author) can still absorb the message before dispatch.
            prior = undispatched_author_turn(session_key, user_id, cfg)
        # Until the request reaches the main model, any further message from
        # the same author joins it; afterwards only a recognised follow-up does.
        merge = prior is not None and (followup or pending_dispatch(prior, cfg))
        if not merge or len(prior["direct_messages"]) >= MAX_FOLLOWUP_SOURCES:
            prior = None
        enqueue_directed(session_key, row, score, reasons, cfg, prior)
    elif instant_wake and addressed and row is None:
        enqueue_wake_beacon(session_key, "即时唤醒(被@/私聊)", score, reasons, cfg)
    else:
        received_at = RECENT_EVENT_IDS.get((session_key, str(message_id)), time.time())
        if not adaptive_enabled(cfg):
            engine.arm_study_attention(session_key, cfg, received_at, base=BASE_DIR)
    # Observe + wake publication must stay atomic on the event loop. Yielding
    # between them can let the scheduler publish the same mention twice.
    try:
        from hakimi.memory.memory_store import store
        if not event.get('_voice_ref'):
            await asyncio.to_thread(store(str(BASE_DIR)).observe, history_row)
    except (OSError, sqlite3.Error) as exc:
        report_fault(BASE_DIR, "memory_index", exc)
    return {"handled":True}


def session_is_allowed(session_key: str, cfg: dict) -> bool:
    try:
        kind, target_id = session_key.split(":", 1)
    except (ValueError, AttributeError):
        return False
    profile = cfg.get("bot_profile", {})
    if kind == "private":
        return bool(profile.get("allow_private_chat", True))
    if kind != "group":
        return False
    active = {str(gid) for gid in profile.get("active_groups", [])}
    ignored = {str(gid) for gid in profile.get("ignored_groups", [])}
    return target_id not in ignored and (not active or target_id in active)


async def incoming_event_loop():
    while True:
        event = await INCOMING_EVENTS.get()
        try:
            await process_incoming_event(event)
        except Exception as exc:
            report_fault(BASE_DIR, "incoming_event_loop", exc)
            print(f"[接收处理失败] {type(exc).__name__}")
        finally:
            INCOMING_EVENTS.task_done()
