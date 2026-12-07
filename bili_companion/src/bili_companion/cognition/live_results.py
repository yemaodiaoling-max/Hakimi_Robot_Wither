"""Perception result type, the budget pause signal and model-response validation."""
from dataclasses import dataclass
import json
import math

from bili_companion.domain import Observation, Candidate


class BudgetPaused(RuntimeError):
    pass


@dataclass(frozen=True)
class PerceptionResult:
    status: str
    observation: Observation
    candidate: Candidate | None
    request_ids: tuple[str, ...]
    usage: dict
    interest: str | None = None
    next_action: str = 'continue'
    summary: str = ''
    summary_evidence_ids: tuple[str, ...] = ()
    comment_candidate: object | None = None
    comment_status: str = 'silent'
    child_status: str = 'not_requested'
    child_role: str | None = None
    live_decision_status: str = 'not_requested'


def finite(value, minimum=0):
    if type(value) not in (int,float) or not math.isfinite(value) or value < minimum:
        raise ValueError('invalid finite numeric value')


def _json_response(response, *, max_chars=8000):
    candidates = response.get('candidates')
    if type(candidates) is not list or len(candidates) != 1 or candidates[0].get('finishReason') != 'STOP':
        raise ValueError('incomplete model response')
    parts = candidates[0].get('content', {}).get('parts', [])
    if any('functionCall' in part for part in parts):
        raise ValueError('model tool calls forbidden')
    body = ''.join(part['text'] for part in parts if type(part.get('text')) is str and not part.get('thought'))
    if len(body) > max_chars:
        raise ValueError('model text oversized')
    value = json.loads(body)
    if type(value) is not dict:
        raise ValueError('model output must be an object')
    return value


def usage_counts(response):
    usage = response.get('usageMetadata')
    if type(usage) is not dict:
        raise ValueError('usage missing')
    counts = {}
    for key in ('promptTokenCount','candidatesTokenCount','thoughtsTokenCount'):
        value = usage.get(key, 0 if key == 'thoughtsTokenCount' else None)
        if type(value) is not int or not 0 <= value <= 10_000_000:
            raise ValueError('invalid usage')
        counts[key] = value
    total = usage.get('totalTokenCount', sum(counts.values()))
    if type(total) is not int or total < counts['promptTokenCount']:
        raise ValueError('invalid total usage')
    # Output includes thinking; total acts as a conservative reconciliation check.
    counts['billableOutputTokens'] = max(counts['candidatesTokenCount']+counts['thoughtsTokenCount'],
                                         total-counts['promptTokenCount'])
    return counts
