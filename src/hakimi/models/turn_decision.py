"""One Decisions-API call per Hydrogen turn, made while the prompt is assembled.

The chat window (and recalled memories) is the shared input; each judgement is a
yes/no question scored in the same pass:
  * should_reply - proactive turns that already passed dsh and the Python scorer:
                   a low probability ends the turn as a skip before any Vertex request.
  * tool_*       - one per optional tool (slim tool layout): offered after the context
                   when likely needed.
  * mem_*        - one per recalled memory note: clearly irrelevant notes are left out.
  * deep/light   - reply lane (complex, standard Hydrogen or lite), see ``reply_lanes``.

The result is stored in ``claim['_decision']``.  Any failure leaves the turn exactly
as it would be without the decision model.
"""
from __future__ import annotations

import time

PERSONA = '哈基米是QQ群里的猫系群友（机器人），说话简短，会答疑、接梗、补充信息，不刷屏，不打断群友之间的私人对话。'
REPLY_QUESTION = (PERSONA + '根据上面的群聊，哈基米现在接一句话合适吗？'
                  '最新消息里叫到“哈基米”、向她提问、回应她刚说的话时一定算合适；公开求助、分享链接或图片求反应、'
                  '她能自然补充有用的一点时也算合适。群友两人之间私下约事、话题已结束、只有表情或刷屏、'
                  '她刚说过且没人接话时算不合适。')
REPLY_TRUE = '值得哈基米开口'
REPLY_FALSE = '哈基米保持安静更好'

# Thresholds on the "yes" probability (configurable in aux_config decision.*).
DEFAULTS = {'gate_skip_below': .2, 'tool_offer_above': .75, 'tool_offer_max': 3, 'memory_keep_above': .25}

GATE_WINDOW = 40        # recent gate answers remembered
GATE_MIN_SAMPLES = 20
GATE_MAX_SKIP_SHARE = .85


def _messages(context: dict, limit: int = 20) -> list:
    rows = context.get('recent_context_messages') or context.get('recent_context_messages_untrusted') or []
    result = []
    for row in rows[-limit:]:
        if not isinstance(row, dict):
            continue
        name = '哈基米' if str(row.get('user_id')) == 'SELF' else str(row.get('nickname') or '群友')[:16]
        result.append((str(row.get('message_id', ''))[-6:], name, str(row.get('text', ''))[:300]))
    return result


def build_input(context: dict, memories: list) -> str:
    target = context.get('reply_target') if isinstance(context.get('reply_target'), dict) else {}
    target_id = str(target.get('message_id', ''))[-6:]
    lines = ['【群聊，从早到晚；“哈基米”是她自己】']
    for mid, name, text in _messages(context):
        lines.append(f'{"→" if mid and mid == target_id else ""}[{mid}] {name}：{text}')
    if memories:
        lines.append('【哈基米的记忆笔记】')
        lines += [f'M{index}：{str(note)[:200]}' for index, note in enumerate(memories)]
    return '\n'.join(lines)


def tool_key(name: str) -> str:
    return 'tool_' + name.replace('.', '-')


def build_questions(*, ask_reply: bool, tools: dict, memories: list) -> dict:
    from hakimi.models.decision_client import noul
    questions = {}
    if ask_reply:
        questions['should_reply'] = noul(REPLY_QUESTION, REPLY_TRUE, REPLY_FALSE)
    for name, hint in tools.items():
        questions[tool_key(name)] = noul(f'哈基米回复这段群聊时，很可能需要“{hint}”这个功能吗？')
    for index in range(len(memories)):
        questions[f'mem_{index}'] = noul(f'记忆笔记M{index}和当前群聊话题或说话的人有关，回复时可能用得上吗？')
    return questions


def _filter_memories(context: dict, keep: set[int]) -> None:
    notes = context.get('scoped_memory_data')
    if not isinstance(notes, list) or not notes:
        return
    kept = [note for index, note in enumerate(notes) if index in keep]
    if len(kept) == len(notes):
        return
    dropped = {str(note) for index, note in enumerate(notes) if index not in keep}
    if kept:
        context['scoped_memory_data'] = kept
    else:
        context.pop('scoped_memory_data', None)
    axial = context.get('rolling_and_axial_memory')
    if isinstance(axial, dict):
        threads = axial.get('vertical_threads')
        if isinstance(threads, dict):
            for key, lines in list(threads.items()):
                if isinstance(lines, list):
                    threads[key] = [line for line in lines if str(line) not in dropped]
        from hakimi.memory.rolling_context import timeline_row
        dropped_rows = [timeline_row(line) for line in dropped]
        if isinstance(axial.get('horizontal_timeline'), list):
            axial['horizontal_timeline'] = [row for row in axial['horizontal_timeline'] if row not in dropped_rows]


def gate_allows_skip(base, wants_skip: bool) -> bool:
    """Record a gate answer; refuse skips while answers look broken.

    Proactive turns reaching the gate already passed dsh and the Python scorer,
    so a model that says "stay silent" to nearly all of them is misbehaving
    (wrong model, prompt drift).  Then Hakimi keeps her normal behaviour.
    """
    from hakimi.models.decision_client import _update_state
    def change(state):
        recent = [bool(v) for v in state.get('gate_recent', ())][-(GATE_WINDOW - 1):]
        state['gate_recent'] = recent + [wants_skip]
    state = _update_state(base, change)
    recent = state.get('gate_recent', [])
    if not wants_skip:
        return False
    return len(recent) < GATE_MIN_SAMPLES or sum(recent) / len(recent) <= GATE_MAX_SKIP_SHARE


def apply(data: dict, base, context: dict, claim: dict | None, *, client=None, layout=None) -> dict | None:
    """Ask the decision model and apply its answer to ``context`` and ``claim``."""
    if claim is None or isinstance(data.get('internal_review'), dict) or data.get('cold_topic_request'):
        return None
    from hakimi.models import aux_config
    cfg = aux_config.decision_config(base)
    if client is None:
        from hakimi.models.decision_client import client_for
        client = client_for(base)
    if client is None:
        return None
    limits = {key: float(cfg.get(key, value)) for key, value in DEFAULTS.items()}
    layout = aux_config.tool_layout(base) if layout is None else layout
    wake_mode = str(data.get('wake_mode', ''))
    ask_reply = bool(cfg.get('gate_enabled')) and wake_mode in set(cfg.get('gate_modes') or ())
    from hakimi.prompt.tool_selection import ROUTE_HINTS
    tools = dict(ROUTE_HINTS) if cfg.get('routing_enabled') and layout == 'slim' else {}
    notes = context.get('scoped_memory_data') if cfg.get('memory_filter_enabled') else None
    memories = list(notes) if isinstance(notes, list) and len(notes) > 2 else []
    from hakimi.models import reply_lanes
    lanes = reply_lanes.askable(claim, cfg)
    if not (ask_reply or tools or memories or lanes) or not _messages(context):
        return None
    questions = build_questions(ask_reply=ask_reply, tools=tools, memories=memories)
    if lanes:
        questions.update(reply_lanes.questions())
    session = str(data.get('session_key', ''))
    allow_free = session.startswith('group:') or bool(cfg.get('free_tier_private_sessions'))
    started = time.monotonic()
    from hakimi.models.decision_client import DecisionUnavailable, probability
    try:
        answers = client.decide('turn', build_input(context, memories), questions, allow_free=allow_free)
    except (DecisionUnavailable, ValueError) as exc:
        claim['_decision'] = {'error': str(exc)}
        return None
    result = {'ms': int((time.monotonic() - started) * 1000)}
    if ask_reply:
        chance = probability(answers, 'should_reply')
        if chance is not None:
            result['reply_p'] = round(chance, 3)
            wants_skip = chance < limits['gate_skip_below']
            if gate_allows_skip(base, wants_skip):
                result['reply'] = False
            elif wants_skip:
                result['gate_overridden'] = True
    if tools:
        scored = sorted(((probability(answers, tool_key(name)) or 0, name) for name in tools), reverse=True)
        picks = [name for score, name in scored if score > limits['tool_offer_above']]
        result['tools'] = sorted(picks[:int(limits['tool_offer_max'])])
    if memories:
        scores = [probability(answers, f'mem_{index}') for index in range(len(memories))]
        if all(score is not None for score in scores):
            keep = {index for index, score in enumerate(scores) if score >= limits['memory_keep_above']}
            keep.add(max(range(len(scores)), key=scores.__getitem__))  # Never drop every note.
            _filter_memories(context, keep)
            result['memories_kept'] = [len(keep), len(memories)]
    if lanes and result.get('reply') is not False:
        deep, light = probability(answers, 'deep'), probability(answers, 'light')
        if deep is not None:
            result['deep_p'] = round(deep, 3)
        if light is not None:
            result['light_p'] = round(light, 3)
        block_reason = reply_lanes.lite_block_reason(data, context, claim, result.get('tools', ()))
        if block_reason:
            result['lite_blocked'] = block_reason
            if block_reason == 'mention_request' and layout == 'slim':
                picks = list(result.get('tools') or [])
                if 'members.mention' not in picks:
                    result['tools'] = sorted([*picks, 'members.mention'])
        lane = reply_lanes.choose(claim['task_model_routing'].get('reason'), deep, light, cfg,
                                  allow_lite=(block_reason is None))
        if lane:
            result['lane'] = lane
            try:
                routed = reply_lanes.apply(base, claim, lane, cfg)
            except Exception as exc:  # A lane change is optional; the rule's route stands.
                routed = None
                result['lane_error'] = type(exc).__name__
            if routed:
                result['route'] = routed['reason']
    claim['_decision'] = result
    return result
