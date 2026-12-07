"""Google AI Studio Decisions API client (gemini-decision-1), with a free key and a paid key.

The Decisions API scores yes/no ("noul"), choice and score questions about one shared
input in a single pass and returns probabilities; output tokens are never billed.
Endpoint: ``POST {base}/v1beta/decisions`` with ``{"model", "input", "questions"}``.

Optional by design: with no key found, ``client_for`` returns None and every caller
keeps its normal behaviour.  Keys are looked up in order: the configured file, the
credential vault entry, the HAKIMI_DECISION_FREE_KEY / HAKIMI_DECISION_PAID_KEY
environment variables, then ``secrets/aistudio_free.key`` / ``aistudio_paid.key``
in the install root.  With no configured model, the first model offering
``createDecision`` is discovered from the key's model list and cached a day.

The free key is used until its daily request budget (counted locally, reset at
midnight Pacific) is spent or AI Studio answers 429; the paid key then serves.  The
paid key has its own daily request cap.  After repeated failures the client rests
for a while, so a broken key or outage never adds latency to every turn.

Diagnostics go to ``state/decision_calls.jsonl``: purpose, key tier, question count,
token count, latency and status only; never the input, the answers or the key.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener
from zoneinfo import ZoneInfo

from hakimi.core.http import NoRedirect

QUOTA_ZONE = ZoneInfo('America/Los_Angeles')
STATE_FILE = 'state/decision_quota.json'
LOG_FILE = 'state/decision_calls.jsonl'
TIERS = ('free', 'paid')
ENV_KEYS = {'free': 'HAKIMI_DECISION_FREE_KEY', 'paid': 'HAKIMI_DECISION_PAID_KEY'}
METHOD = 'createDecision'
BREAKER_FAILURES = 3          # consecutive failed calls before resting
BREAKER_SECONDS = 600         # how long to rest
MODEL_CACHE_SECONDS = 86400
KEY_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')
_LOCK = threading.Lock()
_CONFIGURED: dict = {}


class DecisionUnavailable(RuntimeError):
    """No key could answer; the caller keeps its normal behaviour."""


def quota_day(now: float) -> str:
    return datetime.fromtimestamp(now, QUOTA_ZONE).strftime('%Y-%m-%d')


def next_quota_reset(now: float) -> float:
    local = datetime.fromtimestamp(now, QUOTA_ZONE)
    midnight = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.timestamp()


def _state_path(base) -> Path:
    return Path(base) / STATE_FILE


def _load_state(base) -> dict:
    try:
        value = json.loads(_state_path(base).read_text(encoding='utf-8'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(base, value: dict) -> None:
    try:
        path = _state_path(base)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name('.' + path.name + '.tmp')
        tmp.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
        tmp.replace(path)
    except OSError:
        pass


def _update_state(base, change) -> dict:
    with _LOCK:
        state = _load_state(base)
        change(state)
        _save_state(base, state)
        return state


def _log(base, row: dict) -> None:
    try:
        path = Path(base) / LOG_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > 2 * 1024 * 1024:
            path.replace(path.with_suffix('.jsonl.1'))
        with path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(row, ensure_ascii=False, separators=(',', ':')) + '\n')
    except OSError:
        pass


def _read_key(path: Path) -> str:
    try:
        return path.read_text(encoding='utf-8').strip() if path.is_file() else ''
    except OSError:
        return ''


def resolve_keys(base, cfg: dict) -> dict:
    from hakimi.models.aux_config import resolve_api_key, root_for
    root = root_for(base)
    keys = {}
    for tier in TIERS:
        key = resolve_api_key({'api_key_file': cfg.get(f'{tier}_api_key_file', ''),
                               'credential_key': cfg.get(f'{tier}_credential_key', '')})
        key = key or os.environ.get(ENV_KEYS[tier], '').strip()
        keys[tier] = key or _read_key(root / 'secrets' / f'aistudio_{tier}.key')
    return keys


def _enabled(cfg: dict) -> bool:
    value = cfg.get('enabled', 'auto')
    return value is True or str(value).lower() in ('auto', 'true', '1', 'yes', 'on')


def configured(base, *, ttl: float = 60.0) -> bool:
    """Enabled and at least one key present.  Cached briefly; reads no network."""
    from hakimi.models import aux_config
    key = str(Path(base).resolve())
    hit = _CONFIGURED.get(key)
    if hit and time.monotonic() - hit[0] < ttl:
        return hit[1]
    cfg = aux_config.decision_config(base)
    value = _enabled(cfg) and any(resolve_keys(base, cfg).values())
    _CONFIGURED[key] = (time.monotonic(), value)
    return value


def noul(instructions: str, true_description: str = '', false_description: str = '') -> dict:
    question = {'type': 'noul', 'instructions': instructions}
    if true_description or false_description:
        question['criteria'] = {'true_description': true_description, 'false_description': false_description}
    return question


class DecisionClient:
    def __init__(self, base, cfg: dict, *, keys=None, opener=None, clock=time.time):
        self.base, self.cfg, self.clock = Path(base), dict(cfg), clock
        self._keys = keys
        self.opener = opener or build_opener(NoRedirect)

    def keys(self) -> dict:
        if self._keys is None:
            self._keys = resolve_keys(self.base, self.cfg)
        return self._keys

    def ready(self) -> bool:
        return any(self.keys().get(tier) for tier in TIERS)

    def _root(self) -> str:
        return str(self.cfg.get('base_url') or 'https://generativelanguage.googleapis.com').rstrip('/')

    # -- model -------------------------------------------------------------
    def model(self, deadline: float) -> str:
        if self.cfg.get('model'):
            return str(self.cfg['model'])
        state = _load_state(self.base)
        if state.get('model') and self.clock() - float(state.get('model_at', 0)) < MODEL_CACHE_SECONDS:
            return str(state['model'])
        for tier in TIERS:
            key = self.keys().get(tier)
            if not key:
                continue
            try:
                names = self._list_models(key, deadline)
            except (HTTPError, URLError, OSError, ValueError):
                continue
            picks = sorted(names, key=lambda name: ('preview' in name or 'exp' in name, len(name), name))
            if picks:
                _update_state(self.base, lambda s: s.update(model=picks[0], model_at=self.clock()))
                return picks[0]
        return ''

    def _list_models(self, key: str, deadline: float) -> list:
        names, token = [], ''
        while True:
            left = deadline - time.monotonic()
            if left <= .3:
                raise TimeoutError('model_discovery_timeout')
            url = self._root() + '/v1beta/models?pageSize=1000' + (f'&pageToken={token}' if token else '')
            with self.opener.open(Request(url, headers={'x-goog-api-key': key}), timeout=left) as response:
                body = json.loads(response.read().decode('utf-8'))
            names += [str(item.get('name', '')).removeprefix('models/') for item in body.get('models', ())
                      if METHOD in (item.get('supportedGenerationMethods') or ())]
            token = body.get('nextPageToken') or ''
            if not token:
                return names

    # -- tiers and breaker ---------------------------------------------------
    def _tiers(self, now: float, *, allow_free: bool) -> list[str]:
        keys, state, day = self.keys(), _load_state(self.base), quota_day(now)
        tiers = []
        free_used = int(state.get('free_requests', 0)) if state.get('free_day') == day else 0
        if (allow_free and keys.get('free') and now >= float(state.get('free_blocked_until', 0))
                and free_used < int(self.cfg.get('free_daily_request_limit', 9500))):
            tiers.append('free')
        if keys.get('paid'):
            used = int(state.get('paid_requests', 0)) if state.get('paid_day') == day else 0
            if used < int(self.cfg.get('paid_daily_request_limit', 3000)):
                tiers.append('paid')
        return tiers

    def _resting(self, now: float) -> bool:
        return now < float(_load_state(self.base).get('rest_until', 0))

    def _outcome(self, success: bool) -> None:
        def change(state):
            if success:
                state['failures'] = 0
                return
            state['failures'] = int(state.get('failures', 0)) + 1
            if state['failures'] >= BREAKER_FAILURES:
                state['rest_until'] = self.clock() + BREAKER_SECONDS
                state['failures'] = 0
        _update_state(self.base, change)

    def _count(self, tier: str, now: float) -> None:
        def change(state):
            day = quota_day(now)
            if state.get(f'{tier}_day') != day:
                state[f'{tier}_day'], state[f'{tier}_requests'] = day, 0
            state[f'{tier}_requests'] = int(state.get(f'{tier}_requests', 0)) + 1
        _update_state(self.base, change)

    def _post(self, key: str, body: dict, timeout: float) -> dict:
        request = Request(self._root() + '/v1beta/decisions', data=json.dumps(body).encode('utf-8'), method='POST',
                          headers={'Content-Type': 'application/json', 'x-goog-api-key': key})
        with self.opener.open(request, timeout=timeout) as response:
            return json.loads(response.read().decode('utf-8'))

    # -- call ---------------------------------------------------------------
    def decide(self, purpose: str, input_text: str, questions: dict, *, timeout: float | None = None,
               allow_free: bool = True) -> dict:
        """Return ``answers`` keyed like ``questions``, or raise DecisionUnavailable."""
        bad = [key for key in questions if not KEY_RE.match(key)]
        if bad or not questions or not str(input_text).strip():
            raise ValueError('invalid_decision_request')
        if self._resting(self.clock()):
            raise DecisionUnavailable('resting')
        timeout = float(timeout or self.cfg.get('timeout_seconds', 5))
        deadline = time.monotonic() + timeout
        model = self.model(deadline)
        if not model:
            _log(self.base, {'at': round(self.clock(), 3), 'purpose': purpose, 'status': 'no_model'})
            self._outcome(False)
            raise DecisionUnavailable('no_model')
        body = {'model': model, 'input': str(input_text), 'questions': questions}
        last = 'no_key'
        for tier in self._tiers(self.clock(), allow_free=allow_free):
            left = deadline - time.monotonic()
            if left <= .3:
                last = 'timeout'
                break
            started = time.monotonic()
            row = {'at': round(self.clock(), 3), 'purpose': purpose, 'tier': tier, 'model': model,
                   'questions': len(questions)}
            try:
                self._count(tier, self.clock())
                value = self._post(self.keys()[tier], body, left)
            except HTTPError as exc:
                detail = exc.read(2048).decode('utf-8', 'replace') if exc.fp else ''
                row.update(status=exc.code, ms=int((time.monotonic() - started) * 1000))
                code = ''
                try:
                    code = str((json.loads(detail).get('error') or {}).get('code', ''))
                except (ValueError, AttributeError):
                    pass
                if code:
                    row['error'] = code[:40]
                if exc.code == 429 and tier == 'free':
                    # Daily budget gone or a burst: rest the free key, longer when it repeats.
                    state = _load_state(self.base)
                    streak = int(state.get('free_429_streak', 0)) + 1
                    until = (next_quota_reset(self.clock()) if streak >= 3
                             else self.clock() + 60 * streak)
                    _update_state(self.base, lambda s: s.update(free_blocked_until=until, free_429_streak=streak))
                    row['free_blocked_until'] = round(until)
                if exc.code == 404 and not self.cfg.get('model'):
                    _update_state(self.base, lambda s: s.pop('model', None))  # Rediscover next time.
                _log(self.base, row)
                last = f'http_{exc.code}' + (f'_{code}' if code else '')
                if exc.code in (429, 500, 502, 503, 504) or (exc.code in (400, 401, 403) and tier == 'free'
                                                             and code not in ('safety', 'prohibited_content',
                                                                              'blocklist', 'image_safety',
                                                                              'content_blocked')):
                    continue
                break
            except (URLError, OSError, ValueError) as exc:
                row.update(status=type(exc).__name__, ms=int((time.monotonic() - started) * 1000))
                _log(self.base, row)
                last = type(exc).__name__
                continue
            usage = value.get('usage') or {}
            answers = value.get('answers')
            row.update(status=200 if isinstance(answers, dict) else 'invalid_answers',
                       ms=int((time.monotonic() - started) * 1000), input_tokens=usage.get('total_input_tokens'))
            _log(self.base, row)
            if not isinstance(answers, dict):
                last = 'invalid_answers'
                break
            if tier == 'free':
                _update_state(self.base, lambda s: s.update(free_429_streak=0))
            self._outcome(True)
            return answers
        if last != 'no_key' and not last.startswith('http_429') and 'safety' not in last:
            self._outcome(False)
        raise DecisionUnavailable(last)


def probability(answers: dict, key: str) -> float | None:
    """Probability of "yes" for a noul answer, or None when missing or malformed."""
    item = answers.get(key) if isinstance(answers, dict) else None
    value = item.get('noul') if isinstance(item, dict) else None
    return float(value) if isinstance(value, (int, float)) and 0 <= value <= 1 else None


def client_for(base) -> DecisionClient | None:
    """None unless enabled and a key exists; the caller then behaves as without it."""
    from hakimi.models import aux_config
    cfg = aux_config.decision_config(base)
    if not _enabled(cfg):
        return None
    client = DecisionClient(base, cfg)
    return client if client.ready() else None
