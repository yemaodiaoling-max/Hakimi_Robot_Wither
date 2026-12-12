"""Exchange optional prompt data for a group preference within the same budget."""
import json

from hakimi.persona.prompt_language import context as positive_context
from hakimi.prompt.prompt_budget import estimate_tokens
from hakimi.social.group_preference import preference


def _size(fields):
    # Both renderers filter guidance and strip metadata from examples. Account
    # only for the fields we replace, in exactly their serialized form.
    wire = json.dumps(positive_context(fields), ensure_ascii=False, separators=(',', ':'))
    return estimate_tokens(wire), len(wire.encode('utf-8'))


def apply_preference(context, data, rows, target, base, now):
    feeling = preference(data, rows, target, base, now)
    if not feeling:
        return
    fields = {k: context[k] for k in ('social_behavior', 'selected_real_dialogues') if k in context}
    tokens, size = _size(fields)
    samples = fields.get('selected_real_dialogues', [])
    band = fields.get('social_behavior', {}).get('band')
    hint = {'本群印象': feeling, '缘由': '仅据本群可见互动'}
    if band:
        hint['band'] = band
    for count in range(len(samples), -1, -1):
        replacement = {'social_behavior': hint}
        if count:
            replacement['selected_real_dialogues'] = samples[:count]
        cost, length = _size(replacement)
        if cost < tokens and length <= size:
            context.update(replacement)
            if not count:
                context.pop('selected_real_dialogues', None)
            return
    # New speakers can lack both an assessment and dialogue examples. The
    # existing voice reminder repeats the global persona; shorten only that
    # reminder, retaining its relationship tone and any nearby owner context.
    voice = context.get('voice_continuity')
    if voice and not band:
        from hakimi.prompt.speaker_voice import _VOICE_BY_BAND
        concise = voice.replace(_VOICE_BY_BAND['unknown'], '自然接话，按普通群友的分寸。')
        before = _size(dict(fields, voice_continuity=voice))
        after = _size(dict(fields, voice_continuity=concise, social_behavior=hint))
        if after[0] < before[0] and after[1] <= before[1]:
            context.update(voice_continuity=concise, social_behavior=hint)
            return
    minimal = {'social_behavior': {'本群印象': feeling}}
    cost, length = _size(minimal)
    if cost < tokens and length <= size:
        context.pop('selected_real_dialogues', None)
        context.update(minimal)
