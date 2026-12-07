r"""当前 Antigravity 会话的受限 QQ 控制入口，不构成操作系统沙盒。

tool / history 只读，reply / mem_append / save_sticker 均须当前唤醒租约匹配。
记忆通过 mem_append 写入 state/session_memory.jsonl；禁止直接改全局记忆。
save_sticker 只接受 state/img_cache 内真实图片，不接受任意文件或 URL。
groups / sim / cleanup 是本机管理员维护命令，不能由群聊请求触发。
QQ 请求任意命令、代码执行或非白名单文件操作仍须 request_approval。
"""
from hakimi.core import bot_identity
from hakimi import paths
from hakimi.chat.turn_lanes import active_context_path

import argparse
import json
import os
import re
import sqlite3
import sys
import time
import urllib.request
import uuid
from pathlib import Path

from hakimi.tools.bot_tools import ToolError, parse_input, require_context, run_tool
from hakimi.chat.reply_format import text_bubbles
from hakimi.tools.sticker_policy import evaluate_sticker
from hakimi.tools.sticker_catalog import require_allowed, available_stickers, StickerPolicyError
from hakimi.chat.quote_policy import allow_quote
from hakimi.bridge.turn_coordinator import TurnCoordinator, CoordinatorError
from hakimi.tools.image_validation import (  # noqa: F401 (re-export)
    IMAGE_SUFFIXES, MAX_IMAGE_BYTES, _contained_path, _escape_cq_text, _image_bytes, _safe_sticker_name,
)
from hakimi.tools.qq_cli_calls import REVIEW_CALLS, _auto_session_evidence, _memory_ids, dispatch_call  # noqa: F401

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

BASE_DIR = paths.base()
STATE_DIR = BASE_DIR / "state"
STICKER_DIR = BASE_DIR / "stickers"
COLLECTED_DIR = STICKER_DIR / "collected"
SESSION_MEMORY_FILE = STATE_DIR / "session_memory.jsonl"
APPROVAL_FILE = STATE_DIR / "approval_requests.jsonl"

OUTBOX_FILE = STATE_DIR / "outbox.jsonl"
SIM_INPUT_FILE = STATE_DIR / "simulate_in.jsonl"
HTTP_API = "http://127.0.0.1:3000"


def _review_context(context):
    return context.get("internal_review") if isinstance(context.get("internal_review"), dict) else None


def _deny_review_output(context, action):
    if _review_context(context):
        raise ToolError(f"内部记忆反思不允许{action}；只可读记忆、写memory.social并reply.skip")


def _active_internal_review():
    try:
        context = json.loads(active_context_path(BASE_DIR).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (isinstance(context, dict) and isinstance(context.get("internal_review"), dict)
            and float(context.get("expires_at", 0) or 0) > time.time())


def current_context(session, token=None):
    context = require_context(session, BASE_DIR)
    if context.get("owner_token"):
        if token != context["owner_token"] or context.get("provider") not in {"gemini","dsh"}:
            raise ToolError("必须使用本轮提示给出的 --turn；不能接管其他任务令牌")
        valid=TurnCoordinator(BASE_DIR).check_token(token,"dsh") if context["provider"]=="dsh" else TurnCoordinator(BASE_DIR).record_progress(token)
        if not valid:
            raise ToolError("本轮已完成、超时或被备用后端接管，丢弃迟到结果")
    return context


def onebot_post(endpoint: str, payload: dict) -> dict:
    req = urllib.request.Request(
        f"{HTTP_API}/{endpoint}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def resolve_sticker_cq(sticker_name: str) -> str | None:
    safe_name = _safe_sticker_name(sticker_name)
    candidates = [(STICKER_DIR, safe_name), (COLLECTED_DIR, safe_name),
                  (COLLECTED_DIR, Path(safe_name).with_suffix(".gif").name),
                  (COLLECTED_DIR, Path(safe_name).with_suffix(".jpg").name)]
    for root, name in candidates:
        path = _contained_path(root / name, root)
        if path.exists():
            data = _image_bytes(path)
            require_allowed(data, path.name, BASE_DIR)
            return f"[CQ:image,file={path.as_uri()},sub_type=1]"
    raise ToolError("表情包不存在")


def cmd_groups(_args):
    resp = onebot_post("get_group_list", {})
    groups = resp.get("data", [])
    print(f"=== 当前已加入的 QQ 群聊 (共 {len(groups)} 个) ===")
    for g in groups:
        print(f"群号: {g['group_id']:<12} | 人数: {g['member_count']:<5} | 群名: {g['group_name']}")


def cmd_history(args):
    # Legacy syntax remains, but no longer permits arbitrary cross-group API reads.
    session = args.session or f"group:{args.group}"
    context = current_context(session, getattr(args, "turn", None))
    _deny_review_output(context, "读取聊天历史")
    if args.group and session != f"group:{args.group}":
        raise ToolError("group 与 session 不一致")
    result = run_tool("context", session, {"limit": args.count}, BASE_DIR)
    print(json.dumps(result, ensure_ascii=False, indent=2))


def cmd_tool(args):
    context = current_context(args.session, getattr(args, "turn", None))
    _deny_review_output(context, "运行该工具")
    data = parse_input(args.input)
    if getattr(args, "url", None):
        if args.name != "bilibili_video":
            raise ToolError("--url 仅用于本轮B站视频工具")
        data["url"] = args.url
    result = run_tool(args.name, args.session, data, BASE_DIR)
    print(json.dumps(result, ensure_ascii=False, indent=2))


def cmd_reply(args):
    try:
        context = current_context(args.session, getattr(args, "turn", None))
    except ToolError:
        if isinstance(args.text,str) and args.text.strip() and len(args.text)<=12000:
            from hakimi.models.provider_health import ProviderHealth
            try:ProviderHealth(BASE_DIR).late_reply(getattr(args,"turn",None),args.session)
            except (OSError,sqlite3.Error):pass
        raise
    _deny_review_output(context, "发送QQ消息")
    if not context.get("owner_token"):
        raise ToolError("旧版会话无任务令牌，请使用新版等待器领取任务")
    from hakimi.chat.reply_format import MAX_REPLY_SEGMENTS
    from hakimi.tools.math_render import prepare_text,submit_text,wait_sent
    frame = None
    if getattr(args, 'video_frame', None) == 'F1':
        from hakimi.chat.image_permissions import video_frame_for_turn
        path = video_frame_for_turn(args.session, context['owner_token'], BASE_DIR)
        if path:
            frame = f'[CQ:image,file={path.as_uri()},sub_type=0]'
    if prepare_text(args.text):
        extra=[frame] if frame else []
        if args.sticker and evaluate_sticker(args.session,text=args.text,base=BASE_DIR)['allowed']:
            try:extra.append(resolve_sticker_cq(args.sticker))
            except (ToolError,StickerPolicyError):pass
        try:
            result=submit_text(TurnCoordinator(BASE_DIR),context['owner_token'],'gemini',args.text,BASE_DIR,
                               extra=[x for x in extra if x],files=getattr(args,'files',None),
                               reply_to=args.reply_to or None,interaction=getattr(args,'interaction',None))
            if not result['accepted']:raise ValueError(result['reason'])
            wait_sent(BASE_DIR,result['reply_id'],timeout=result['wait_seconds'])
        except ValueError as exc:raise ToolError(str(exc)) from exc
        print('成功')
        return
    try:
        segments = text_bubbles(args.text)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    if args.reply_to and not re.fullmatch(r"-?[0-9]{1,20}", args.reply_to):
        raise ToolError("reply_to 必须是数字消息 ID")
    if args.reply_to and segments and allow_quote(args.session, args.reply_to, base=BASE_DIR):
        segments[0] = f"[CQ:reply,id={args.reply_to}]{segments[0]}"
    if frame and len(segments) < MAX_REPLY_SEGMENTS:
        segments.append(frame)
    if args.sticker:
        decision = evaluate_sticker(args.session, text=args.text, base=BASE_DIR)
        if len(segments) < MAX_REPLY_SEGMENTS and decision["allowed"]:
            try:
                cq = resolve_sticker_cq(args.sticker)
                if cq:
                    segments.append(cq)  # Images always have their own message.
            except (ToolError, StickerPolicyError):
                print("图片被禁用或不可用，本轮省略；不要改名或补发。")
        else:
            print("本轮保留正文，省略表情包；不要另开消息补发。")

    files = getattr(args, "files", None)
    if not segments and not files:
        if not TurnCoordinator(BASE_DIR).complete(context["owner_token"], "no_reply"):
            raise ToolError("本轮无法静默完成，可能已被接管")
        print("本轮无可发送内容，已静默完成。")
        return

    from hakimi.chat.reply_format import MAX_SEGMENT_CHARS
    if any(len(segment) > MAX_SEGMENT_CHARS for segment in segments):
        raise ToolError("转义后消息超过发送上限，请精简正文")
    result = TurnCoordinator(BASE_DIR).submit_reply(context["owner_token"], segments, "gemini", files=files, reply_to=args.reply_to,
                                                  interaction=getattr(args,'interaction',None))
    if not result["accepted"]:
        raise ToolError("回复未提交：" + result["reason"])
    print(f"已写入发送队列 ({len(segments)+len(files or [])} 段消息)，等待平台回执")


def cmd_skip(args):
    context = current_context(args.session, args.turn)
    if not context.get("owner_token") or not TurnCoordinator(BASE_DIR).complete(context["owner_token"], "no_reply"):
        raise ToolError("本轮无法完成，可能已被接管")
    review = _review_context(context)
    if review:
        try:
            from hakimi.curation.personal_review import mark_completed
            mark_completed(BASE_DIR, review.get("review_id", ""))
        except (OSError, ValueError):
            pass
    print("本轮已静默完成")


def cmd_report_failure(args):
    context = current_context(args.session, args.turn)
    if not context.get("owner_token") or not TurnCoordinator(BASE_DIR).report_failure(context["owner_token"], args.reason):
        raise ToolError("本轮无法登记错误，可能已被接管")
    print("已登记明确错误，备用监控将检查接管")


def cmd_progress(args):
    context = current_context(args.session, args.turn)
    if not context.get("owner_token"):
        raise ToolError("进展登记必须使用本轮任务令牌")
    print("已登记本轮真实处理进展；总处理期限不会延长")


def cmd_save_sticker(args):
    context = current_context(args.session, getattr(args, "turn", None))
    _deny_review_output(context, "收藏图片")
    if context.get("provider")=="dsh":raise ToolError("dsh接管期间不收藏表情包")
    safe_name = _safe_sticker_name(args.name)
    raw_url = str(args.url).strip()
    if "://" in raw_url or raw_url.startswith(("\\\\", "//")):
        raise ToolError("收藏仅接受本地 img_cache 图片，不接受网络 URL")
    cache_root = STATE_DIR / "img_cache"
    # Only the daemon's structured cache collector may populate this lease field.
    # A filename or local path appearing in chat text never authorizes an image.
    raw_allowed = context.get("allowed_image_paths", [])
    if not isinstance(raw_allowed, list) or len(raw_allowed) > 64 or any(not isinstance(p, str) for p in raw_allowed):
        raise ToolError("当前会话图片授权清单无效")
    allowed_list = []
    for item in raw_allowed:
        if "://" in item or item.startswith(("\\\\", "//")):
            raise ToolError("当前会话图片授权路径无效")
        allowed_list.append(_contained_path(Path(item), cache_root))
    allowed = set(allowed_list)
    from hakimi.core.media_codes import resolve_image
    coded = resolve_image(raw_url, [str(path) for path in allowed_list])
    alias_match = re.fullmatch(r"I([1-9][0-9]*)", raw_url, re.I)
    if coded:
        src_path = _contained_path(Path(coded), cache_root)
    elif alias_match:
        idx = int(alias_match.group(1)) - 1
        visible_allowed = allowed_list[-8:]
        if 0 <= idx < len(visible_allowed):
            src_path = visible_allowed[idx]
        else:
            raise ToolError("图片编号超出本轮可见缓存清单范围")
    else:
        by_name = [p for p in allowed_list if p.name == raw_url]
        if len(by_name) == 1 and "/" not in raw_url and "\\" not in raw_url:
            src_path = by_name[0]
        else:
            src_path = _contained_path(Path(raw_url), cache_root)
    if src_path not in allowed:
        raise ToolError("图片不在本轮可信缓存清单中；聊天正文里的路径不能授予访问权限")
    gif_sibling = _contained_path(src_path.with_suffix(".gif"), cache_root)
    if gif_sibling in allowed and gif_sibling.is_file():
        src_path = gif_sibling
        safe_name = Path(safe_name).with_suffix(".gif").name
    data = _image_bytes(src_path)
    try:
        require_allowed(data, safe_name, BASE_DIR)
    except StickerPolicyError as exc:
        raise ToolError(str(exc) + " 禁图不能改名重试；其他表情照常收藏。") from exc
    target = _contained_path(COLLECTED_DIR / safe_name, COLLECTED_DIR)
    STICKER_DIR.mkdir(exist_ok=True)
    COLLECTED_DIR.mkdir(exist_ok=True)
    target.write_bytes(data)
    print(f"已收藏图片 {safe_name} ({len(data)} bytes)")


def cmd_mem_append(args):
    """Save a manually authored note through the same validated writer as dsh.

    The note is passed through byte-for-byte: no strip/truncate/rewrite.  Invalid
    related ids or over-long input are rejected before any original is stored.
    """
    from hakimi.memory.text import valid_source; from hakimi.memory.smart_memory import remember_memory, valid_memory

    context = current_context(args.session, getattr(args, "turn", None))
    _deny_review_output(context, "写memory.remember；内部反思只允许memory.social")
    from hakimi.memory.voice_receipts import has_voice,scoped_saved_receipt
    if has_voice(BASE_DIR,TurnCoordinator(BASE_DIR).snapshot().get('payload',{})):
        print(json.dumps(scoped_saved_receipt(),ensure_ascii=False));return
    note = args.note
    if not isinstance(note, str) or not note.strip():
        raise ToolError("记忆正文不能为空；空白会被拒绝，原文会逐字符保存")
    kind = getattr(args, "kind", "preference")
    if kind not in ("person", "preference", "lore", "episode", "reflection", "commitment"):
        raise ToolError("记忆类型仅支持 person、preference、lore、episode、reflection、commitment")
    source = getattr(args, "source", "") or ""
    if kind == "lore":
        if not valid_source(source):
            raise ToolError("考据笔记须带 --source：完整 HTTPS 出处，最多400字，禁止账号信息或控制字符")
    elif source:
        raise ToolError("--source 仅用于 --kind lore 考据笔记")
    topics = getattr(args, "topics", "") or ""
    related = getattr(args, "related_memory_ids", "") or ""
    user_id = getattr(args, "user_id", "") or ""
    if kind != "person":
        user_id = ""
    proposal = {"kind": kind, "note": note, "source": source, "key": getattr(args, "key", "") or "",
                "evidence": getattr(args, "evidence", "") or "", "topics": topics,
                "related_memory_ids": related, "user_id": user_id}
    if not valid_memory(proposal):
        if kind == "person" and not user_id:
            raise ToolError("person 笔记须给出本轮可见成员的官方 --user-id")
        if kind == "person":
            raise ToolError("人物笔记参数无效；user_id须为本轮可见成员，key最多64字")
        raise ToolError("笔记参数无效；检查 key、evidence、topics、related_memory_ids 的格式与长度")
    from hakimi.core.context_window import select_context
    payload = TurnCoordinator(BASE_DIR).snapshot().get("payload", {})
    origin = select_context(payload)[1].get("message_id", "") if payload else ""
    # A stable turn token is the fallback origin when no single message id exists;
    # retries of the same tool turn then resolve to the same request id.
    origin = str(origin or getattr(args, "turn", "") or "")
    result = remember_memory(BASE_DIR, args.session, proposal, context.get("visible_users", {}),
                             provider=context.get("provider","gemini"), channel=context.get("provider","gemini")+"_tool",
                             origin_message_id=origin)
    if not result.get("saved"):
        error = result.get("error")
        if error == "person_not_visible":
            raise ToolError("人物笔记须对应本轮可见成员；不能凭昵称或自由姓名合并身份")
        if error == "related_memory_unreadable":
            raise ToolError("related_memory_ids 含当前不可读或不存在的M编号；未保存")
        raise ToolError("记忆未保存：参数无效")
    # This receipt is the only evidence that the tool actually wrote the note.
    print(json.dumps(result, ensure_ascii=False))


def cmd_call(args):
    from hakimi.tools.math_render import log_tool_call
    from hakimi.core.runtime_io import read_json_cached
    provider=read_json_cached(active_context_path(BASE_DIR),{}).get('provider','gemini')
    started=time.monotonic()
    from hakimi.memory.memory_usage import record as memory_receipt
    # The payload is diagnostic input only; tool authority is checked separately.
    try:
        payload=TurnCoordinator(BASE_DIR).snapshot().get("payload",{}) if args.call_name.startswith("memory.") else {}
    except Exception:
        payload={}
    tool_coordinator=TurnCoordinator(BASE_DIR)
    tool_token=getattr(args,'turn',None)
    tool_active=provider=='gemini' and tool_coordinator.tool_activity(tool_token,args.call_name)
    # A caller that logs the call itself (the Vertex tool loop) keeps it to one line.
    logged_by_caller=os.environ.get('HAKIMI_TOOL_CALL_LOGGED')=='1'
    try:
        result=_cmd_call(args)
    except Exception as exc:
        memory_receipt(BASE_DIR,args.call_name,payload,error=exc,provider=provider)
        if not logged_by_caller:
            log_tool_call(BASE_DIR,args.call_name,'error',provider=provider,error_type=type(exc).__name__)
        raise
    finally:
        if tool_active:tool_coordinator.tool_activity(tool_token)
    memory_receipt(BASE_DIR,args.call_name,payload,output=result,provider=provider)
    if not logged_by_caller:
        log_tool_call(BASE_DIR,args.call_name,'ok',provider=provider,elapsed_ms=round((time.monotonic()-started)*1000))
    return result


def _cmd_call(args):
    """Thin aliases over existing implementations; no new execution authority."""
    return dispatch_call(args, globals())


def cmd_request_approval(args):
    """当 QQ 用户请求写程序、跑命令或读写非白名单文档时，写入待审核队列"""
    record = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "status": "PENDING_REVIEW",
        "session_key": args.session,
        "user_id": args.user,
        "nickname": args.nick,
        "request_summary": args.summary,
    }
    STATE_DIR.mkdir(exist_ok=True)
    with open(APPROVAL_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    print(f"【安全审核拦截】已将请求登记至待审核队列 state/approval_requests.jsonl: {record}")


def cmd_stickers(_args):
    print("=== 当前可用表情（不代表本轮需要贴图） ===")
    for name in available_stickers(BASE_DIR):
        print("  - " + Path(name).name)


def cmd_sim(args):
    event = {
        "post_type": "message",
        "message_type": "group" if args.group else "private",
        "self_id": bot_identity.SELF_QQ,
        "user_id": int(args.user),
        "group_id": int(args.group) if args.group else None,
        "raw_message": args.text,
        "sender": {"user_id": int(args.user), "nickname": args.nick},
    }
    STATE_DIR.mkdir(exist_ok=True)
    with open(SIM_INPUT_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")
    print(f"已注入模拟 QQ 消息 -> [{args.nick}({args.user})]: {args.text}")


def cmd_cleanup(args):
    from hakimi.bridge.bridge_daemon import perform_periodic_cleanup
    res = perform_periodic_cleanup(
        img_max_age_sec=args.img_age,
        ntqq_pic_max_age_sec=args.ntqq_age,
        max_history_lines=args.keep_history,
        max_outbox_lines=args.keep_outbox,
    )
    print(f"手动清理完成: {json.dumps(res, ensure_ascii=False)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    from hakimi.prompt.tool_catalog import register_cli
    register_cli(sub, cmd_call)

    sub.add_parser("groups")
    sub.add_parser("stickers")

    p_clean = sub.add_parser("cleanup")
    p_clean.add_argument("--img_age", type=int, default=1800, help="state/img_cache 图片保留秒数 (默认1800秒=30分钟)")
    p_clean.add_argument("--ntqq_age", type=int, default=2700, help="NTQQ 底层图片缓存保留秒数 (默认2700秒=45分钟)")
    p_clean.add_argument("--keep_history", type=int, default=150, help="chat_history.jsonl 保留条数")
    p_clean.add_argument("--keep_outbox", type=int, default=50, help="outbox.jsonl 保留条数")

    p_hist = sub.add_parser("history")
    p_hist.add_argument("--group", default="")
    p_hist.add_argument("--session", default="")
    p_hist.add_argument("--turn", default="")
    p_hist.add_argument("--count", type=int, default=25)

    p_tool = sub.add_parser("tool", help="当前会话内的只读受限工具")
    p_tool.add_argument("--session", required=True)
    p_tool.add_argument("--turn", default="")
    p_tool.add_argument("--name", choices=("calculator", "context", "status", "time", "bilibili_video", "qq_miniapp_video"), required=True)
    p_tool.add_argument("--input", default="{}", help="严格 JSON 对象，不接受路径/URL/命令")
    p_tool.add_argument("--url", help="B站视频链接或BV号，免去JSON转义")

    p_reply = sub.add_parser("reply")
    p_reply.add_argument("--session", required=True)
    p_reply.add_argument("--turn", required=True)
    p_reply.add_argument("--text", default="", help="用 | 或换行按语义分条；长文弹性拆分")
    p_reply.add_argument("--reply_to", default="", help="可选：引用回复某条消息的 message_id")
    p_reply.add_argument("--sticker", default="", help="可选：现有表情，独立一条；本地策略可省略")

    p_save = sub.add_parser("save_sticker")
    p_save.add_argument("--session", required=True)
    p_save.add_argument("--turn", default="")
    p_save.add_argument("--url", required=True, help="仅本地 state/img_cache 图片路径，禁止 URL")
    p_save.add_argument("--name", required=True)

    p_mem = sub.add_parser("mem_append")
    p_mem.add_argument("--session", required=True)
    p_mem.add_argument("--turn", default="")
    p_mem.add_argument("--kind", choices=("person", "preference", "lore", "episode", "reflection", "commitment"), default="preference", help="person跨群人物；lore带出处；episode经历；reflection主观反思；commitment约定")
    p_mem.add_argument("--user-id", default="", help="person：本轮可见成员官方ID")
    p_mem.add_argument("--key", default="", help="稳定事项名；同一事项以新记录为准")
    p_mem.add_argument("--source", default="", help="lore 必填：完整 HTTPS 出处，最多400字")
    p_mem.add_argument("--evidence", default="", help="支持笔记的短原文，最多240字")
    p_mem.add_argument("--topics", default="", help="可选：逗号分隔话题标签，最多8个")
    p_mem.add_argument("--related-memory-ids", dest="related_memory_ids", default="", help="可选：逗号分隔的M编号")
    p_mem.add_argument("--note", required=True, help="原话笔记；逐字符保存，不改写")

    p_app = sub.add_parser("request_approval")
    p_app.add_argument("--session", required=True)
    p_app.add_argument("--user", required=True)
    p_app.add_argument("--nick", default="")
    p_app.add_argument("--summary", required=True, help="请求写代码/改文档的具体内容摘要")

    for name in ("skip", "report_failure", "progress"):
        command = sub.add_parser(name)
        command.add_argument("--session", required=True)
        command.add_argument("--turn", required=True)
        if name == "report_failure":
            command.add_argument("--reason", required=True, choices=("quota", "auth", "model_error", "unavailable"))

    p_sim = sub.add_parser("sim")
    p_sim.add_argument("--user", default="10001")
    p_sim.add_argument("--nick", default="测试好友A")
    p_sim.add_argument("--group", default="88888")
    p_sim.add_argument("--text", required=True)

    parsed = parser.parse_args()
    handlers = {"groups": cmd_groups, "stickers": cmd_stickers, "history": cmd_history,
                "reply": cmd_reply, "save_sticker": cmd_save_sticker, "mem_append": cmd_mem_append,
                "request_approval": cmd_request_approval, "sim": cmd_sim, "cleanup": cmd_cleanup,
                "tool": cmd_tool}
    handlers.update(skip=cmd_skip, report_failure=cmd_report_failure, progress=cmd_progress)
    handlers["call"] = cmd_call
    try:
        if _active_internal_review() and parsed.cmd not in {"call", "skip", "progress", "report_failure"}:
            raise ToolError("内部记忆反思只允许memory.read/search/graph/social与reply.skip；其他命令均被硬拦截")
        handlers[parsed.cmd](parsed)
    except (ToolError, OSError, CoordinatorError, StickerPolicyError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        raise SystemExit(2)
