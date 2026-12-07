"""Cross-process, single-owner generation turns and idempotent reply commits.

The primary provider is Gemini; dsh can claim after a reported failure, a
confirmed stall, or an absolute ceiling. Silence never implies quota exhaustion.
No model invocation or network access occurs here.

This module keeps the checkpoint store (lock, read/save, recovery), the bounded
turn-event audit log and primary timing. The rest of TurnCoordinator lives in
mixins: turn_publishing (admission), turn_claims (primary/fallback ownership),
turn_owner_activity (token-checked owner updates), turn_commit (outbox commit
and completion) and turn_quotas (reply quotas). Reply-source helpers are in
turn_sources and shared constants in turn_schema; all are re-exported here.
"""

from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid
from hakimi.chat.group_reply_quota import (GROUP_REPLY_HISTORY, GROUP_HOURLY_LIMIT_REASON,
                               GroupReplyQuota, is_group_session)
from hakimi.chat.reply_format import MAX_REPLY_SEGMENTS, MAX_SEGMENT_CHARS
from hakimi.chat import user_reply_quota
from hakimi.core.runtime_io import read_json_cached, atomic_replace
from hakimi.models.provider_health import ProviderHealth, availability

# Split-out parts of the coordinator. Moved names are re-exported (and some imports
# above are kept unused) so existing `turn_coordinator.<name>` references still work.
from hakimi.bridge.turn_schema import (INTERNAL_REVIEW_TTL_SECONDS, _AUDIT_OUTCOMES,  # noqa: F401 (re-exported)
                                       _AUDIT_WAKE_MODES, _AUDIT_TAKEOVERS, CoordinatorError)
from hakimi.bridge.turn_sources import (_reply_sources, _followup_author, _is_followup,  # noqa: F401 (re-exported)
                                        undispatched, author_of, _same_author_merge)
from hakimi.bridge.turn_publishing import TurnPublishingMixin
from hakimi.bridge.turn_claims import TurnClaimsMixin
from hakimi.bridge.turn_owner_activity import TurnOwnerActivityMixin
from hakimi.bridge.turn_commit import TurnCommitMixin
from hakimi.bridge.turn_quotas import TurnQuotaMixin

# Tests patch MAX_TURN_EVENTS* and atomic_replace on this module, so the audit-log
# and checkpoint code that reads them stays here.
MAX_TURN_EVENTS = 1000
MAX_TURN_EVENTS_BYTES = 512 * 1024
MAX_TURN_EVENT_BYTES = 2048

if os.name == "nt":
    import msvcrt
else:
    import fcntl


class TurnCoordinator(TurnPublishingMixin, TurnClaimsMixin, TurnOwnerActivityMixin,
                      TurnCommitMixin, TurnQuotaMixin):
    def __init__(self, base_dir, *, grace_seconds=90, primary_timeout_seconds=180,
                 fallback_timeout_seconds=120, ttl_seconds=600, clock=time.time,
                 confirmation_seconds=30, primary_max_seconds=420,
                 lock_timeout_seconds=10):
        self.base_dir = Path(base_dir).resolve()
        self.state_dir = self.base_dir / "state"
        from hakimi.chat.turn_lanes import lane_id
        self.lane_id = lane_id()
        self.root_state_path = self.state_dir / "turn_state.json"
        self.state_path = self.root_state_path if not self.lane_id else self.state_dir / 'turn_lanes' / (self.lane_id+'.json')
        self.lock_path = self.state_dir / "turn_state.lock"
        self.outbox_path = self.state_dir / "outbox.jsonl"
        self.events_path = self.state_dir / "turn_events.jsonl"
        self.clock = clock
        self.grace_seconds = self._positive(grace_seconds)
        self.primary_timeout_seconds = self._positive(primary_timeout_seconds)
        self.confirmation_seconds = self._positive(confirmation_seconds)
        self.primary_max_seconds = self._positive(primary_max_seconds)
        self.fallback_timeout_seconds = self._positive(fallback_timeout_seconds)
        self.ttl_seconds = self._positive(ttl_seconds)
        self.lock_timeout_seconds = self._positive(lock_timeout_seconds)
        self.group_quota = GroupReplyQuota(clock=self.clock)

    @staticmethod
    def lane_ids():
        from hakimi.chat.turn_lanes import LANES
        return LANES

    def for_lane(self, lane):
        from copy import copy
        if lane not in self.lane_ids():raise ValueError('unknown reply lane')
        result = copy(self)
        result.lane_id = lane
        result.state_path = result.root_state_path if not lane else result.state_dir/'turn_lanes'/(lane+'.json')
        return result

    def snapshots(self):
        return [self.for_lane(lane).snapshot() for lane in self.lane_ids()]

    def any_lane_active(self):
        from hakimi.chat.turn_lanes import ACTIVE
        return any(state.get('status') in ACTIVE for state in self.snapshots())

    def author_turn(self, session, author):
        """Whether this author's latest turn in the session is still open or only just replied."""
        from hakimi.chat.turn_lanes import ACTIVE
        busy, replied_at = None, None
        for lane in self.lane_ids():
            state = self.for_lane(lane).snapshot()
            payload = state.get('payload') if isinstance(state.get('payload'), dict) else {}
            if payload.get('session_key') != session or author_of(payload) != str(author):
                continue
            if state.get('status') in ACTIVE and not state.get('reply_id'):
                busy = {'trigger_id': state.get('trigger_id'), 'conversation_lane': lane,
                        'undispatched': undispatched(state)}
            elif state.get('reply_id'):
                at = state.get('reply_committed_at') or state.get('completed_at')
                if isinstance(at, (int, float)):
                    replied_at = max(replied_at or 0, at)
        return {'busy': busy, 'replied_at': replied_at}

    def was_superseded(self, trigger_id):
        if not trigger_id:
            return False
        hint = self._poll_hint()
        if hint.get('trigger_id') == trigger_id:
            return hint.get('outcome') == 'superseded'
        if any(row.get('trigger_id') == trigger_id and row.get('outcome') == 'superseded'
               for row in hint.get('pending_turn_events', [])):
            return True
        from hakimi.core.jsonio import tail_jsonl
        from hakimi.core.runtime_io import read_derived_cached
        rows = read_derived_cached(self.events_path, lambda p: tail_jsonl(p, count=1000, max_bytes=524288),
                                   'superseded-turns')
        return any(r.get('trigger_id') == trigger_id and r.get('outcome') == 'superseded' for r in rows)

    @staticmethod
    def _positive(value):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ValueError("coordinator durations must be finite positive numbers")
        return float(value)

    @contextmanager
    def _locked(self):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+b") as stream:
            if self.lock_path.stat().st_size == 0:
                stream.write(b"0")
                stream.flush()
            started = time.monotonic()
            while True:
                try:
                    stream.seek(0)
                    if os.name == "nt":
                        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except (OSError, BlockingIOError):
                    if time.monotonic() - started >= self.lock_timeout_seconds:
                        raise CoordinatorError("turn lock busy; retry without submitting an uncoordinated reply")
                    time.sleep(0.02)
            try:
                yield
            finally:
                stream.seek(0)
                if os.name == "nt":
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

    def _read(self):
        if not self.state_path.exists():
            state = {"version": 1, "status": "idle", "recent_trigger_ids": []}
            if self.lane_id and self.root_state_path.exists():
                root = json.loads(self.root_state_path.read_text(encoding='utf-8'))
                for key in (GROUP_REPLY_HISTORY, user_reply_quota.HISTORY_KEY, 'recent_trigger_ids'):
                    if key in root:state[key] = root[key]
            return state
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(state, dict) or state.get("version") != 1:
                raise ValueError("unsupported state")
            if state.get("status") not in {"idle", "queued", "primary_active", "fallback_active", "completed"}:
                raise ValueError("unknown turn state")
            if self.lane_id and self.root_state_path.exists():
                root = json.loads(self.root_state_path.read_text(encoding='utf-8'))
                for key in (GROUP_REPLY_HISTORY, user_reply_quota.HISTORY_KEY, 'recent_trigger_ids'):
                    if key in root:state[key] = root[key]
            return state
        except (OSError, ValueError, TypeError) as exc:
            raise CoordinatorError("turn checkpoint unreadable; manual review required") from exc

    def _save(self, state, *, share=True):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        if self.lane_id and share:
            root = self.for_lane('')
            shared = root._read()
            for key in (GROUP_REPLY_HISTORY, user_reply_quota.HISTORY_KEY, 'recent_trigger_ids'):
                if key in state:shared[key] = state[key]
            root._save(shared)
        temporary = self.state_path.with_suffix(".json.tmp")
        with temporary.open("w", encoding="utf-8", newline="\n") as stream:
            json.dump(state, stream, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        atomic_replace(temporary,self.state_path)

    def _read_turn_events_bounded(self):
        """Read only the bounded tail used for first-run quota migration."""
        try:
            with self.events_path.open("rb") as stream:
                stream.seek(0, 2)
                end = stream.tell()
                start = max(0, end - MAX_TURN_EVENTS_BYTES)
                boundary = True
                if start:
                    stream.seek(start - 1)
                    boundary = stream.read(1) == b"\n"
                stream.seek(start)
                raw = stream.read(end - start)
        except FileNotFoundError:
            return []
        if not boundary:
            raw = raw.partition(b"\n")[2]
        if raw and not raw.endswith(b"\n"):
            raw = raw.rpartition(b"\n")[0]
        records = []
        for line in raw.splitlines()[-MAX_TURN_EVENTS:]:
            if len(line) > MAX_TURN_EVENT_BYTES:
                continue
            try:
                event = json.loads(line)
                if isinstance(event, dict):
                    records.append(event)
            except (ValueError, UnicodeError):
                continue
        return records

    @staticmethod
    def _record_bytes(record):
        return (json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")

    @staticmethod
    def _safe_epoch(value):
        try:
            return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None
        except (ValueError, OverflowError):
            return None

    @classmethod
    def _audit_record(cls, record):
        """Rebuild from a fixed schema; never copy free text, tokens or replies."""
        trigger = str(record.get("trigger_id", ""))
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", trigger):
            trigger = "hashed_" + hashlib.sha256(trigger.encode("utf-8")).hexdigest()
        session = record.get("session_key")
        reason = record.get("takeover_reason")
        if reason is not None and (not isinstance(reason, str) or reason not in _AUDIT_TAKEOVERS):
            reason = "reported:other" if isinstance(reason, str) and reason.startswith("reported:") else "other"
        wake_mode, outcome = record.get("wake_mode"), record.get("outcome")
        return {
            "version": 1, "trigger_id": trigger,
            "session_key": session if isinstance(session, str) and re.fullmatch(r"(?:group|private):[1-9][0-9]{0,19}", session) else "",
            "wake_mode": wake_mode if isinstance(wake_mode, str) and wake_mode in _AUDIT_WAKE_MODES else "other",
            "provider": record.get("provider") if record.get("provider") in ("gemini", "dsh") else None,
            "outcome": outcome if isinstance(outcome, str) and outcome in _AUDIT_OUTCOMES else "other",
            "created_at": cls._safe_epoch(record.get("created_at")),
            "claimed_at": cls._safe_epoch(record.get("claimed_at")),
            "completed_at": cls._safe_epoch(record.get("completed_at")),
            "takeover_reason": reason,
        }

    @classmethod
    def _bounded_events(cls, records):
        retained, seen, size = [], set(), 0
        for record in reversed(records):
            if not isinstance(record, dict):
                continue
            event = cls._audit_record(record)
            raw_size = len(cls._record_bytes(event))
            if event["trigger_id"] in seen or raw_size > MAX_TURN_EVENT_BYTES:
                continue
            if len(retained) >= MAX_TURN_EVENTS or size + raw_size > MAX_TURN_EVENTS_BYTES:
                break
            retained.append(event)
            seen.add(event["trigger_id"])
            size += raw_size
        return list(reversed(retained))

    def _queue_turn_event(self, state):
        if state.get("audit_event_recorded"):
            return False
        payload = state.get("payload", {})
        event = self._audit_record({**{key: state.get(key) for key in
            ("trigger_id", "provider", "outcome", "created_at", "claimed_at", "completed_at", "takeover_reason")},
            "session_key": payload.get("session_key"), "wake_mode": payload.get("wake_mode")})
        pending = state.get("pending_turn_events", [])
        pending = [item for item in pending if isinstance(item, dict)] if isinstance(pending, list) else []
        if any(item.get("trigger_id") == event["trigger_id"] for item in pending):
            return False
        state["pending_turn_events"] = self._bounded_events(pending + [event])
        return True

    def _write_turn_events(self, pending):
        """Atomic bounded rotation, called only while the coordinator lock is held."""
        if self.events_path.resolve() != self.events_path.absolute() or self.events_path.is_symlink():
            raise OSError("redirected audit path")
        try:
            with self.events_path.open("rb") as stream:
                stream.seek(0, 2)
                end = stream.tell()
                start = max(0, end - MAX_TURN_EVENTS_BYTES)
                boundary = True
                if start:
                    stream.seek(start - 1)
                    boundary = stream.read(1) == b"\n"
                stream.seek(start)
                raw = stream.read(end - start)
        except FileNotFoundError:
            raw, boundary = b"", True
        if not boundary:
            raw = raw.partition(b"\n")[2]
        if raw and not raw.endswith(b"\n"):
            raw = raw.rpartition(b"\n")[0]
        existing = []
        for line in raw.splitlines()[-MAX_TURN_EVENTS:]:
            if len(line) > MAX_TURN_EVENT_BYTES:
                continue
            try:
                event = json.loads(line)
                if isinstance(event, dict):
                    existing.append(event)
            except (ValueError, UnicodeError):
                continue
        seen = {event.get("trigger_id") for event in existing if isinstance(event.get("trigger_id"), str)}
        events = self._bounded_events(existing + [event for event in pending if event["trigger_id"] not in seen])
        temporary = self.events_path.with_suffix(".jsonl.tmp")
        with temporary.open("wb") as stream:
            for event in events:
                stream.write(self._record_bytes(event))
            stream.flush()
            os.fsync(stream.fileno())
        atomic_replace(temporary,self.events_path)

    def _flush_turn_events(self, state, *, share=True):
        pending = state.get("pending_turn_events", [])
        if not pending:
            return
        try:
            self._write_turn_events(pending)
            state["pending_turn_events"] = []
            if state.get("status") == "completed":
                state["audit_event_recorded"] = True
            self._save(state, share=share)
        except Exception:
            # The completed state already durably contains pending metadata.
            # Retry after restart / before the next publish; never retry a reply.
            pass

    def _load_ready(self):
        state = self._read()
        self._ensure_group_history(state)
        self._ensure_user_history(state)
        self._reconcile(state)
        if state["status"] in {"queued", "primary_active", "fallback_active"}:
            now = self.clock()
            if now >= state["expires_at"]:
                self._finish(state, "replied" if state.get("reply_id") else "expired")
            elif state.get("reply_id") and now >= state["deadline"]:
                self._finish(state, "replied")
            elif state["status"] == "fallback_active" and now >= state["deadline"]:
                self._finish(state, "fallback_timeout")
        try:
            if state.get("status") == "completed" and self._queue_turn_event(state):
                self._save(state)
        except Exception:
            pass
        self._flush_turn_events(state)
        return state

    def snapshot(self):
        hint = self._poll_hint()
        if not self._needs_recovery(hint):
            # Observation only. All ownership/commit methods still lock and reread.
            return deepcopy(hint)
        with self._locked():
            return self._load_ready()

    def _poll_hint(self):
        try:
            hint = read_json_cached(self.state_path,
                {"version": 1, "status": "idle", "recent_trigger_ids": []}, readonly=True)
            if (not isinstance(hint, dict) or hint.get("version") != 1
                    or hint.get("status") not in {"idle", "queued", "primary_active", "fallback_active", "completed"}):
                raise ValueError('invalid state')
            return hint
        except (OSError, ValueError, TypeError) as exc:
            raise CoordinatorError('turn checkpoint unreadable; manual review required') from exc

    def _needs_recovery(self, state):
        if state.get('reply_intent') or state.get('pending_turn_events'):
            return True
        if user_reply_quota.HISTORY_KEY not in state:
            return self.state_path.exists()
        if GROUP_REPLY_HISTORY not in state:
            # A missing file is a fresh lane, not an old checkpoint to upgrade.
            return self.state_path.exists()
        if self.group_quota.needs_prune(state.get(GROUP_REPLY_HISTORY), self.clock()):
            return True
        if state['status'] == 'completed' and not state.get('audit_event_recorded'):
            return True
        if state['status'] in {'queued', 'primary_active', 'fallback_active'}:
            now = self.clock()
            return now >= state.get('expires_at', 0) or (
                (state['status'] == 'fallback_active' or state.get('reply_id')) and now >= state.get('deadline', 0))
        return False

    def _primary_timing(self):
        """Learn only successful primary latency metadata; never inspect chat text.

        Store the result in the turn so differently configured CLI processes use
        the same deadlines. Recent slow successes widen patience, never shorten it.
        """
        samples, waits = [], []
        try:
            with self.events_path.open("rb") as stream:
                stream.seek(0, 2)
                start = max(0, stream.tell() - MAX_TURN_EVENTS_BYTES)
                stream.seek(start)
                raw = stream.read(MAX_TURN_EVENTS_BYTES)
            if start:
                raw = raw.partition(b"\n")[2]
            for line in raw.splitlines()[-100:]:
                if len(line) > MAX_TURN_EVENT_BYTES:
                    continue
                try:
                    event = json.loads(line)
                    if (not isinstance(event, dict) or event.get("provider") != "gemini"
                            or event.get("outcome") not in {"replied", "no_reply"}):
                        continue
                    created, claimed, completed = (self._safe_epoch(event.get(key))
                        for key in ("created_at", "claimed_at", "completed_at"))
                    if (None in (created, claimed, completed) or not created <= claimed <= completed <= self.clock()
                            or self.clock() - completed > 86400):
                        continue
                    if 0 < completed - claimed <= 600:
                        samples.append(completed - claimed)
                    if 0 <= claimed - created <= 600:
                        waits.append(claimed - created)
                except (ValueError, TypeError):
                    continue
        except OSError:
            pass
        def p90(values):
            values = sorted(values[-30:])
            return values[math.ceil(len(values) * .9) - 1] if len(values) >= 3 else 0
        # Whole-turn latency includes tool execution, so it must not turn into
        # several minutes of patience for an entirely inactive request.
        latency, queue_wait = p90(samples), p90(waits)
        idle = min(110, max(min(self.primary_timeout_seconds, 80), latency * .5 + 15 if latency else 0))
        grace = min(60, max(min(self.grace_seconds, 40), queue_wait * .3 + 10 if queue_wait else 0))
        health = availability(self.base_dir,self.clock)
        confirmation = min(self.confirmation_seconds, 10)
        hard = max(idle + confirmation, self.primary_max_seconds)
        if health["fast"] and health.get("mode","auto")!="gemini":
            grace = max(3,min(8,grace*.06))
            idle = max(10,min(18,idle*.07))
            confirmation = max(1,min(3,confirmation*.07))
        return {"idle_seconds": idle, "grace_seconds": grace,
                "confirmation_seconds": confirmation,"hard_seconds":hard,
                "fast_fallback":health["fast"],"availability_epoch":health["epoch"]}

