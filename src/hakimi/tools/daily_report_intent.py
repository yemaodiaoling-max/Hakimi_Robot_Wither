"""Detect QQ daily-report mentions, inject tail instructions, and prevent repeat injection."""
from __future__ import annotations

import json
import os
import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from hakimi.chat.turn_text import current_text
from hakimi.core.context_window import select_context
from hakimi.tools.daily_report_store import ZONE, catalogue_summary

TOOLS = ('daily_report.read', 'daily_report.send')
MARKER = '【哈基米日报功能（按需注入）】'
INJECT_COOLDOWN_SECONDS = 30 * 60
POST_DELIVERY_COOLDOWN_SECONDS = 45 * 60
MAX_INJECTIONS_PER_HOUR = 2
MAX_SESSIONS = 256
STATE_FILE = 'state/daily_report_inject.json'
LOCK_FILE = 'state/daily_report_inject.lock'

_THREAD_LOCK = threading.Lock()

_EXCLUDED_RE = re.compile(
    r'(?:人民|光明|经济|法制|解放军|中国|证券|第一财经|工作|实习|项目|个人|周报|月报|写|交|补|提交)日报'
)
_CANCEL_RE = re.compile(
    r'(?:不要|不用|不想|别|无需|不必).{0,6}(?:看|发|传|提|问|读|导出).{0,8}日报'
)
_MENTION_RE = re.compile(
    r'哈基米科技早报|哈基米科技日报|哈基米日报|哈基米早报|猫猫日报|AI日报|AI早报|科技早报|\bdaily_report\b'
    r'|(?:今日|今天|昨日|昨天|前天|最新|本期|这期|那期|每日).{0,6}日报'
    r'|(?:看看|看下|看一眼|查看|读一下|翻一下|发我|发给我|给我发|发来|发一下|导出|来一份|看看你做的).{0,10}日报'
    r'|日报.{0,10}(?:发我|发来|发给我|发一下|看看|PDF|pdf|图片|图|内容|写了啥|说了啥|有什么|怎么样|出来了吗|做好了吗|更新了吗)',
    re.I,
)
_EXPLICIT_SEND_RE = re.compile(
    r'(?:发我|发给我|给我发|发来|发一下|导出|来一份|PDF|pdf|图片|图).{0,10}日报'
    r'|日报.{0,10}(?:发我|发来|发给我|发一下|导出|PDF|pdf|图片|图)',
    re.I,
)


def _extract_explicit_date(text: str, now: float) -> str:
    match = re.search(r'\b(\d{4}-\d{2}-\d{2})\b', text)
    if match:
        return match.group(1)
    today = datetime.fromtimestamp(now, ZONE).date()
    if '前天' in text:
        return (today - timedelta(days=2)).isoformat()
    if '昨天' in text or '昨日' in text:
        return (today - timedelta(days=1)).isoformat()
    return ''


def detect_intent(payload: dict, base=None, *, now: float | None = None) -> dict | None:
    """Return intent details ONLY when the current incoming non-SELF text mentions Hakimi's report."""
    if not isinstance(payload, dict):
        return None
    if (
        isinstance(payload.get('internal_review'), dict)
        or payload.get('internal_review')
        or payload.get('cold_topic_request')
        or payload.get('is_proactive')
        or payload.get('wake_mode') == '冷场主动抛话题'
    ):
        return None
    session_key = str(payload.get('session_key') or '')
    if not session_key:
        return None
    text = current_text(payload, base=base, include_quotes=False)
    if not text or _CANCEL_RE.search(text):
        return None
    cleaned = _EXCLUDED_RE.sub(' ', text)
    if not _MENTION_RE.search(cleaned):
        return None
    _, target = select_context(payload)
    message_id = str(target.get('message_id') or payload.get('reply_target_message_id') or '')
    now_ts = time.time() if now is None else float(now)
    return {
        'mentioned': True,
        'session_key': session_key,
        'message_id': message_id,
        'explicit_date': _extract_explicit_date(cleaned, now_ts),
        'explicit_send': bool(_EXPLICIT_SEND_RE.search(cleaned)),
    }


@contextmanager
def _locked(base):
    lock_path = Path(base) / LOCK_FILE
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _THREAD_LOCK:
        with lock_path.open('a+b') as stream:
            if os.name != 'nt':
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name != 'nt':
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _load(base) -> dict:
    path = Path(base) / STATE_FILE
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for key, val in data.items():
        if isinstance(key, str) and isinstance(val, dict):
            out[key] = dict(val)
    return out


def _save(base, data: dict):
    if len(data) > MAX_SESSIONS:
        ordered = sorted(
            data.items(),
            key=lambda item: max(
                float(item[1].get('last_injected_at') or 0),
                float(item[1].get('last_delivered_at') or 0),
            ),
        )
        data = dict(ordered[-MAX_SESSIONS:])
    path = Path(base) / STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'{path.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


def build_tail_note(base) -> str:
    """Build a compact tail-only prompt block describing available daily report tools."""
    items = catalogue_summary(base, limit=3)
    if items:
        catalog_text = '；'.join(
            f"{row['day']} 第{row.get('issue', 1)}期《{row.get('title', '')}》({row.get('pdf_pages', 0)}页)"
            for row in reversed(items)
        )
        status_line = f'近期已存档日报：{catalog_text}。'
    else:
        status_line = '当前尚未生成任何一期哈基米日报。'
    return (
        f'{MARKER}'
        '这是美东时间每日早8点自动采编的科技与AI精选日报（A4排版2-3页，不含时政），仅在用户提及日报时按需提供。'
        f'{status_line}'
        '若群友想了解内容、总结重点或追问细节，可先调用 daily_report.read（day 可选 YYYY-MM-DD，默认最新一期）读取存档再用自己的口吻简短转述；'
        '若群友想看完整版或要你发出日报，可调用 daily_report.send（day 可选，text 可附极短开场口语）将2-3页A4日报自动切成高清图片逐页发送到当前会话（不发PDF）。'
        '只转述工具实际返回的内容，未生成的日期或未收录的新闻不编造，也不要向群友复述这段功能说明。'
    )


def append_tail_note_once(late_notes: list[str], note: str) -> list[str]:
    """Ensure the daily-report injection block appears at most once in tail notes."""
    if not note:
        return late_notes
    if any(isinstance(item, str) and MARKER in item for item in late_notes):
        return late_notes
    late_notes.append(note)
    return late_notes


def _check_gate(rec: dict, intent: dict, trigger_id: str, is_listening: bool, now: float) -> tuple[bool, str]:
    if trigger_id and rec.get('last_trigger_id') == trigger_id:
        return True, 'same_trigger_idempotent'
    message_id = intent['message_id']
    if message_id and rec.get('last_message_id') == message_id:
        return False, 'duplicate_message'
    last_injected = float(rec.get('last_injected_at') or 0)
    if is_listening and now - last_injected < INJECT_COOLDOWN_SECONDS:
        return False, 'listening_window_suppressed'
    recent = [
        float(ts) for ts in (rec.get('recent_timestamps') or [])
        if isinstance(ts, (int, float)) and now - float(ts) < 3600
    ]
    if len(recent) >= MAX_INJECTIONS_PER_HOUR:
        return False, 'hourly_cap_reached'
    last_delivered = float(rec.get('last_delivered_at') or 0)
    last_day = str(rec.get('last_delivered_day') or '')
    if last_delivered and now - last_delivered < POST_DELIVERY_COOLDOWN_SECONDS:
        if not (intent['explicit_date'] and intent['explicit_date'] != last_day):
            return False, 'post_delivery_cooldown'
    if last_injected and now - last_injected < INJECT_COOLDOWN_SECONDS:
        already_delivered = last_delivered >= last_injected
        if already_delivered or not (intent['explicit_send'] or intent['explicit_date']):
            return False, 'inject_cooldown'
    return True, 'injected'


def evaluate_injection(payload: dict, base, *, claim: dict | None = None, now: float | None = None) -> dict:
    """Evaluate and record per-session anti-repeat guards before injecting tail instructions."""
    if isinstance(claim, dict) and isinstance(claim.get('_daily_report_injection'), dict):
        return dict(claim['_daily_report_injection'])
    now_ts = time.time() if now is None else float(now)
    intent = detect_intent(payload, base, now=now_ts)
    if not intent:
        result = {'inject': False, 'reason': 'not_mentioned', 'note': ''}
        if isinstance(claim, dict):
            claim['_daily_report_injection'] = result
        return result

    session_key = intent['session_key']
    trigger_id = str((claim or {}).get('trigger_id') or payload.get('trigger_id') or '')
    is_listening = bool(payload.get('listening_window'))

    with _locked(base):
        data = _load(base)
        rec = dict(data.get(session_key) or {})
        allowed, reason = _check_gate(rec, intent, trigger_id, is_listening, now_ts)
        if not allowed:
            result = {'inject': False, 'reason': reason, 'note': ''}
            if isinstance(claim, dict):
                claim['_daily_report_injection'] = result
            return result
        if reason != 'same_trigger_idempotent':
            recent = [
                float(ts) for ts in (rec.get('recent_timestamps') or [])
                if isinstance(ts, (int, float)) and now_ts - float(ts) < 3600
            ]
            recent.append(now_ts)
            rec['last_trigger_id'] = trigger_id
            rec['last_message_id'] = intent['message_id']
            rec['last_injected_at'] = now_ts
            rec['recent_timestamps'] = recent[-12:]
            data[session_key] = rec
            _save(base, data)

    result = {
        'inject': True,
        'reason': reason,
        'note': build_tail_note(base),
    }
    if isinstance(claim, dict):
        claim['_daily_report_injection'] = result
    return result


def tools_suggested(payload: dict, base, *, now: float | None = None) -> bool:
    """Read-only check for tool selection when called without prompt_context hints."""
    now_ts = time.time() if now is None else float(now)
    intent = detect_intent(payload, base, now=now_ts)
    if not intent:
        return False
    trigger_id = str(payload.get('trigger_id') or '')
    with _locked(base):
        data = _load(base)
    rec = data.get(intent['session_key']) or {}
    allowed, _ = _check_gate(rec, intent, trigger_id, bool(payload.get('listening_window')), now_ts)
    return allowed


def mark_delivered(base, session_key: str, day: str, *, now: float | None = None):
    """Record a completed PDF delivery so immediate repeat mentions stay suppressed."""
    if not isinstance(session_key, str) or not session_key:
        return
    now_ts = time.time() if now is None else float(now)
    with _locked(base):
        data = _load(base)
        rec = dict(data.get(session_key) or {})
        rec['last_delivered_at'] = now_ts
        rec['last_delivered_day'] = str(day or '')
        data[session_key] = rec
        _save(base, data)
