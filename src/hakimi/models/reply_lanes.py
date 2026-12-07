"""Reply lanes chosen by the decision model: lite, standard (Hydrogen) or complex.

Without the decision model the Python rules in ``task_routing`` decide between the
standard and complex lanes, exactly as before.  With it, two questions in the
turn's single decision request replace those rules' guesses:

  * ``deep``  - does the latest message need careful reasoning?  Moves a turn to the
                complex lane (within its daily quota), or back from a rule's guess.
  * ``light`` - is a short casual reply enough?  Moves a standard turn to the lite
                model in the same conversation.

Explicit requests (asking for Carbon, a derivation, source research, a multi-step
task, a photographed problem, internal reviews) keep the rule's choice.
"""
from __future__ import annotations

DEEP_QUESTION = ('哈基米要接的最新消息（带→的那条，没有就看最后几条），需要严谨推导、专业技术分析、'
                 '排查代码或多步推理，值得认真长篇作答吗？')
DEEP_TRUE = '需要深度思考的难题'
DEEP_FALSE = '日常闲聊或一般问答'
# Pure everyday banter goes to lite; expert knowledge, careful reasoning, web
# research, tool actions (@mention/files/diary/media) and cross-group recall
# stay on Hydrogen.  The wake-time clock is in every prompt, so time conversion
# still counts as everyday chat.
LIGHT_QUESTION = ('哈基米要接的最新消息（带→的那条，没有就看最后几条）属于纯口语日常闲聊吗？'
                  '比如寒暄、接梗、闲聊吐槽、生活小事、简单常识、换算时间，只发普通文字回复就能接好；'
                  '需要专业知识、严谨推理、上网查资料、@某位群友、看图/看视频、查记忆/翻记录、'
                  '或执行发文件/日记/日报等工具操作的不算。')
LIGHT_TRUE = '纯口语日常闲聊，直接回几句就够'
LIGHT_FALSE = '需要专业知识、推理、查资料或调用操作工具（如@人/看图/查记忆）'

# Rule reasons the decision model may overrule; anything else is explicit.
GUESSED = frozenset({
    'routine_default', 'analysis_request', 'math_physics_reasoning', 'cs_algorithm_reasoning',
    'code_debug_reasoning', 'hard_reasoning', 'technical_reasoning', 'compound_question',
})
DEFAULTS = {'deep_above': .8, 'deep_drop_below': .3, 'lite_above': .85}


def questions() -> dict:
    from hakimi.models.decision_client import noul
    return {'deep': noul(DEEP_QUESTION, DEEP_TRUE, DEEP_FALSE),
            'light': noul(LIGHT_QUESTION, LIGHT_TRUE, LIGHT_FALSE)}


def askable(claim: dict | None, cfg: dict) -> bool:
    if not claim or not cfg.get('lanes_enabled'):
        return False
    routing = claim.get('task_model_routing')
    payload = claim.get('payload') if isinstance(claim.get('payload'), dict) else {}
    return (isinstance(routing, dict) and routing.get('reason') in GUESSED
            and not isinstance(payload.get('internal_review'), dict))


import re

_BOT_AT_PREFIX = re.compile(r'^(?:\[CQ:at,qq=[^\]]+\]\s*|@(?:哈基米|9000000000000000001)\s*)+')
_TARGET_MEDIA_RE = re.compile(r'\[(?:群友发图|CQ:(?:image|video|file),|QQ视频 video\.watch_attachment)')
_RECALL_PERSON_RE = re.compile(r'认识|记得|认得|印象|了解|是谁')


def lite_block_reason(data: dict, context: dict, claim: dict | None, routed_tools=()) -> str | None:
    """Return a short reason to stay on Hydrogen instead of downgrading to lite."""
    from hakimi.prompt.tool_selection import LITE_PASSIVE_TOOLS, MENTION_REQUEST
    if any(name not in LITE_PASSIVE_TOOLS for name in (routed_tools or ())):
        return 'routed_tool'
    hints = (claim or {}).get('_prompt_tool_hints') or ()
    if hints:
        return 'prompt_tool_hint'
    rt = context.get('reply_target') if isinstance(context.get('reply_target'), dict) else {}
    target_text = str(rt.get('text') or '')
    if not target_text:
        rows = context.get('recent_context_messages') or context.get('recent_context_messages_untrusted') or []
        target_id = str(rt.get('message_id') or '')
        match = next((r for r in reversed(rows) if isinstance(r, dict) and target_id and str(r.get('message_id', '')) == target_id), None)
        if match is None and rows and isinstance(rows[-1], dict):
            match = rows[-1]
        if isinstance(match, dict):
            target_text = str(match.get('text') or '')
    stripped = _BOT_AT_PREFIX.sub('', target_text.strip()).strip()
    if stripped and MENTION_REQUEST.search(stripped):
        return 'mention_request'
    if _TARGET_MEDIA_RE.search(target_text):
        return 'target_media'
    payload_msgs = data.get('recent_context_messages') if isinstance(data, dict) else None
    target_id = str(rt.get('message_id') or '')
    if target_id and isinstance(payload_msgs, list):
        raw_target = next((m for m in reversed(payload_msgs) if isinstance(m, dict) and str(m.get('message_id', '')) == target_id), None)
        if isinstance(raw_target, dict) and (raw_target.get('image_paths') or _TARGET_MEDIA_RE.search(str(raw_target.get('text', '')))):
            return 'target_media'
    notes = context.get('scoped_memory_data') or ()
    if stripped and _RECALL_PERSON_RE.search(stripped) and any(
        '人物' in str(n) and '来源：group:' in str(n) for n in notes
    ):
        return 'cross_group_person_memory'
    return None


def choose(rule_reason: str, deep: float | None, light: float | None, cfg: dict, *, allow_lite: bool = True) -> str | None:
    """'complex', 'standard', 'lite' or None (keep the rule's choice)."""
    if deep is None:
        return None
    limits = {key: float(cfg.get(key, value)) for key, value in DEFAULTS.items()}
    if deep >= limits['deep_above']:
        return 'complex'
    if rule_reason != 'routine_default' and deep >= limits['deep_drop_below']:
        return None  # Unsure: the rule's complex guess stands.
    if (allow_lite and light is not None and light >= limits['lite_above']
            and deep < limits['deep_drop_below'] and str(cfg.get('lite_model') or '')):
        return 'lite'
    return 'standard'


def apply(base, claim: dict, lane: str | None, cfg: dict) -> dict | None:
    """Rewrite ``claim['task_model_routing']`` for the chosen lane; returns the new routing."""
    routing = claim.get('task_model_routing')
    if lane is None or not isinstance(routing, dict):
        return None
    complex_now = routing.get('provider') == 'antigravity'
    rule = routing.get('reason')
    new = None
    if lane == 'complex' and not complex_now:
        from hakimi.models import antigravity_tasks
        from hakimi.models.vertex_model import native_model
        options = antigravity_tasks.settings(base)
        payload = claim.get('payload') if isinstance(claim.get('payload'), dict) else {}
        if options.get('complex') and antigravity_tasks.complex_quota_available(
                base, options, trigger_id=payload.get('trigger_id')):
            new = {'model': native_model(options['complex']), 'reason': 'decision_complex',
                   'provider': 'antigravity'}
    elif lane in ('standard', 'lite') and (complex_now or rule != 'routine_default'):
        from hakimi.models import vertex_route
        route = vertex_route.load(base)
        if route.enabled:
            new = {'model': route.model, 'reason': 'decision_standard'}
    elif lane == 'lite' and rule == 'routine_default':
        new = {'model': str(cfg['lite_model']), 'reason': 'decision_lite', 'lane': 'lite'}
    if new is None:
        return None
    new['rule_reason'] = rule
    claim['task_model_routing'] = new
    return new
