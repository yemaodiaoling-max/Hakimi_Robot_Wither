"""Select direct-session tools from the current event and its context."""
import re
from hakimi.tools.drawing_intent import TOOL as DRAW_TOOL, offered as offer_drawing

IMAGE = {'images.list', 'image.read', 'stickers.collect'}
VIDEO = {'video.watch', 'video.watch_miniapp'}
FILES = {'files.list', 'files.send', 'chat.export', 'diary.export'}
DAILY_REPORT = {'daily_report.read', 'daily_report.send'}
OPTIONAL = IMAGE | VIDEO | FILES | DAILY_REPORT | {'voice.speak', 'voice.read', 'voice.hum', 'video.watch_attachment', DRAW_TOOL}
ON_DEMAND = {'diary.read', 'memory.graph', 'memory.social', 'runtime.status'}
REVIEW = {'memory.read', 'memory.search', 'memory.graph', 'memory.social',
          'memory.social_append', 'reply.skip', 'turn.failure', 'tools.list'}
INTENT_ONLY = {DRAW_TOOL, 'voice.speak', 'voice.hum'}
DIARY = re.compile(r'日记|\b(?:diary|diaries)\b', re.I)
DIARY_EXPORT = re.compile(
    r'(?:想看|看看|看下|看一[下眼]|查看|发给我|给我发|发我|发下|发来|导出|下载).{0,16}日记'
    r'|日记.{0,12}(?:发.{0,2}我|发来|发一下|导出|下载|PDF|给我看看)'
    r'|\bdiary\.export\b|\b(?:show|send|export|download).{0,24}(?:diary|diaries)\b', re.I)
NO_DIARY_EXPORT = re.compile(r'(?:不要|不用|不想|别).{0,6}(?:看|发|传|导出).{0,8}日记')
GRAPH = re.compile(r'(?:记忆|关系|人物)图谱|人物关系|\bmemory\.graph\b', re.I)
SOCIAL = re.compile(r'人物小本子|人物画像|建档|重新.{0,8}(?:印象|画像)|\bmemory\.social\b', re.I)
RUNTIME = re.compile(
    r'\bruntime\.status\b|(?:工具|本轮|机器人|哈基米|发送|回复).{0,8}(?:异常|失败|报错|故障|状态)'
    r'|(?:排查|检查|诊断).{0,8}(?:工具|本轮|机器人|发送|回复|运行状态)', re.I)
FILE_REQUEST = re.compile(
    r'(?:生成|整理成|保存成|写成|导出|发给我|发我|发一下|发个|发送|下载).{0,14}'
    r'(?:文件|附件|文档|聊天记录|群聊记录|\b(?:txt|md|csv|markdown|pdf)\b)'
    r'|(?:文件|附件|文档|聊天记录|群聊记录).{0,8}(?:导出|发来|发给我|发我|下载)'
    r'|\b(?:files\.(?:list|send)|chat\.export)\b', re.I)


def context_tool_hints(context):
    """Use opportunities already identified during prompt assembly."""
    names = set()
    if context.get('own_diary_memory'):
        names.add('diary.read')
    recall = context.get('memory_recall_opportunity')
    if isinstance(recall, dict) and recall.get('tool') == 'memory.graph':
        names.add('memory.graph')
    if context.get('social_memory_opportunity'):
        names.add('memory.social')
    return names


def discoverable_names(payload, names, selected):
    if isinstance(payload.get('internal_review'), dict):
        return names & REVIEW
    return names - (INTENT_ONLY - selected)


# Tools whose selection is only a relevance hint; tools.list can load them on
# any non-review turn. Drawing and voice are offered per turn, so never sticky.
STICKY = (OPTIONAL | ON_DEMAND) - INTENT_ONLY


def sticky_names(payload, names, selected, base=None, *, research=False, now=None):
    """Keep tools this session needed recently, so declarations stay stable.

    Review turns are unchanged, and remembered tools are intersected with what
    this turn could discover, so stickiness never offers a gated tool.
    """
    selected = set(selected)
    if isinstance(payload.get('internal_review'), dict):
        return selected
    from hakimi import paths
    from hakimi.prompt import tool_sticky
    base = paths.base() if base is None else base
    # Research turns declare ON_DEMAND by default; that is not a recent need.
    fresh = selected & (STICKY - ON_DEMAND if research else STICKY)
    recent = tool_sticky.touch(base, payload.get('session_key'), fresh, now=now)
    return selected | (recent & STICKY & discoverable_names(payload, set(names), selected))


def remember_tools(payload, added, base=None, *, now=None):
    """Keep tools loaded during a turn declared for the session's next turns."""
    if isinstance(payload.get('internal_review'), dict):
        return
    from hakimi import paths
    from hakimi.prompt import tool_sticky
    base = paths.base() if base is None else base
    tool_sticky.touch(base, payload.get('session_key'), set(added) & STICKY, now=now)


# Slim layout (aux_config tool_layout.mode == "slim"): these are the only declared
# tools on ordinary turns, in a fixed order, so the declarations prefix is the same
# for every turn and every request of a turn.  Everything else is offered after
# the context (tail note) and called through tools.call.
CORE = ('reply.send', 'reply.skip', 'memory.read', 'memory.search', 'memory.social_append',
        'memory.remember', 'web.search', 'web.read', 'tools.list', 'tools.call')
# Lite turns declare members.mention directly so weak models never need nested tools.call
# for @mentions, while Hydrogen keeps the lean 10-tool CORE prefix.
LITE_CORE = ('reply.send', 'reply.skip', 'members.mention', 'memory.read', 'memory.search',
             'memory.social_append', 'memory.remember', 'web.search', 'web.read', 'tools.list', 'tools.call')
DISPATCH = 'tools.call'
# Tools that keep a turn on Hydrogen instead of downgrading to lite when picked.
LITE_PASSIVE_TOOLS = frozenset({'stickers.list', 'stickers.collect', 'images.list', 'image.read'})
MENTION_REQUEST = re.compile(
    r'(?:去|来|帮我|帮忙|快|再|顺便)?(?:@|at|艾特)\s*(?:一下|下)'
    r'|(?:去|帮我|帮忙|替我)(?:@|at|艾特)\s*[^\s，。！？,!?]{1,12}'
    r'|(?:叫|喊|艾特|at)一下[^\s，。！？,!?]{1,12}'
    r'|\bmembers\.mention\b', re.I
)
# Tools the decision model may offer for a turn.  Drawing and voice stay intent-only.
ROUTE_HINTS = {
    'members.mention': '在回复里@某位群友',
    'math.send': '长推导/公式排版成图发送',
    'calculator.evaluate': '精确计算',
    'context.read': '翻更早的聊天记录',
    'web.sources': '群友追问之前回复的来源',
    'stickers.list': '挑表情包发送',
    'stickers.collect': '收藏群友发的图当表情',
    'images.list': '查看本轮可读的图片',
    'image.read': '读取一张图片内容',
    'video.watch': '看B站视频链接',
    'video.watch_miniapp': '看B站小程序卡片视频',
    'diary.read': '翻自己的日记',
    'diary.export': '把日记导出发给群友',
    'memory.graph': '人物关系/记忆图谱',
    'memory.social': '查看或重写人物画像',
    'daily_report.read': '读群日报',
    'daily_report.send': '发群日报',
    'files.list': '列出可发送的文件',
    'files.send': '发送文件',
    'chat.export': '导出聊天记录文件',
    'runtime.status': '排查机器人/工具故障',
    'turn.progress': '长任务先告诉群友进度',
    'turn.failure': '任务做不了时说明原因',
}


def slim_layout(payload, names, selected, *, routed=(), lite=False):
    """(declared, offered) for the slim layout.

    declared is CORE on Hydrogen (10 fixed tools) or LITE_CORE on lite turns
    (adds members.mention natively without inflating Hydrogen declarations).
    offered is what this turn shows in the tail note.
    """
    names = set(names) | {DISPATCH}
    base_core = LITE_CORE if lite else CORE
    declared = [name for name in base_core if name in names]
    allowed = discoverable_names(payload, set(names), set(selected))
    wanted = (set(selected) & (OPTIONAL | ON_DEMAND)) | (set(routed) & set(ROUTE_HINTS))
    offered = sorted((wanted & allowed) - set(declared))
    return declared, offered


def tail_note(rows):
    """Tool sheet placed after the context, for tools.call.

    Plain text here is billed far below the same words inside function
    declarations, so names and per-turn parameters live here, not in the prefix.
    """
    shown = {row['name'] for row in rows}
    others = [name for name in sorted(ROUTE_HINTS) if name not in shown]
    lines = ['其他工具（用tools.call调用：name填工具名，args填参数对象）。']
    if others:
        lines.append('需要时先用tools.list(tool_name)查参数：' + '、'.join(others))
    if rows:
        lines.append('本轮可能用到（*为必填）：')
    for row in rows:
        schema = row.get('parametersJsonSchema') or {}
        required = set(schema.get('required') or ())
        params = []
        for key, spec in (schema.get('properties') or {}).items():
            text = key + ('*' if key in required else '')
            if isinstance(spec, dict):
                kind = spec.get('type', '')
                if spec.get('enum'):
                    kind = '|'.join(map(str, spec['enum']))
                hint = str(spec.get('description', '')).strip().replace('\n', ' ')
                text += ':' + str(kind) + (' ' + hint[:60] if hint else '')
            params.append(text)
        description = str(row.get('description', '')).strip().replace('\n', ' ')
        lines.append('- ' + row['name'] + '(' + '; '.join(params) + ')' + (' ' + description[:120] if description else ''))
    return '\n'.join(lines)


def select_names(payload, names, base=None, *, hints=(), research=False):
    names = set(names)
    if isinstance(payload.get('internal_review'), dict):
        return names & REVIEW
    selected = names - OPTIONAL
    from hakimi.core.context_window import select_context
    rows, target = select_context(payload)
    from hakimi import paths
    from hakimi.voice.tts import offer_mode, offer_hum
    base = paths.base() if base is None else base
    if DRAW_TOOL in names and offer_drawing(payload, base):
        selected.add(DRAW_TOOL)
    if offer_mode(payload,base):
        selected.add('voice.speak')
    if offer_hum(payload,base):
        selected.add('voice.hum')
    if any(row.get('voice_ref') or 'voice.read message_id=' in str(row.get('text','')) for row in rows):
        selected.add('voice.read')
    elif target.get('reply_to') and (base/'state/voice.sqlite3').is_file():
        from hakimi.memory.voice_receipts import preview
        if preview(base,payload.get('session_key'),str(target['reply_to'])).get('text'):
            selected.add('voice.read')
    text = '\n'.join(str(row.get('text', '')) for row in rows)
    if '[QQ视频 video.watch_attachment ref=' in text:
        selected.add('video.watch_attachment')
    sources = [payload, *rows]
    def has_value(*fields):
        return any(source.get(field) for source in sources for field in fields)
    if has_value('image', 'image_path', 'image_paths', 'images', 'trusted_image_paths', 'allowed_image_paths') or re.search(r'\[CQ:image,|\[(?:群友发图|表情包图片)\(', text):
        selected.update(IMAGE)
    from hakimi.tools.bilibili_video import BARE_BV, miniapp_title
    if (has_value('video', 'video_url') or BARE_BV.search(text)
            or re.search(r'https?://(?:www\.|m\.)?(?:bilibili\.com|b23\.tv)/|\[CQ:video,', text, re.I)
            or any(miniapp_title(row.get('text', '')) for row in rows)):  # linkless Bilibili card
        selected.update(VIDEO)
    if has_value('available_files', 'file', 'file_id', 'file_name', 'attachments') or re.search(r'\[CQ:file,', text):
        selected.update(FILES)
    from hakimi.chat.turn_text import current_text
    from hakimi.memory.memory_lifecycle import social_signal
    from hakimi.memory.memory_recall import opportunity
    current = current_text(payload, base=base)
    if DIARY_EXPORT.search(current) and not NO_DIARY_EXPORT.search(current):
        selected.add('diary.export')
    if FILE_REQUEST.search(current):
        selected.update(FILES - {'diary.export'})
    if DAILY_REPORT & set(hints):
        selected.update(DAILY_REPORT)
    elif not research:
        from hakimi.tools.daily_report_intent import tools_suggested
        if tools_suggested(payload, base):
            selected.update(DAILY_REPORT)
    if not research:
        selected.difference_update(ON_DEMAND)
        selected.update(ON_DEMAND.intersection(hints))
        if DIARY.search(current):
            selected.add('diary.read')
        recall = opportunity(dict(target, text=current), payload.get('session_key'))
        if GRAPH.search(current) or (recall and recall['tool'] == 'memory.graph'):
            selected.add('memory.graph')
        if SOCIAL.search(current) or social_signal(current):
            selected.add('memory.social')
        if RUNTIME.search(current):
            selected.add('runtime.status')
    return selected & names
