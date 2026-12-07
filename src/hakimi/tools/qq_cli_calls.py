"""The ``call`` subcommand of qq_cli: one catalog tool call, dispatched to its implementation.

``qq_cli._cmd_call`` passes its own namespace in; ``qq_cli`` re-exports the helpers here.
"""
import json
import re
import sqlite3
import time

from hakimi.tools.bot_tools import ToolError


REVIEW_CALLS = {"memory.read", "memory.search", "memory.graph", "memory.social",
                "memory.social_append", "reply.skip", "turn.failure"}


def _memory_ids(value):
    if isinstance(value, (list, tuple)):
        parts = list(value)
    else:
        parts = re.split(r"[,，\s]+", str(value or "").strip())
    result = []
    for part in parts:
        text = str(part).strip().upper().removeprefix("M")
        if text.isdigit():
            result.append("M" + text)
    return list(dict.fromkeys(result))


def _auto_session_evidence(base, session, target_id, payload=None):
    """Auto-bind recent visible chat M ids in the current session when scoring without explicit M ids."""
    if not re.fullmatch(r"[1-9][0-9]{0,19}", str(target_id or "")):
        return []
    try:
        from hakimi.memory.memory_lifecycle import _evidence_rows
        from hakimi.core.context_window import select_context
        rows, target = select_context(payload or {})
        found = _evidence_rows(base, session, rows, {"user_id": str(target_id), "message_id": target.get("message_id", "")}, time.time())
        if found:
            return [item["memory_id"] for item in found[:4]]
    except Exception:
        pass
    try:
        from hakimi.memory.memory_store import store
        with store(str(base)).db() as db:
            rows = db.execute(
                "SELECT id FROM records WHERE kind='chat' AND state NOT IN ('deleted','retracted') "
                "AND session=? AND user_id=? AND trim(COALESCE(text,''))!='' "
                "ORDER BY at DESC,id DESC LIMIT 4",
                (str(session), str(target_id)),
            ).fetchall()
        return ["M" + str(int(row["id"])) for row in rows]
    except Exception:
        return []


def dispatch_call(args, cli):
    """Thin aliases over existing implementations; no new execution authority."""
    # ``cli`` is the qq_cli namespace (its globals()).  The lease check, state paths and
    # command functions are read from it at call time, so patches on qq_cli apply here too.
    BASE_DIR = cli["BASE_DIR"]
    TurnCoordinator = cli["TurnCoordinator"]
    current_context = cli["current_context"]
    run_tool = cli["run_tool"]
    _review_context = cli["_review_context"]
    cmd_reply = cli["cmd_reply"]
    cmd_skip = cli["cmd_skip"]
    cmd_progress = cli["cmd_progress"]
    cmd_report_failure = cli["cmd_report_failure"]
    cmd_mem_append = cli["cmd_mem_append"]
    cmd_save_sticker = cli["cmd_save_sticker"]
    import contextlib
    import io
    from types import SimpleNamespace
    from hakimi.prompt.tool_catalog import BY_NAME, describe
    from hakimi.tools.drawing_intent import TOOL as DRAW_TOOL, offered as offer_drawing
    name = args.call_name
    if name not in BY_NAME:
        raise ToolError("未知工具名")
    try:context = current_context(args.session, args.turn)
    except ToolError:
        if name in {"reply.send", "files.send", "chat.export", "math.send"}:
            from hakimi.models.provider_health import ProviderHealth
            try:ProviderHealth(BASE_DIR).late_reply(args.turn, args.session)
            except (OSError, sqlite3.Error):pass
        raise
    review = _review_context(context)
    if review and name not in REVIEW_CALLS:
        raise ToolError("内部记忆反思只允许memory.read/search/graph/social与reply.skip；禁止发送消息、文件、公式或运行其他工具")
    props = BY_NAME[name]["inputSchema"]["properties"]
    data = {key: getattr(args, key) for key in props if getattr(args, key, None) is not None}
    if name in {'memory.social','memory.social_append'}:
        from hakimi.memory.voice_receipts import has_voice,scoped_saved_receipt
        if has_voice(BASE_DIR,TurnCoordinator(BASE_DIR).snapshot().get('payload',{})):
            print(json.dumps(scoped_saved_receipt(),ensure_ascii=False));return
    if name in {'voice.speak','voice.hum'}:
        from hakimi.voice.tts import speak
        coordinator=TurnCoordinator(BASE_DIR);claim=coordinator.snapshot();claim['token']=args.turn
        print(json.dumps(speak(BASE_DIR,claim,coordinator,'gemini',data.get('text'),hum=name=='voice.hum'),ensure_ascii=False));return
    if name == DRAW_TOOL:
        from hakimi.tools.drawing_delivery import draw
        result = draw(BASE_DIR, TurnCoordinator(BASE_DIR), args.turn, context.get('provider'), data)
        print(json.dumps(result, ensure_ascii=False))
        return
    if name == 'video.watch_attachment':
        from hakimi.tools.qq_video import watch
        coordinator = TurnCoordinator(BASE_DIR)
        state = coordinator.snapshot()
        if state.get('owner_token') != args.turn:
            raise ToolError('本轮已过期')
        report = watch(BASE_DIR, state['payload'], data.get('ref'), owner=args.turn,
                       is_active=lambda:coordinator.check_token(args.turn, 'gemini'))
        report.pop('_frame_path', None)
        print(json.dumps(report,ensure_ascii=False))
        return
    if name == 'members.mention':
        from hakimi.chat.member_mentions import mention
        print(json.dumps(mention(BASE_DIR,TurnCoordinator(BASE_DIR),args.turn,'gemini',**data),ensure_ascii=False))
        return
    if name == 'diary.read':
        from hakimi.features.diary_store import read_entry,day_value
        row=read_entry(BASE_DIR,data.get('day'))
        print(json.dumps({k:row[k] for k in ('day','title','text','image_prompt')},ensure_ascii=False))
        return
    if name == 'diary.export':
        from hakimi.features.diary_store import submit_export,wait_sent
        try:
            result=submit_export(TurnCoordinator(BASE_DIR),args.turn,'gemini',data,BASE_DIR)
            if not result['accepted']:raise ValueError(result['reason'])
            wait_sent(BASE_DIR,result['reply_id'])
        except (ValueError,RuntimeError) as exc:raise ToolError(str(exc)) from exc
        print('成功')
        return
    if name == 'daily_report.read':
        from hakimi.tools.daily_report_store import read_report
        try:
            row = read_report(BASE_DIR, data.get('day'))
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        print(json.dumps(row, ensure_ascii=False))
        return
    if name == 'daily_report.send':
        from hakimi.tools.daily_report_intent import mark_delivered
        from hakimi.tools.daily_report_store import submit_send, wait_sent
        try:
            result = submit_send(TurnCoordinator(BASE_DIR), args.turn, 'gemini', data.get('day'), BASE_DIR, text=data.get('text'))
            if not result['accepted']:
                raise ValueError(result['reason'])
            wait_sent(BASE_DIR, result['reply_id'])
            mark_delivered(BASE_DIR, args.session, result['day'])
        except (ValueError, RuntimeError) as exc:
            raise ToolError(str(exc)) from exc
        print('成功')
        return
    if name == 'math.send':
        from hakimi.tools.math_render import submit, wait_sent
        try:
            result=submit(TurnCoordinator(BASE_DIR),args.turn,'gemini',data,BASE_DIR)
            if not result['accepted']:raise ValueError('公式未提交：'+result['reason'])
            wait_sent(BASE_DIR,result['reply_id'],timeout=result['wait_seconds'])
        except ValueError as exc:raise ToolError(str(exc)) from exc
        print('成功')
        return
    if name == "tools.list":
        try:
            state = TurnCoordinator(BASE_DIR).snapshot()
            include_drawing = state.get('owner_token') == args.turn and offer_drawing(state['payload'], BASE_DIR)
            output = describe(data.get("tool_name"), include_drawing=include_drawing)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
    elif name in {"web.search", "web.read","web.sources"}:
        from hakimi.web.web_access import run
        payload=TurnCoordinator(BASE_DIR).snapshot().get('payload',{})
        if payload.get('session_key')!=args.session:raise ToolError('搜索会话不匹配')
        output = run(name, data, 15,BASE_DIR,payload)
    elif name == "images.list":
        from hakimi.core.media_codes import code_map
        output = {"images": [{"code": code, "path": path}
                             for path, code in code_map(context.get("allowed_image_paths", [])).items()]}
    elif name == "files.list":
        from hakimi.chat.file_delivery import directory, menu
        output = {"files": menu(args.session, BASE_DIR, limit=64), "output_directory": str(directory(args.session, BASE_DIR))}
    elif name == "stickers.list":
        from hakimi.models.fallback_style import sticker_menu
        output = {"stickers": sticker_menu(TurnCoordinator(BASE_DIR).snapshot().get("payload", {}), BASE_DIR)}
    elif name == "voice.read":
        from hakimi.memory.voice_receipts import read as read_voice
        output=read_voice(BASE_DIR,args.session,data["message_id"],data.get("offset",0),data.get("limit",3000))
        if output.get("text"):
            from hakimi.memory.voice_receipts import mark_turn
            mark_turn(BASE_DIR,args.session,TurnCoordinator(BASE_DIR).snapshot().get("trigger_id",""))
    elif name == "memory.read":
        from hakimi.memory.memory_store import store
        from hakimi.tools.memory_result import memory_read_result
        record = store(str(BASE_DIR)).read(
            data["memory_id"], args.session, context.get("visible_users", {}),
            cross_groups=True, offset=data.get("offset", 0), limit=data.get("limit", 3000),
            source=data.get("source", "note"))
        if record is None:
            raise ToolError("该记忆不存在或不属于当前可读范围")
        if record.get('channel')=='voice':
            from hakimi.memory.voice_receipts import mark_turn
            mark_turn(BASE_DIR,args.session,TurnCoordinator(BASE_DIR).snapshot().get('trigger_id',''))
        output = memory_read_result(record)
    elif name == "memory.search":
        from hakimi.memory.memory_store import store
        from hakimi.core.context_window import select_context
        payload = TurnCoordinator(BASE_DIR).snapshot().get("payload", {})
        if not payload:
            payload = {"session_key": args.session, "recent_context_messages": []}
        rows,target=select_context(payload)
        cross=data.get('scope','current')=='all_groups'
        retrieval_limit = max(1, min(12, int(data.get('limit') or 6)))
        output = {"scope":'all_groups' if cross else 'current',"memories":store(str(BASE_DIR)).retrieve(
            args.session,rows,target,query=str(data.get('query') or target.get('text',''))[:300],
            cross_groups=cross,budget=retrieval_limit * 200,limit=retrieval_limit,explain=True)}
        if any('[语音:' in line for line in output['memories']):
            from hakimi.memory.voice_receipts import mark_turn
            mark_turn(BASE_DIR,args.session,payload.get('trigger_id',''))
    elif name == "memory.graph":
        from hakimi.memory.memory_store import store
        from hakimi.memory.memory_graph import compact_graph
        cross = data.get('scope', 'current') == 'all_groups'
        focus_type = 'person' if data.get('person_id') else 'topic' if data.get('topic') else 'memory' if data.get('memory_id') else None
        focus_id = data.get('person_id') or data.get('memory_id') or None
        output = store(str(BASE_DIR)).graph(
            args.session, context.get("visible_users", {}), cross_groups=cross,
            focus_type=focus_type, focus_id=focus_id, topic=data.get('topic'),
            depth=data.get('depth', 1), limit=data.get('limit', 24),
            evidence_limit=2)
        output = compact_graph(output)
    elif name in {"memory.social", "memory.social_append"}:
        from hakimi.social.social_record import record_social; from hakimi.social.social_fields import SocialError
        from hakimi.core.context_window import select_context
        author_provider = context.get("provider", "gemini")
        if author_provider not in {"gemini", "dsh"}:
            raise ToolError("当前后端尚未支持关系记忆来源标注")
        note = data.get("note")
        target_id = str(data.get("target_id") or "")
        subject_id = data.get("subject_id") or "hakimi"
        mode = "append" if name == "memory.social_append" else (data.get("mode") or "replace")
        has_score = any(data.get(k) is not None for k in ("affinity", "closeness", "confidence"))
        evidence_input = data.get("evidence_memory_ids") or []
        payload = TurnCoordinator(BASE_DIR).snapshot().get("payload", {})
        if review:
            candidates = {str(item.get("person_id", "")): item for item in review.get("candidates", [])
                          if isinstance(item, dict)}
            if target_id not in candidates:
                raise ToolError("内部反思只能评价本轮候选人物")
            candidate_evidence = {str(value) for value in
                                  candidates[target_id].get("evidence_memory_ids", [])}
            selected_evidence = _memory_ids(evidence_input)
            if selected_evidence and any(value not in candidate_evidence
                                         for value in selected_evidence):
                raise ToolError("内部反思只能引用本轮为该人物提供的证据M编号")
            if not selected_evidence and has_score and subject_id == "hakimi":
                selected_evidence = [str(value) for value in
                                     candidates[target_id].get("evidence_memory_ids", [])][:8]
            # A candidate may receive a pure-text subjective note without evidence;
            # record_social still enforces the Gemini/subject/no-score boundary.
            evidence_input = selected_evidence
        elif not _memory_ids(evidence_input) and has_score and subject_id == "hakimi":
            evidence_input = _auto_session_evidence(BASE_DIR, args.session, target_id, payload)
        origin = select_context(payload)[1].get("message_id", "") if payload else ""
        origin = str(origin or args.turn or "")
        if not origin and review:
            origin = "review:" + str(review.get("review_id", ""))
        try:
            output = record_social(
                BASE_DIR, args.session, note, target_id,
                subject_id=subject_id,
                relationship_type=data.get("relationship_type") or "",
                affinity=data.get("affinity"), closeness=data.get("closeness"),
                confidence=data.get("confidence"),
                evidence_memory_ids=evidence_input,
                provider=author_provider,
                provenance="dsh_assisted" if author_provider == "dsh" else "gemini_manual",
                origin_message_id=origin,
                reason=data.get('reason') or '',
                impact=data.get('impact') or 'ordinary',
                mode=mode,
            )
        except SocialError as exc:
            raise ToolError(exc.message) from exc
        if review:
            try:
                from hakimi.curation.personal_review import mark_written
                mark_written(BASE_DIR, review.get("review_id", ""), target_id, output)
            except (OSError, ValueError):
                pass
    else:
        aliases = {"time.now": "time", "runtime.status": "status", "calculator.evaluate": "calculator", "context.read": "context", "video.watch": "bilibili_video", "video.watch_miniapp": "qq_miniapp_video"}
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured):
            if name in aliases:
                output = run_tool(aliases[name], args.session, data, BASE_DIR)
                print(json.dumps(output, ensure_ascii=False))
            else:
                common = {"session": args.session, "turn": args.turn}
                if name == "reply.send":
                    cmd_reply(SimpleNamespace(**common, text=data.get("text", ""), sticker=data.get("sticker", ""),
                        reply_to=data.get("reply_to", ""), interaction=data.get('interaction'),
                        video_frame=data.get('video_frame')))
                elif name in {"files.send", "chat.export"}:
                    spec = {key: value for key,value in data.items() if key != "text"}
                    if name == "chat.export":spec.update(export=True, name=data.get("name", "聊天摘录.txt"))
                    cmd_reply(SimpleNamespace(**common, text=data.get("text", ""), sticker="", reply_to="", files=[spec]))
                elif name == "reply.skip":
                    cmd_skip(SimpleNamespace(**common))
                elif name == "turn.progress":
                    cmd_progress(SimpleNamespace(**common))
                elif name == "turn.failure":
                    cmd_report_failure(SimpleNamespace(**common, reason=data["reason"]))
                elif name == "memory.remember":
                    cmd_mem_append(SimpleNamespace(**common, kind=data.get("kind", "preference"), note=data["note"],
                        source=data.get("source", ""), user_id=data.get("user_id", ""), key=data.get("key", ""),
                        evidence=data.get('evidence',''), topics=data.get('topics',''),
                        related_memory_ids=data.get('related_memory_ids','')))
                elif name == "stickers.collect":
                    cmd_save_sticker(SimpleNamespace(**common, url=data["image"], name=data["filename"]))
        text = captured.getvalue().strip()
        try:
            output = json.loads(text)
        except ValueError:
            output = {"message": text}
    print(json.dumps({"tool": name, "ok": True, "result": output}, ensure_ascii=False))
    return output
