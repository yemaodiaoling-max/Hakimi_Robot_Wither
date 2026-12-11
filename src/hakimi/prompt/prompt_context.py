"""Turn prompt assembly: renders the CLI and native (Vertex) prompts of one turn.

Bounded, session-scoped runtime examples. This does not train model weights.

The sections live in sibling modules and are re-exported here, so existing imports
and patches on ``prompt_context`` keep working:

* ``turn_context``   - ``build_context``, the per-turn context dict
* ``context_memory`` - recalled memory notes, memory opportunity, real-dialogue examples
* ``speaker_voice``  - owner turns and guidance, voice continuity
* ``turn_guidance``  - guidance text (style feedback, cold topic, listening, lore, lite recap)
* ``turn_lease``     - ``activate_context``, the active tool lease
"""
from hakimi import persona
from hakimi import paths
from hakimi.chat.turn_lanes import active_context_path
import hashlib
from datetime import datetime
import json
import re
import sqlite3
import time
import uuid
from pathlib import Path
from hakimi.chat.image_permissions import allowed_images_for_session
from hakimi.tools.sticker_policy import evaluate_sticker
from hakimi.tools.sticker_catalog import available_stickers
from hakimi.chat.quote_policy import quote_candidates
from hakimi.core.time_tool import wake_time
from hakimi.prompt.prompt_compaction import clean_text, lossless_context, reference_timeline_excerpts
from hakimi.core.context_window import CHAT_ZONE, select_context
from hakimi.tools.feeding import context_for as feeding_context
from hakimi.core.jsonio import read_json, tail_jsonl  # noqa: F401 (re-export)
from hakimi.prompt.group_profiles import SESSION_RE, resolve_profile  # noqa: F401 (re-export)

BASE_DIR = paths.base()


from hakimi.core.owner import ADMIN_IDS, ADMIN_NAMES, OWNER_NAME, OWNER_SHORT, owner_session

# Re-exported sections (see the module docstring).
from hakimi.prompt.speaker_voice import (  # noqa: F401
    _DESKTOP_PET_OWNER_EXAMPLES, _OWNER_TECH_TURN_RE, _VOICE_BY_BAND, _owner_nearby,
    admin_interaction_guidance, is_admin_turn, voice_continuity,
)
from hakimi.prompt.context_memory import legacy_memory, memory_opportunity, select_examples  # noqa: F401
from hakimi.prompt.turn_guidance import (  # noqa: F401
    _lite_speaker_recap, cold_topic_guidance, conversation_guidance, gemini_style_feedback,
    listening_guidance, lore_guidance,
)
from hakimi.prompt.turn_lease import activate_context  # noqa: F401
from hakimi.prompt.turn_context import build_context  # noqa: F401


def _desktop_record_time(at, now):
    stamp = datetime.fromtimestamp(at, CHAT_ZONE)
    days = (datetime.fromtimestamp(now, CHAT_ZONE).date() - stamp.date()).days
    day = {0: "今天", 1: "昨天"}.get(days, stamp.strftime("%m月%d日"))
    return f"{day} {stamp:%Y-%m-%d %H:%M %Z}"


def _desktop_pet_continuity(base: Path, session: str, now: float) -> dict | None:
    db_path = Path(base) / "state/memory.sqlite3"
    if not db_path.exists():
        return None
    db = None
    try:
        from hakimi.memory.store_retrieval import _DESKTOP_PRIVATE_LEAK_RE
        db = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)
        rows = db.execute(
            "SELECT key, text, at FROM records "
            "WHERE channel='desktop_pet' AND session='" + owner_session().replace("'", "") + "' "
            "AND kind='episode' AND state='active' AND at BETWEEN ? AND ? "
            "ORDER BY at DESC, id DESC LIMIT 6",
            (float(now) - 86400, now),
        ).fetchall()
        is_group = str(session or "").startswith("group:")
        latest_realtime = None
        latest_arc = None
        for k, raw, row_at in rows:
            text = str(raw or "").strip()
            if not text:
                continue
            if is_group and (_DESKTOP_PRIVATE_LEAK_RE.search(text) or re.search(r"私聊|单聊|微信", text)):
                continue
            age_sec = max(0.0, float(now) - float(row_at or now))
            if k == "桌宠实时想法" and latest_realtime is None and age_sec <= 10800:
                latest_realtime = (text, row_at)
            elif k == "桌宠阶段脉络" and latest_arc is None:
                latest_arc = (text, row_at)
        if not latest_realtime and not latest_arc:
            return None
        out = {}
        if latest_realtime:
            rt_text, at = latest_realtime
            out["fresh_desktop_moment"] = f"记录于{_desktop_record_time(at, now)}：{rt_text[:170]}"
        cap = 160 if is_group else 180
        text, at = latest_arc or latest_realtime
        label = "摘要整理于" if latest_arc else "记录于"
        out["recent_desktop_context"] = f"{label}{_desktop_record_time(at, now)}：{text[:cap]}"
        out["guidance"] = (
            "这是过去的桌宠记录。按各条互动时间回忆；原话里的‘刚刚’和‘正在’以当时为准。"
            "整理和同步时间只说明何时记下，各项活动的发生时间以原记录为准；时间不明时说以前见过。"
        )
        if is_group:
            out["guidance"] += "群聊中略过私密窗口与他人私聊。"
        return out
    except (OSError, sqlite3.Error, ValueError):
        return None
    finally:
        if db is not None:
            db.close()


# Others only hear which kinds of things happened on the owner's desktop: a fixed
# set of activity words, never the observation text itself (titles, files, people,
# chats and research details stay on the desktop).
_PUBLIC_DESKTOP_ACTIVITIES = (
    (re.compile(r"游玩|打游戏|玩游戏|抽卡|抽到|主线|副本|对决"), "打游戏"),
    (re.compile(r"B站|视频|新番|追番|番剧|直播"), "刷B站视频"),
    (re.compile(r"科研|学习|文献|论文|推演|推导|作业|复习|公式|看书|读书"), "忙学习上的正事"),
    (re.compile(r"部署|代码|调试|bug|GitHub|编程|写程序|开源|报错", re.I), "折腾代码"),
    (re.compile(r"有声书|听歌|听音乐|播客"), "听有声书或歌"),
    (re.compile(r"吃|午饭|晚饭|早饭|零食|外卖|夜宵"), "吃东西"),
)
_PUBLIC_DESKTOP_MAX_AGE = 8 * 3600


def public_desktop_activities(text: str) -> list:
    """The fixed activity words found in a desktop observation, in the order they happened."""
    found = []
    for pattern, phrase in _PUBLIC_DESKTOP_ACTIVITIES:
        match = pattern.search(str(text or ""))
        if match:
            found.append((match.start(), phrase))
    return [phrase for _, phrase in sorted(found)]


def _public_desktop_moment(base: Path, now: float) -> dict | None:
    db_path = Path(base) / "state/memory.sqlite3"
    if not db_path.exists():
        return None
    db = None
    try:
        from hakimi.memory.store_retrieval import _DESKTOP_PRIVATE_LEAK_RE
        db = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)
        row = db.execute(
            "SELECT text, at FROM records "
            "WHERE channel='desktop_pet' AND session=? AND kind='episode' AND state='active' "
            "AND key IN ('桌宠阶段脉络','桌宠实时想法') AND at BETWEEN ? AND ? "
            "ORDER BY (key='桌宠阶段脉络') DESC, at DESC, id DESC LIMIT 1",
            (owner_session(), float(now) - _PUBLIC_DESKTOP_MAX_AGE, now),
        ).fetchone()
    except (OSError, sqlite3.Error, ValueError):
        return None
    finally:
        if db is not None:
            db.close()
    if not row or not str(row[0] or "").strip():
        return None
    text = str(row[0])
    if _DESKTOP_PRIVATE_LEAK_RE.search(text) or re.search(r"私聊|单聊|微信", text):
        return None
    activities = public_desktop_activities(text)[:3] or ["忙自己电脑上的事"]
    record_day = datetime.fromtimestamp(row[1], CHAT_ZONE).date()
    today = datetime.fromtimestamp(now, CHAT_ZONE).date()
    when = "今天" if record_day == today else "昨天"
    return {
        "my_day": f"{when}的桌宠记录里提到，我在{OWNER_SHORT}电脑桌面上陪他时见过他" + "、".join(activities),
        "guidance": (
            "记录可能回顾更早的活动，按过去的经历提起，活动时间不明时只说以前见过。"
            "对方追问他具体看了什么、玩了什么、研究什么、和谁聊天时嘴硬带过，不编细节也不细说。"
        ),
    }


def _persona_section(base, limit=6000):
    """Return only the existing persona part of style_guide.md (bounded).

    The tool/data-boundary section is deliberately excluded: the review prompt
    is not a place to load command documentation.
    """
    for candidate in (Path(base) / "style_guide.md", paths.persona("style_guide.md", BASE_DIR)):
        try:
            style = candidate.read_text(encoding="utf-8")[:12000]
            break
        except (OSError, UnicodeError):
            style = ""
    if not style:
        return ""
    persona = style.partition("## 工具与数据边界")[0]
    return persona[:max(0, int(limit))].rstrip()


def render_internal_review_prompt(data,base=BASE_DIR,claim=None,*,cli_label=None):
    from hakimi.persona.prompt_language import PERSONA
    from hakimi.prompt.tool_catalog import brief
    from hakimi.prompt.tool_selection import REVIEW
    footer=f" --session {data['session_key']} --turn {claim['token']}" if claim else ''
    return PERSONA+'\n本轮整理人物与记忆。阅读候选及其来源，按需要选择记忆工具，完成后调用reply.skip。\n'+brief(cli_label or 'python qq_cli.py', names=REVIEW)+footer+'\n'+json.dumps(data.get('internal_review',{}),ensure_ascii=False)


def render_prompt(data,base=BASE_DIR,claim=None,*,cli_label=None,wait_after_turn=True,native=False,selected_model=None,decide=None):
    if native:return render_vertex_prompt(data,base,claim,selected_model=selected_model,decide=decide)
    if isinstance(data.get('internal_review'),dict):return render_internal_review_prompt(data,base,claim,cli_label=cli_label)
    from hakimi.prompt.tool_catalog import brief
    from hakimi.persona.prompt_language import instructions,context as positive_context
    from hakimi.tools.drawing_intent import offered as offer_drawing
    context=positive_context(build_context(data,base));style=instructions(paths.persona('style_guide.md',base).read_text(encoding='utf-8'))
    if cli_label:style=style.replace('python qq_cli.py',cli_label)
    footer=f'\n本轮参数：--session "{data["session_key"]}" --turn "{claim["token"]}"' if claim else ''
    context = dict(context)
    admin_note = context.pop('admin_guidance_text', '') or ''  # sent once, as raw text below
    context.pop('_stable_group_style', None)
    context.pop('_owner_style_override', None)
    names = None
    from hakimi.tools.daily_report_intent import MARKER as DR_MARKER, evaluate_injection
    dr_decision = evaluate_injection(data, base, claim=claim)
    try:
        from hakimi.prompt.tool_catalog import BY_NAME
        from hakimi.prompt.tool_selection import DAILY_REPORT, context_tool_hints, select_names
        hints = set(context_tool_hints(context))
        if dr_decision.get('inject'):
            hints.update(DAILY_REPORT)
        names = select_names(data, set(BY_NAME), base, hints=hints)
        names.add('tools.list')
    except Exception:
        names = None  # fall back to the full catalog rather than hide tools
    tools = brief(cli_label or 'python qq_cli.py', include_drawing=bool(claim and offer_drawing(data, base)), names=names)
    rendered = style+'\n按任务选用函数对应的call工具，reply.send发送回复，reply.skip结束静默轮次。\n'+tools+footer+instructions(lore_guidance(context))+instructions(admin_note)+_sticker_section(context,base)+'\n本轮聊天与记忆资料：\n'+json.dumps(lossless_context(context),ensure_ascii=False,separators=(',',':'))
    if dr_decision.get('inject') and dr_decision.get('note') and DR_MARKER not in rendered:
        rendered += '\n' + dr_decision['note']
    return rendered


def render_vertex_prompt(data, base=BASE_DIR, claim=None, *, selected_model=None, decide=None):
    from hakimi.persona.prompt_language import PERSONA,context as positive_context,instructions
    if isinstance(data.get('internal_review'),dict):
        if claim:
            try:
                from hakimi.curation.personal_review import mark_claimed
                mark_claimed(base,data['internal_review'].get('review_id',''),claim.get('trigger_id',''))
            except (OSError,ValueError,ImportError):pass
        return PERSONA+'\n本轮是人物与记忆回看。阅读候选资料，按自己的感受选择记忆或人物小本子工具，按字段保留原文与来源。整理完成调用reply.skip。\n'+json.dumps(data['internal_review'],ensure_ascii=False)
    context=positive_context(build_context(data,base))
    from hakimi.tools.daily_report_intent import append_tail_note_once, evaluate_injection
    dr_decision = evaluate_injection(data, base, claim=claim)
    if claim is not None:
        from hakimi.prompt.tool_selection import DAILY_REPORT, context_tool_hints
        hints = set(context_tool_hints(context))
        if dr_decision.get('inject'):
            hints.update(DAILY_REPORT)
        claim['_prompt_tool_hints'] = sorted(hints)
        # Cheap decision model (proactive gate, optional-tool routing, memory filter); the
        # caller passes hakimi.models.turn_decision.apply, the prompt layer only calls it.
        try:
            decided = decide(data, base, context, claim) if decide else None
        except Exception as exc:  # The decision model must never block a turn.
            decided = None
            claim['_decision'] = {'error': type(exc).__name__}
        if decided and decided.get('tools'):
            claim['_routed_tools'] = decided['tools']
        if decided and decided.get('route') and isinstance(claim.get('task_model_routing'), dict):
            # The decision model moved the reply lane; per-model notes follow the new route.
            selected_model = claim['task_model_routing'].get('model')
    style=instructions(paths.persona('style_guide.md',base).read_text(encoding='utf-8'))
    if selected_model is None and claim and isinstance(claim.get('task_model_routing'), dict):
        selected_model = claim['task_model_routing'].get('model')
    fixed = (style + '\n原生函数工具：reply.send用直接对群友说的纯口语，少逗号，半句到位就发1泡；停顿或补刀用|拆2–3泡，'
             '首泡2–4字破冰，后接短句。省略Markdown及裸LaTeX。长推导、复杂排版或深度演算用math.send出图，'
             'before/after写图外极短口语。静默用reply.skip。回复与记笔记可并行，有值得留的细节用memory.remember或memory.social_append。\n'
             'listening_window是被@后的收集轮次，接话随轮次渐短。冷群结合群名、历史和近期尝试起话题，互动成功可记入群记忆。\n')
    # Cacheable head notes: only global/daily-stable items belong in turn_notes;
    # per-turn, per-speaker (owner), and per-model notes go to late_turn_notes.
    notes = [instructions(gemini_style_feedback(base))]
    context = dict(context)
    stable_group_style = context.pop('_stable_group_style', None)
    owner_style_override = context.pop('_owner_style_override', None)
    filtered_admin_note = instructions(context.pop('admin_guidance_text', '') or '')
    notes.append(_sticker_menu(context, base))
    late_notes = [_sticker_status(context, base)]
    if filtered_admin_note.strip():
        late_notes.append(filtered_admin_note)
    if selected_model == 'gemini-4-carbon':
        carbon_note = (
            '\n【Carbon深度推理就绪】直接以哈基米身份给出精炼透彻的分析，省略关于模型调用或切换背景的说明。'
            'reply.send用|拆2–4个纯口语短泡；长文、Markdown及LaTeX仅放进math.send。\n'
        )
        late_notes.append(carbon_note)
    is_lite_turn = (
        (isinstance((claim or {}).get('task_model_routing'), dict)
         and claim['task_model_routing'].get('lane') == 'lite')
        or ('flash-lite' in str(selected_model or ''))
    )
    if is_lite_turn:
        recap = _lite_speaker_recap(context)
        if recap:
            late_notes.append(recap)
    if context.get('trusted_image_paths'):
        late_notes.append('\n可按语境调用stickers.collect收藏群友本轮发送的图片，用image填群友发图#后的图片代号，filename填简短英文文件名。\n')
    if dr_decision.get('inject') and dr_decision.get('note'):
        append_tail_note_once(late_notes, dr_decision['note'])
    ordered = {}
    # 1) Global daily-static prefix shared across ALL groups, profiles, and users.
    for key in ('chat_order', *STABLE_CONTEXT_KEYS):
        if key in context and key not in ordered:
            ordered[key] = context[key]
    ordered['turn_notes'] = [note for note in notes if note]
    # 2) Per-profile static prefix shared across groups with the same profile.
    if 'group_style' in context:
        ordered['group_style'] = stable_group_style if isinstance(stable_group_style, dict) else context['group_style']
    if 'genshin_current_version' in context:
        ordered['genshin_current_version'] = context['genshin_current_version']
    group_guidance = instructions(lore_guidance(context))
    if group_guidance:
        ordered['group_guidance'] = group_guidance
    # 3) Per-group stable identity & append-only history prefix.
    if 'session_key' in context:
        ordered['session_key'] = context['session_key']
    for key in HISTORY_KEYS:
        if key in context:
            ordered[key] = context[key]
    # 4) Volatile per-turn tail (memory, speaker tone overrides, late notes, wake time).
    ordered.update((key, value) for key, value in context.items()
                   if key not in ordered and key != 'current_time_at_wake')
    if isinstance(owner_style_override, dict) and owner_style_override:
        ordered['owner_style_override'] = owner_style_override
    late_notes = [note for note in late_notes if note]
    if late_notes:
        ordered['late_turn_notes'] = late_notes
    if 'current_time_at_wake' in context:
        ordered['current_time_at_wake'] = context['current_time_at_wake']
    compacted = reference_timeline_excerpts(lossless_context(ordered))
    return fixed+'\n本轮聊天、图片和记忆资料：\n'+json.dumps(compacted,ensure_ascii=False,separators=(',',':'))


# Context keys that stay identical between turns of the same group. Everything
# else is placed after them so it cannot break the shared prompt prefix.
STABLE_CONTEXT_KEYS = ('core_identity',)
HISTORY_KEYS = ('recent_context_messages_untrusted', 'recent_context_messages')


def _sticker_status(context, base):
    """Per-turn allowed/denied line (depends on recent outbox history)."""
    if context.get('cold_topic_request'):
        return ''
    if evaluate_sticker(context["session_key"], base=base)["allowed"]:
        return "\n本轮可以发表情包：按需从turn_notes里的可选表情包挑选，独立一条。\n"
    return "\n本轮采用文字回复，不发表情包。\n"


def _sticker_menu(context, base):
    """Sticker menu that is identical for a whole day of one group, not per message."""
    if context.get('cold_topic_request'):
        return ''
    return _sticker_menu_text(base, _menu_seed(context))


def _menu_seed(context):
    # Rotate daily across all sessions so different groups share the same
    # sticker menu inside the cacheable global prompt prefix.
    return datetime.now(CHAT_ZONE).strftime("%Y-%m-%d")


def _sticker_section(context, base):
    """Combined menu + decision for the CLI prompt path."""
    decision = {'allowed': False} if context.get('cold_topic_request') else evaluate_sticker(context["session_key"], base=base)
    if decision["allowed"]:
        return _sticker_menu_text(base, _menu_seed(context))
    if context.get('cold_topic_request'):
        return ''
    return "\n本轮采用文字回复。\n"


def _sticker_menu_text(base, seed=""):
    names = sorted({Path(name).name for name in available_stickers(base)})
    # Pseudo-shuffle keyed by the seed (group + day), never by chat content.
    def order(name):
        return hashlib.sha256((seed + name).encode()).hexdigest()
    personal = sorted((name for name in names if name.startswith("hakimi_") and name.endswith("_v2.png")),
                      key=order)
    others = sorted((name for name in names if name not in personal), key=order)
    featured_names = ('hakimi_agree_20261029.png', 'hakimi_popcorn_20261029.png',
                      'hakimi_confused_20261029.png', 'hakimi_goodnight_20261029.png')
    featured = [name for name in featured_names if name in names]
    collected_pick = featured + [name for name in others if name not in featured][:18-len(featured)]
    personal_pick = personal[:6]
    lines = ["\n=== 可选表情包：按语境挑选，独立一条；reply.send的sticker填完整文件名，优先选择应景的已收集表情包 ==="]
    if collected_pick:
        lines.append("已收集表情包: " + ", ".join(collected_pick))
    if personal_pick:
        lines.append("自带表情: " + ", ".join(personal_pick))
    if not collected_pick and not personal_pick:
        lines.append(", ".join((others + personal)[:24]))
    return "\n".join(lines)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Preview a prompt without sending or consuming any event")
    parser.add_argument("--session", required=True)
    parser.add_argument("--text", default="请总结一下")
    args = parser.parse_args()
    print(render_prompt({"session_key": args.session, "wake_mode": "离线预览",
                         "recent_context_messages": [{"session_key": args.session, "text": args.text}]}))
