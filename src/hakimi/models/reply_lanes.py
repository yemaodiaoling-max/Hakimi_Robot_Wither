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
LIGHT_QUESTION = ('哈基米要接的最新消息（带→的那条，没有就看最后几条）属于日常聊天吗？比如寒暄、接梗、闲聊吐槽、'
                  '生活小事、简单常识、换算时间，用口语聊几句就能接好（可以多说几句）；'
                  '需要专业知识、严谨推理、上网查资料或明确要求@某位群友的不算。')
LIGHT_TRUE = '日常聊天，口语聊几句就够'
LIGHT_FALSE = '需要专业知识、严谨推理、查资料或要求@别人'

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

_QUOTE_PREFIX = re.compile(r'(?:\[引用[^\]]*\]|\[CQ:reply,[^\]]*\])\s*')
_BOT_AT_TOKEN = re.compile(r'(?:\[CQ:at,qq=9000000000000000001\]|@(?:哈基米|9000000000000000001))\s*')
_RECALL_PERSON_RE = re.compile(r'认识|记得|认得|印象|了解|是谁')
# Only explicit action/recall prompt hints hold on Hydrogen; passive hints like
# social_memory_opportunity (memory.social) or own_diary_memory (diary.read) never block lite.
_ACTIVE_PROMPT_HINTS = frozenset({'daily_report.read', 'daily_report.send', 'memory.graph'})


def lite_block_reason(data: dict, context: dict, claim: dict | None, routed_tools=()) -> str | None:
    """Return a short reason to stay on Hydrogen instead of downgrading to lite."""
    from hakimi.prompt.tool_selection import LITE_PASSIVE_TOOLS, MENTION_REQUEST
    if any(name not in LITE_PASSIVE_TOOLS for name in (routed_tools or ())):
        return 'routed_tool'
    hints = set((claim or {}).get('_prompt_tool_hints') or ())
    if hints & _ACTIVE_PROMPT_HINTS:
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
    stripped = _BOT_AT_TOKEN.sub('', _QUOTE_PREFIX.sub('', target_text.strip())).strip()
    if stripped and MENTION_REQUEST.search(stripped):
        return 'mention_request'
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
