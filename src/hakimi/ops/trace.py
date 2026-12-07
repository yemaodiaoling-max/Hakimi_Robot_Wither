"""One read-only timeline of a production moment or turn, joined from every diagnostic source.

    hakimi trace --at "2026-12-06 18:48" [--window 10m] [--tz UTC]
    hakimi trace --trigger <trigger_id>
    hakimi trace ... --json | --only tool,companion.call | --skip scheduler

Prints metadata only (times, names, statuses, codes, lanes, models, token counts,
request ids); never message text, prompts, arguments, URLs or member/group ids.
Missing sources are skipped with a one-line note.  See docs/diagnostics.md.
"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

from hakimi import paths

_SAFE = re.compile(r'[A-Za-z0-9_.:/@+=-]{1,120}')
_TRIGGER_SOURCES = {'tool', 'turn', 'routing', 'lifecycle', 'takeover', 'fallback'}
# Keys that may hold people, places or text; never printed even when they look like identifiers.
_PRIVATE = {'session_key', 'user_id', 'group_id', 'message_id', 'message_ids', 'reply_target_message_id',
            'text', 'url', 'prompt', 'arguments', 'args', 'detail', 'message', 'nickname', 'pid',
            'test_group', 'endpoint', 'trigger', 'reply_id', 'conversation_id', 'scope_hash'}


def safe(value):
    """A printable metadata value, or None: numbers, booleans and short identifier strings only."""
    if isinstance(value, bool) or isinstance(value, int):
        return value
    if isinstance(value, float):
        return round(value, 3)
    if isinstance(value, str) and _SAFE.fullmatch(value):
        return value
    if isinstance(value, str) and value:
        return 'other'
    return None


def pick(row, keys, **renamed):
    """Selected safe fields of a dict, in the given order."""
    fields = {}
    for key in keys:
        value = safe(row.get(key))
        if value is not None and value != '':
            fields[renamed.get(key, key)] = value
    return fields


def generic(row, skip=()):
    """Every safe top-level field except private/known ones; nested dicts flattened one level."""
    fields = {}
    for key, value in row.items():
        if key in _PRIVATE or key in skip or not isinstance(key, str):
            continue
        if isinstance(value, dict):
            for inner, item in value.items():
                item = safe(item)
                if item is not None and isinstance(inner, str) and inner not in _PRIVATE:
                    fields[f'{key}.{inner}'] = item
        elif isinstance(value, list):
            items = [safe(item) for item in value[:8]]
            if items and all(item is not None for item in items):
                fields[key] = ','.join(map(str, items))
        else:
            value = safe(value)
            if value is not None and value != '':
                fields[key] = value
    return fields


class Event(dict):
    """at (unix seconds), source, fields; plus join keys trigger / requests / companion."""

    def __init__(self, at, source, fields, *, trigger=None, requests=(), companion=None):
        super().__init__(at=float(at), source=source, fields=fields)
        self.trigger, self.requests, self.companion = trigger or None, set(requests), companion


def _jsonl(path):
    with open(path, 'rb') as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def _time(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            return None
        return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp()
    return None


def _short(value, size=12):
    return value[:size] if isinstance(value, str) and _SAFE.fullmatch(value) else None


# --- sources ---------------------------------------------------------------------------------

def tool_calls(path):
    for row in _jsonl(path):
        at = _time(row.get('at'))
        if at is None:
            continue
        diagnostics = row.get('diagnostics') if isinstance(row.get('diagnostics'), dict) else {}
        fields = pick(row, ('tool', 'status', 'error', 'outcome', 'elapsed_ms', 'lane', 'model', 'provider'))
        fields.update(generic(row, skip={'at', 'tool', 'status', 'error', 'outcome', 'elapsed_ms', 'lane',
                                         'model', 'provider', 'trigger_id', 'diagnostics'}))
        fields.update(generic({'diag': diagnostics}))
        trigger = row.get('trigger_id')
        if _short(trigger):
            fields['trigger'] = _short(trigger)
        yield Event(at, 'tool', fields, trigger=trigger if isinstance(trigger, str) else None,
                    requests=[x for x in diagnostics.get('model_request_ids') or () if isinstance(x, str)],
                    companion=_short(diagnostics.get('request')))


def turn_events(path):
    for row in _jsonl(path):
        trigger = row.get('trigger_id') if isinstance(row.get('trigger_id'), str) else None
        created, claimed, done = (_time(row.get(key)) for key in ('created_at', 'claimed_at', 'completed_at'))
        base = {'trigger': _short(trigger)} if _short(trigger) else {}
        if created is not None:
            fields = dict(base, event='created', **pick(row, ('wake_mode',)))
            if claimed is not None:
                fields['claim_after_s'] = round(claimed - created, 2)
            yield Event(created, 'turn', fields, trigger=trigger)
        if done is not None:
            fields = dict(base, event='completed', **pick(row, ('provider', 'outcome', 'takeover_reason')))
            if created is not None:
                fields['total_s'] = round(done - created, 2)
            yield Event(done, 'turn', fields, trigger=trigger)


def routing(path):
    for row in _jsonl(path):
        at = _time(row.get('at'))
        if at is None:
            continue
        trigger = row.get('trigger_id') if isinstance(row.get('trigger_id'), str) else None
        fields = {'trigger': _short(trigger)} if _short(trigger) else {}
        fields.update(pick(row, ('selected_model', 'reason')))
        error = row.get('error')
        error = error.get('code') or error.get('error') if isinstance(error, dict) else error
        if safe(error) is not None:
            fields['error'] = safe(error)
        requests = []
        for index, request in enumerate(row.get('actual_requests') or ()):
            if not isinstance(request, dict):
                continue
            if isinstance(request.get('request_id'), str):
                requests.append(request['request_id'])
            parts = [_short(request.get('request_id'), 8) or '-', safe(request.get('model')) or '-',
                     safe(request.get('provider')) or '-']
            tokens = [request.get(key) for key in ('promptTokenCount', 'cachedContentTokenCount', 'candidatesTokenCount')]
            if any(type(x) is int for x in tokens):
                parts.append('tok=' + '/'.join(str(x) if type(x) is int else '-' for x in tokens))
            for key in ('error_code', 'finish_reason', 'tool_protocol'):
                if safe(request.get(key)) is not None:
                    parts.append(f'{key}={safe(request[key])}')
            fields[f'req{index + 1}'] = ':'.join(map(str, parts))
        yield Event(at, 'routing', fields, trigger=trigger, requests=requests)


def lifecycle(path):
    for row in _jsonl(path):
        at = _time(row.get('at'))
        if at is None:
            continue
        trigger = row.get('trigger_id') if isinstance(row.get('trigger_id'), str) else None
        fields = {'trigger': _short(trigger)} if _short(trigger) else {}
        fields.update(pick(row, ('phase', 'reason', 'retry_after')))
        if isinstance(row.get('message_ids'), list):
            fields['messages'] = len(row['message_ids'])
        yield Event(at, 'lifecycle', fields, trigger=trigger)


def simple(name, keys):
    def read(path):
        for row in _jsonl(path):
            at = _time(row.get('at'))
            if at is not None:
                yield Event(at, name, pick(row, keys))
    read.__name__ = name
    return read


def gateway(path):
    for row in _jsonl(path):
        at = _time(row.get('at'))
        if at is None:
            continue
        fields = {'request': _short(row.get('request_id'), 8) or '-'}
        fields.update(pick(row, ('model', 'requested_model', 'method', 'http_status')))
        timing = row.get('timing') if isinstance(row.get('timing'), dict) else {}
        fields.update(pick(timing, ('elapsed_ms', 'first_byte_ms')))
        usage = row.get('usage') if isinstance(row.get('usage'), dict) else {}
        fields.update(pick(usage, ('promptTokenCount', 'cachedContentTokenCount', 'candidatesTokenCount',
                                   'thoughtsTokenCount'), promptTokenCount='in', cachedContentTokenCount='cached',
                           candidatesTokenCount='out', thoughtsTokenCount='thoughts'))
        fields.update(pick(row, ('error', 'error_code', 'status')))
        request = row.get('request_id')
        yield Event(at, 'gateway', fields, requests=[request] if isinstance(request, str) else ())


def _connect(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=2)


def _tables(db):
    return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def companion(path):
    """The video companion's QQ viewing requests and their model calls (qq_requests.sqlite3)."""
    with _connect(path) as db:
        tables = _tables(db)
        for ident, state, created, updated, result in db.execute(
                'SELECT id, state, created, updated, result FROM qq_requests'):
            short = _short(ident)
            yield Event(created, 'companion.request', {'request': short, 'event': 'created'}, companion=short)
            try:
                report = json.loads(result) if result else {}
            except ValueError:
                report = {}
            report = report if isinstance(report, dict) else {}
            fields = {'request': short, 'state': safe(state)}
            fields.update(pick(report, ('status', 'error', 'error_type', 'error_stage', 'http_status', 'coverage_status',
                                        'synthesis_status', 'view_mode', 'bvid', 'elapsed_seconds', 'cached',
                                        'observations_cached')))
            feedback = report.get('feedback') if isinstance(report.get('feedback'), dict) else {}
            fields.update({'feedback.' + key: value for key, value in pick(feedback, ('status', 'model', 'error')).items()})
            ids = [x for x in report.get('model_request_ids') or () if isinstance(x, str)]
            if ids:
                fields['model_calls'] = len(ids)
            diagnostics = report.get('diagnostics')
            if isinstance(diagnostics, dict):
                fields.update(generic({'diag': diagnostics}))
                ids += [x for x in diagnostics.get('model_request_ids') or () if isinstance(x, str)]
            yield Event(updated or created, 'companion.request', {k: v for k, v in fields.items() if v is not None},
                        companion=short, requests=ids)
        if 'qq_model_calls' not in tables:
            return
        providers, errors = {}, {}
        if 'cognition_call_providers' in tables:
            providers = dict(db.execute('SELECT request_id, provider FROM cognition_call_providers'))
        if 'cognition_route_errors' in tables:
            errors = dict(db.execute('SELECT request_id, code FROM cognition_route_errors'))
        for row in db.execute('SELECT id, owner, model, role, purpose, state, started, finished, error_code, '
                              'http_status, provider_code FROM qq_model_calls'):
            ident, owner, model, role, purpose, state, started, finished, error, status, code = row
            fields = {'request': _short(owner), 'call': ident.rsplit('-', 1)[-1][:10] if _short(ident) else None}
            fields.update(pick(dict(model=model, role=role, purpose=purpose, state=state, error_code=error,
                                    http_status=status, provider_code=code, line=providers.get(ident),
                                    route_error=errors.get(ident)),
                               ('model', 'role', 'purpose', 'state', 'error_code', 'http_status', 'provider_code',
                                'line', 'route_error')))
            if finished is not None:
                fields['duration_s'] = round(finished - started, 2)
            yield Event(started, 'companion.call', {k: v for k, v in fields.items() if v is not None},
                        companion=_short(owner), requests=[ident])


def takeovers(path):
    with _connect(path) as db:
        if 'takeovers' not in _tables(db):
            return
        for trigger, at in db.execute('SELECT trigger, at FROM takeovers'):
            yield Event(at, 'takeover', {'trigger': _short(trigger)}, trigger=trigger)


def gemini_session(path):
    row = json.loads(Path(path).read_text(encoding='utf-8'))
    at = _time(row.get('at'))
    if at is not None:
        error = row.get('last_error') if isinstance(row.get('last_error'), dict) else {}
        fields = {'file': Path(path).name, **pick(row, ('status', 'executor', 'model', 'turns'))}
        fields.update({'last_error.' + k: v for k, v in pick(error, ('code', 'http_status', 'finish_reason', 'tool')).items()})
        yield Event(at, 'session', fields)


def fallback_status(path):
    row = json.loads(Path(path).read_text(encoding='utf-8'))
    trigger = row.get('last_trigger_id') if isinstance(row.get('last_trigger_id'), str) else None
    for key, event in (('last_started_at', 'started'), ('last_finished_at', 'finished')):
        at = _time(row.get(key))
        if at is not None:
            fields = {'event': event, 'trigger': _short(trigger), **pick(row, ('state', 'last_error_code', 'last_error_type'))}
            yield Event(at, 'fallback', {k: v for k, v in fields.items() if v is not None}, trigger=trigger)


def sources(root, runtime, gateway_dir, companion_state):
    """(source name, path, reader) for every known diagnostic file, production runtime first."""
    rows = []
    for label, base in (('', runtime), ('root:', root)):
        state = Path(base) / 'state'
        rows += [
            (label + 'tool', state / 'tool_calls.jsonl', tool_calls),
            (label + 'turn', state / 'turn_events.jsonl', turn_events),
            (label + 'routing', state / 'task_model_routing.jsonl', routing),
            (label + 'lifecycle', state / 'message_lifecycle.jsonl', lifecycle),
        ]
    runtime_state, root_state = Path(runtime) / 'state', Path(root) / 'state'
    rows += [
        ('decision', runtime_state / 'decision_calls.jsonl',
         simple('decision', ('purpose', 'tier', 'model', 'status', 'ms', 'input_tokens', 'questions'))),
        ('scheduler', runtime_state / 'conversation_decisions.jsonl',
         simple('scheduler', ('phase', 'mode', 'gate', 'score', 'wait_seconds'))),
        ('dsh_judge', runtime_state / 'dsh_text_judge_timing.jsonl',
         simple('dsh_judge', ('result', 'elapsed_ms', 'http_status', 'finish_reason', 'last_phase'))),
        ('connection', runtime_state / 'official_connection_events.jsonl',
         simple('connection', ('online', 'error'))),
        ('memory', runtime_state / 'memory_usage.jsonl',
         simple('memory', ('tool', 'status', 'provider', 'outcome'))),
        ('file_send', runtime_state / 'file_send_errors.jsonl', simple('file_send', ('code', 'stage'))),
        ('fallback', runtime_state / 'fallback_status.json', fallback_status),
        ('takeover', root_state / 'provider_health.sqlite3', takeovers),
        ('gateway', Path(gateway_dir) / 'gateway_receipts.jsonl', gateway),
        ('companion', Path(companion_state) / 'qq_requests.sqlite3' if companion_state else None, companion),
    ]
    for path in sorted(root_state.glob('gemini_session*.json')) if root_state.is_dir() else ():
        rows.append(('session', path, gemini_session))
    return rows


def companion_state_dir(root):
    """The companion's state dir, from the same settings ``tools.bilibili_video`` uses."""
    from hakimi.tools.bilibili_video import companion_settings
    config, _ = companion_settings(root)
    try:
        return json.loads(Path(config).read_text(encoding='utf-8')).get('state_dir')
    except (OSError, ValueError, AttributeError):
        return None


# --- selection and output --------------------------------------------------------------------

def _zone(name):
    if not name:
        return None
    if name.upper() == 'UTC':
        return timezone.utc
    from zoneinfo import ZoneInfo
    return ZoneInfo(name)


def parse_at(value, zone=None):
    value = value.strip()
    try:
        return float(value)
    except ValueError:
        pass
    for pattern in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%dT%H:%M'):
        try:
            moment = datetime.strptime(value, pattern)
        except ValueError:
            continue
        return moment.replace(tzinfo=zone).timestamp() if zone else time.mktime(moment.timetuple())
    moment = datetime.fromisoformat(value)  # with an explicit offset
    if moment.tzinfo is None:
        return moment.replace(tzinfo=zone).timestamp() if zone else time.mktime(moment.timetuple())
    return moment.timestamp()


def parse_window(value):
    match = re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*', value)
    if not match:
        raise ValueError(f'bad window {value!r}; use e.g. 90s, 10m, 1h')
    return float(match.group(1)) * {'s': 1, 'm': 60, 'h': 3600, 'd': 86400, '': 60}[match.group(2)]


def stamp(at, zone=None):
    moment = datetime.fromtimestamp(at, zone) if zone else datetime.fromtimestamp(at)
    return moment.strftime('%Y-%m-%d %H:%M:%S.') + f'{moment.microsecond // 1000:03d}'


def collect(rows, notes, wanted=None):
    events, missing, present = [], [], set()
    for name, path, reader in rows:
        if wanted and not wanted(name):
            continue
        if path is None or not Path(path).exists():
            missing.append((name, path))
            continue
        present.add(name.split(':')[-1])
        try:
            found = list(reader(path))
        except (OSError, ValueError, sqlite3.Error) as exc:
            notes.append(f'skip {name}: {type(exc).__name__}')
            continue
        if name.startswith('root:'):
            for event in found:
                event['source'] = 'root:' + event['source']
        events.extend(found)
    # A log kept under either root or runtime is enough; note only sources found nowhere.
    notes.extend(f'skip {name}: {path or "location unknown"} not found'
                 for name, path in missing if name.split(':')[-1] not in present)
    return events


def select(events, *, lo=None, hi=None, trigger=None, notes=None):
    """Events in [lo, hi]; for a trigger, its own events plus what they link to and what ran alongside."""
    if trigger:
        own = [e for e in events if e.trigger and (e.trigger == trigger or len(trigger) >= 8 and e.trigger.startswith(trigger))]
        if not own:
            return []
        requests = set().union(*(e.requests for e in own))
        linked_companion = {e.companion for e in own if e.companion}
        lo = min(e['at'] for e in own) - 30
        hi = max(e['at'] for e in own) + 60
        kept, own_ids = [], {id(e) for e in own}
        for event in events:
            if id(event) in own_ids:
                kept.append(event)
            elif not lo <= event['at'] <= hi:
                continue
            elif event.trigger or event['source'].split(':')[-1] in _TRIGGER_SOURCES:
                continue  # another turn's own event
            elif event['source'] == 'gateway' and requests:
                if event.requests & requests:
                    kept.append(event)
            elif event['source'].startswith('companion') and linked_companion:
                if event.companion in linked_companion:
                    kept.append(event)
            else:
                kept.append(event)
        if notes is not None:
            notes.append(f'trigger window {lo:.0f}..{hi:.0f}; linked gateway requests {len(requests)}, '
                         f'companion requests {len(linked_companion)}')
        events = kept
    else:
        events = [e for e in events if lo <= e['at'] <= hi]
    return sorted(events, key=lambda e: (e['at'], e['source']))


def render(event, zone=None):
    fields = ' '.join(f'{key}={value}' for key, value in event['fields'].items())
    return f"{stamp(event['at'], zone)}  {event['source']:<18} {fields}".rstrip()


def main(argv=None):
    parser = argparse.ArgumentParser(prog='hakimi trace', description=__doc__.split('\n')[0])
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument('--at', help='local time "YYYY-MM-DD HH:MM[:SS]" (see --tz) or unix seconds')
    target.add_argument('--trigger', help='trigger_id (full, or a prefix of at least 8 characters)')
    parser.add_argument('--window', default='10m', help='half-width around --at: 90s, 10m, 1h (default 10m)')
    parser.add_argument('--tz', help='time zone for --at and the output, e.g. UTC (default: process local time)')
    parser.add_argument('--root', '--base', dest='root', help='deployment root (default: HAKIMI_ROOT)')
    parser.add_argument('--runtime', help='bot runtime dir (default: <root>/official_test_runtime)')
    parser.add_argument('--gateway', help='model gateway dir with gateway_receipts.jsonl')
    parser.add_argument('--companion-state', help='video companion state dir with qq_requests.sqlite3')
    parser.add_argument('--only', help='comma-separated sources to include (prefix match, e.g. companion)')
    parser.add_argument('--skip', help='comma-separated sources to leave out (e.g. scheduler,gateway)')
    parser.add_argument('--limit', type=int, default=500, help='at most this many lines (default 500)')
    parser.add_argument('--json', action='store_true', help='machine-readable output')
    args = parser.parse_args(argv)
    notes = []
    root = Path(args.root).resolve() if args.root else paths.root()
    if not args.root and not (root / 'state').is_dir() and (Path.cwd() / 'state').is_dir():
        root = Path.cwd().resolve()
        notes.append('HAKIMI_ROOT unset; using the current directory as root')
    runtime = Path(args.runtime).resolve() if args.runtime else (
        paths.runtime() if os.environ.get('HAKIMI_RUNTIME') else root / paths.RUNTIME_NAME)
    gateway_dir = Path(args.gateway) if args.gateway else paths.gateway_dir()
    companion_dir = args.companion_state or companion_state_dir(root)
    try:
        zone = _zone(args.tz)
    except Exception:
        parser.error(f'unknown time zone {args.tz!r}')
    only = [x.strip() for x in (args.only or '').split(',') if x.strip()]
    skip = [x.strip() for x in (args.skip or '').split(',') if x.strip()]

    def matches(name, tokens):
        bare = name.split(':')[-1]
        return any(bare.startswith(x) or name.startswith(x) for x in tokens)

    def wanted(name):  # a reader may emit several sources (companion -> companion.request/.call)
        return not matches(name, skip) and (not only or matches(name, only)
                                            or any(x.startswith(name.split(':')[-1]) for x in only))

    rows = sources(root, runtime, gateway_dir, companion_dir)
    events = [e for e in collect(rows, notes, wanted)
              if not matches(e['source'], skip) and (not only or matches(e['source'], only))]
    if args.trigger:
        selected = select(events, trigger=args.trigger, notes=notes)
        window = None
        if not selected:
            notes.append(f'no event carries trigger {args.trigger}')
    else:
        try:
            at, half = parse_at(args.at, zone), parse_window(args.window)
        except ValueError as exc:
            parser.error(str(exc))
        window = (at - half, at + half)
        selected = select(events, lo=window[0], hi=window[1])
    truncated = len(selected) > args.limit > 0
    if truncated:
        notes.append(f'{len(selected)} events; showing the first {args.limit} (raise --limit or narrow with --only)')
        selected = selected[:args.limit]
    zone_name = args.tz or time.strftime('%Z')
    if args.json:
        json.dump({'root': str(root), 'runtime': str(runtime), 'timezone': zone_name,
                   'window': [stamp(x, zone) for x in window] if window else None, 'notes': notes,
                   'events': [dict(at=e['at'], time=stamp(e['at'], zone), source=e['source'], **e['fields'],
                                   **({'trigger_id': e.trigger} if _short(e.trigger) else {}))
                              for e in selected]}, sys.stdout, ensure_ascii=False, indent=1)
        print()
    else:
        print(f'# hakimi trace  root={root}  runtime={runtime}  times in {zone_name}')
        if window:
            print(f'# window {stamp(window[0], zone)} .. {stamp(window[1], zone)}')
        for note in notes:
            print('# ' + note)
        for event in selected:
            print(render(event, zone))
        print(f'# {len(selected)} events')
    return 0 if selected else 1


if __name__ == '__main__':
    raise SystemExit(main())
