# Proactive participation loops: adaptive conversation scheduling,
# the legacy random window peek and cold-topic openings.
#
# Part of hakimi.bridge.bridge_daemon. It runs inside that module's namespace
# (bridge_daemon._load_parts) and is not imported on its own: names such as engine,
# BASE_DIR and load_config come from there, and tests patch them as bridge_daemon.<name>.


async def _wait_for_peek_signal(timeout):
    """Schedule changes only recalculate sleep; they are not fast/model wakes."""
    fast = asyncio.create_task(engine.fast_peek_event.wait())
    changed = asyncio.create_task(engine.study_schedule_event.wait())
    try:
        done, _ = await asyncio.wait({fast, changed}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if fast in done:
            return "fast"
        return "schedule" if changed in done else "timeout"
    finally:
        for task in (fast, changed):
            if not task.done():
                task.cancel()
        await asyncio.gather(fast, changed, return_exceptions=True)


async def random_window_peek_loop():
    while True:
        if adaptive_enabled(load_config()):
            await adaptive_conversation_loop()
        else:
            await legacy_random_window_peek_loop()


async def cold_topic_allowed(session):
    return False  # The active official adapter supplies its live permission check.


async def maybe_schedule_cold_topic(cfg,cold):
    if not cold or not ACTIVE_WS_CLIENTS:
        return
    try:
        candidate=cold.due(cfg,time.time())
        if not candidate:
            return
        if not await cold_topic_allowed(candidate):
            cold.permission_denied(candidate,time.time())
            return
        fresh=load_config()
        scheduler=engine.conversation_scheduler
        if (scheduler.choose(fresh,time.time())[0] is not None or any(
                scheduler.decide(key,fresh,time.time()).mode=='mention' for key in list(scheduler.groups))):
            return  # A foreground message may have arrived during the permission request.
        if cold.due(fresh,time.time())==candidate:
            info=fresh.get('group_weights',{}).get(candidate.split(':',1)[1],{})
            enqueue_wake_beacon(candidate,COLD_MODE,.5,['本群约20小时未收新消息，按历史尝试短话题'],fresh,info)
    except (OSError,sqlite3.Error) as exc:
        report_fault(BASE_DIR,'cold_topic_memory',exc)


async def adaptive_conversation_loop():
    reviews = {}
    print("[统一会话调度] 本地积累、相关续聊与活跃群退让已启用")
    while True:
        cfg = load_config()
        if not adaptive_enabled(cfg):
            return
        engine.study_schedule_event.clear()
        scheduler = engine.conversation_scheduler
        lane_coordinator = coordinator_for(BASE_DIR, cfg)
        snapshot = lane_coordinator.snapshot()
        for lane_snapshot in lane_coordinator.snapshots():
            scheduler.outcome(lane_snapshot, time.time())
        cold=None
        if cold_settings(cfg).get('enable',False):
            try:
                cold=cold_store(str(BASE_DIR))
                cold.bootstrap(cfg,time.time())
                cold.progress(snapshot,time.time())
            except (OSError,sqlite3.Error) as exc:
                report_fault(BASE_DIR,'cold_topic_memory',exc)
                cold=None
        if engine.trigger_queue or delivery_in_progress():
            for key in list(scheduler.groups):
                if scheduler.groups[key].pending:
                    scheduler.audit_decision(key, scheduler.decide(key, cfg, time.time()), time.time(), "busy")
            flush_trigger_queue_if_waiting()
            # All explicit mentions remain in the existing priority queue.
            # Keep accumulated inputs while a single-owner turn is in progress.
            try:
                mention_waits = [decision.wait for key in list(scheduler.groups)
                                 if (decision := scheduler.decide(key, cfg, time.time())).mode == "mention"
                                 and not decision.ready]
                await asyncio.wait_for(engine.study_schedule_event.wait(),
                                       timeout=max(.05, min([5, *mention_waits])))
            except asyncio.TimeoutError:
                pass
            continue
        # Background refinement must not hold up another group's explicit question.
        for key in list(reviews):
            state = scheduler.group(key)
            if not state.listen_round or (state.listen_cutoff or state.listen_due) != reviews[key]['through']:
                reviews.pop(key)
        waiting = {key for key, entry in reviews.items()
                   if entry.get('continuation_review') and not entry['continuation_review']['task'].done()
                   and scheduler.decide(key, cfg, time.time()).mode != 'mention'}
        for key in list(scheduler.groups):
            pending_decision = scheduler.decide(key, cfg, time.time())
            pending_mode = ('即时唤醒(被@/私聊)' if pending_decision.mode == 'mention' else
                            '被@后监听窗口' if pending_decision.mode == 'listening' else
                            '相关话题续聊' if pending_decision.mode == 'continuation' else '上下文积累判断')
            if lane_coordinator.available_lane({'session_key': key, 'wake_mode': pending_mode,
                    'conversation_lane': scheduler.group(key).reply_lane}) is None:
                waiting.add(key)
        session, decision = scheduler.choose(cfg, time.time(), exclude=waiting)
        if session:
            scheduler.audit_decision(session, decision, time.time(), "selection")
            mode = "即时唤醒(被@/私聊)" if decision.mode == "mention" else (
                "被@后监听窗口" if decision.mode == "listening" else "相关话题续聊" if decision.mode == "continuation" else "上下文积累判断")
            details = decision.metadata()
            reasons = [f"统一评分={details['score']}, 相关={details['relevance']}, 依据={details['basis']}, 活跃={details['activity']}, 参与负担={details['pressure']}"]
            selection = None
            from hakimi.transport.group_capabilities import can_autonomous
            if decision.mode != "mention" and not can_autonomous(BASE_DIR, session):
                scheduler.stop_listening(session)
                scheduler.consume(session)
                continue
            if decision.mode == "listening":
                state = scheduler.group(session)
                through = state.listen_cutoff or state.listen_due
                review = reviews.get(session)
                if review is None:
                    rows = await asyncio.to_thread(conversation_window_rows, session, state.listen_started, through, list(state.window_messages))
                    review = reviews[session] = {'through': through, 'rows': rows}
                rows = review['rows']
                from hakimi.bridge.conversation_judge import continuation_context
                selected = continuation_context(review, rows, state.listen_reply, BASE_DIR,
                    context=list(engine.context_windows.get(session,())), own_message_ids=list(state.own_ids),
                    source_message_ids=state.listen_source_ids, reply_trigger_id=state.listen_trigger_id, session_key=session)
                if review.get('continuation_review') and not state.listen_review_started:
                    state.listen_review_started = True
                    state.listen_next_check = time.time()+15
                    scheduler.save()
                if selected is None:
                    await asyncio.sleep(.5)
                    continue
                reviews.pop(session, None)
                # New @ messages received while the judge worked retain priority.
                if any(row[5] and row[0] > through for row in state.pending):
                    continue
                from hakimi.bridge.image_initiative import image_candidates, probability
                from hakimi.bridge.conversation_scheduler import actor, features, similarity
                from hakimi.social.social_behavior import behavior_for
                accepted_images = []
                for image_row in image_candidates(session, mode, rows, {str(row.get("message_id", "")) for row in rows}):
                    directed=image_row.get('direct_targets') or image_row.get('reply_to') or re.search(r'\[CQ:(?:at|reply),',str(image_row.get('text','')))
                    if directed and str(image_row.get('message_id','')) not in selected:continue
                    person = str(image_row.get("user_id", ""))
                    social = behavior_for(BASE_DIR, person, session, now=time.time(), config=cfg)
                    affinity = social.get("affinity")
                    if affinity is None:
                        affinity = cfg.get("user_bias", {}).get("users", {}).get(person, {}).get("affinity", 50)
                    related = similarity(features(image_row.get("text", "")), state.anchor | state.source)
                    relevance_probability = min(1.0, max(.65 if actor(person) == state.first_reply_author else .15, related))
                    if random.random() < probability(affinity)*relevance_probability:
                        accepted_images.append(str(image_row.get("message_id", "")))
                reviewed_ids = tuple(selected)
                selected = list(dict.fromkeys(selected+accepted_images))
                selection = {"message_ids": selected, "reviewed_message_ids": list(reviewed_ids),
                             "listen_trigger_id": state.listen_trigger_id,
                             "image_message_ids": accepted_images, "through": through,
                             "rows": [dict(row) for row in rows if str(row.get("message_id", "")) in set(selected)]}
                decision = scheduler.score_window_messages(session, cfg, time.time(), selection['rows'], reviewed_message_ids=reviewed_ids)
                if not selected:
                    from dataclasses import replace
                    decision = replace(decision, basis='review_failed' if review.get('continuation_review', {}).get('failed') else 'review_empty')
                selection['score'] = decision.score
                scheduler.audit_decision(session, decision, time.time(), 'refined_selection',
                    selection_counts={'candidates': len(rows), 'reviewed': len(reviewed_ids),
                                      'images': len(accepted_images), 'selected': len(selection['rows'])})
                if not selected or not decision.ready:
                    scheduler.reject_window_batch(session, through, time.time())
                    continue
                details = decision.metadata()
                reasons = [f"梳理后评分={details['score']}, 相关={details['relevance']}, 依据={details['basis']}, 活跃={details['activity']}, 参与负担={details['pressure']}"]
            enqueue_wake_beacon(session, mode, decision.score, reasons, cfg, continuation_selection=selection)
            # If a worker is unavailable, do not spin on a still-ready group.
            await asyncio.sleep(.5)
            continue
        await maybe_schedule_cold_topic(cfg,cold)
        waits = [scheduler.decide(key, cfg, time.time()).wait for key in list(scheduler.groups)
                 if scheduler.groups[key].pending or scheduler.groups[key].listen_round]
        for key in list(scheduler.groups):
            if scheduler.groups[key].pending:
                scheduler.audit_decision(key, scheduler.decide(key, cfg, time.time()), time.time(), "selection")
        delay = max(.5, min([1.0 if reviews else 30.0, *waits]))
        try:
            await asyncio.wait_for(engine.study_schedule_event.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass


async def legacy_random_window_peek_loop():
    """支持【打盹长周期】与【余温/爆发快速唤醒】的双态动态巡检协程"""
    next_regular_at = time.monotonic() if getattr(engine, "recovered_unread_pending", False) is True else None
    engine.recovered_unread_pending = False
    while True:
        cfg = load_config()
        if adaptive_enabled(cfg):
            return
        lurk_cfg = cfg.get("lurker_schedule", {})
        min_s = lurk_cfg.get("min_interval_seconds", 180)
        max_s = lurk_cfg.get("max_interval_seconds", 480)
        # 深夜 00:00~08:00 拉长普通周期；指定学习群的新消息另有150秒检查上界。
        cur_hour = time.localtime().tm_hour
        if 0 <= cur_hour < 8:
            min_s = max(360, min_s * 2)
            max_s = max(900, int(max_s * 1.8))
        if next_regular_at is None:
            wait_s = random.randint(min_s, max_s)
            next_regular_at = time.monotonic() + wait_s
            print(f"   [哈基米动态巡检器] 常态打盹窗口 {wait_s}s ({wait_s/60:.1f}m)，若遇热聊余温/消息爆发将提前秒级唤醒...")

        engine.fast_peek_event.clear()
        engine.study_schedule_event.clear()
        study_due = engine.next_study_attention_deadline(cfg, base=BASE_DIR)
        effective_due = min(next_regular_at, study_due) if study_due is not None else next_regular_at
        woken_fast = False
        remaining = max(0, effective_due - time.monotonic())
        if remaining > 0:
            signal = await _wait_for_peek_signal(remaining)
            if signal == "schedule":
                continue
            if signal == "fast":
                woken_fast = True
                # A study receipt may arrive together with a hot-group signal.
                # Respect its newly shortened deadline before applying fast delay.
                study_due = engine.next_study_attention_deadline(cfg, base=BASE_DIR)
                if study_due is not None:
                    effective_due = min(effective_due, study_due)
                fast_delay = min(random.randint(6, 9), max(0, effective_due - time.monotonic()))
                print(f"   ⚡ [动态提速] 检测到余温接话或群聊爆发，将在 {fast_delay}s 后提前窥屏！")
                await asyncio.sleep(fast_delay)
        engine.check_skip_and_expired_feedback()
        cfg = load_config()
        lurk_cfg = cfg.get("lurker_schedule", {})
        if not lurk_cfg.get("enable_random_window_peek", True):
            next_regular_at = None
            engine.clear_study_attention()
            continue
        # A configuration change during sleep may remove the early slot while
        # leaving ordinary participation authorized. Preserve the original
        # ordinary deadline instead of accelerating an unrelated group.
        study_due = engine.next_study_attention_deadline(cfg, base=BASE_DIR)
        effective_due = min(next_regular_at, study_due) if study_due is not None else next_regular_at
        regular_due = time.monotonic() >= effective_due
        if not regular_due and not woken_fast:
            continue
        if coordinator_for(BASE_DIR, cfg).snapshot().get("status") in ("queued", "primary_active", "fallback_active") or engine.trigger_queue:
            flush_trigger_queue_if_waiting()
            # Preserve an overdue ordinary slot while the current turn finishes,
            # but do not spin or enqueue extra model work in the meantime.
            await asyncio.sleep(5)
            continue

        fast_only = woken_fast and not regular_due
        if regular_due:
            next_regular_at = None
        sk, score, reasons = engine.pick_session_for_random_peek(cfg, fast_only=fast_only)
        if not fast_only:
            # Unselected eligible groups retain their due slot. Invalid/no-match
            # deadlines are consumed so they cannot create a zero-delay loop.
            engine.clear_study_attention(sk)
        if sk:
            mode = "低频尝试参与" if reasons and reasons[0].startswith("低频尝试参与") else "随机时间窗窥屏"
            enqueue_wake_beacon(sk, mode, score, reasons, cfg)
        elif not fast_only:
            pro_sk, pro_info, pro_reasons = engine.pick_group_for_proactive_topic(cfg)
            if pro_sk:
                enqueue_wake_beacon(pro_sk, "冷场主动抛话题", float(pro_info.get("weight", 1.0)), pro_reasons, cfg, pro_info)
            else:
                idle_m = int((time.time() - engine.last_any_wake_time) / 60)
                thresh_m = int(engine.next_proactive_threshold / 60)
                print(f"   [{time.strftime('%H:%M:%S')}] 动态巡检：暂无达标消息 (静默 {idle_m}/{thresh_m}m)，继续打盹~")
