"""Conversation scheduler state: per-session GroupState, the Decision value and
the bounded on-disk checkpoint (save/restore) of the scheduler.
"""

import json
import math
import re
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from pathlib import Path


MAX_SESSIONS = 128
MAX_STATE_BYTES = 2 * 1024 * 1024
SESSION = re.compile(r"(?:group|private):[1-9][0-9]{0,19}\Z")


@dataclass
class GroupState:
    # Runtime messages never go into the scheduler checkpoint.
    pending: deque = field(default_factory=lambda: deque(maxlen=64))
    human_times: deque = field(default_factory=lambda: deque(maxlen=160))
    pending_since: float = 0.0
    at: float = 0.0
    calls: float = 0.0
    replies: float = 0.0
    skips: float = 0.0
    last_reply: float = 0.0
    last_offer: float = 0.0
    anchor: set = field(default_factory=set)
    source: set = field(default_factory=set)
    memory_source: set = field(default_factory=set)
    offered: set = field(default_factory=set)
    own_ids: deque = field(default_factory=lambda: deque(maxlen=12))
    reply_users: set = field(default_factory=set)
    # Replies within a warm dialogue and the post-mention listening window.
    cooldown_until: float = 0
    turns: float = 0
    turn_at: float = 0
    listen_round: float = 0
    listen_started: float = 0
    listen_due: float = 0
    listen_cutoff: float = 0
    listen_next_check: float = 0
    listen_review_started: bool = False
    reply_lane: str = ""
    listen_reply: str = ""
    listen_source_ids: list = field(default_factory=list)
    listen_trigger_id: str = ""
    listen_delivery_pending: bool = False
    window_messages: list = field(default_factory=list)
    window_collecting: bool = False
    context_high_water: float = 0.0
    first_reply_author: str = ""


@dataclass(frozen=True)
class Decision:
    mode: str
    ready: bool
    score: float
    wait: float
    relevance: float = 0.0
    activity: float = 0.0
    pressure: float = 0.0
    basis: str = "none"

    def metadata(self):
        return {"mode": self.mode, "score": round(self.score, 3),
                "relevance": round(self.relevance, 3), "activity": round(self.activity, 3),
                "pressure": round(self.pressure, 3), "basis": self.basis}


class SchedulerCheckpointMixin:
    """ConversationScheduler mixin: bounded, validated checkpoint persistence."""

    def save(self):
        if self.path is None or not self.healthy:
            return
        data = {"version": 1, "global_calls": self.global_calls, "global_at": self.global_at,
                "last_outcome": self.last_outcome, "completed_outcomes": list(self.completed_outcomes), "offer_sources": self.offer_sources, "groups": {key: {
                    **{name: getattr(state, name) for name in ("at", "calls", "replies", "skips", "last_reply", "last_offer", "turns", "turn_at", "listen_round", "listen_started", "listen_due", "context_high_water", "cooldown_until", "listen_cutoff", "listen_next_check")},
                    **{name: sorted(getattr(state, name)) for name in ("anchor", "source", "offered")},
                    "own_ids": list(state.own_ids), "reply_users": sorted(state.reply_users),
                    "listen_review_started": state.listen_review_started, "reply_lane": state.reply_lane,
                    "listen_source_ids": state.listen_source_ids, "listen_trigger_id": state.listen_trigger_id,
                    "first_reply_author": state.first_reply_author, "listen_reply": state.listen_reply,"memory_source":sorted(state.memory_source)} for key, state in self.groups.items()}}
        try:
            if self.path.is_symlink() or self.path.resolve() != self.path.absolute():
                raise ValueError("redirected scheduler checkpoint")
            raw = json.dumps(data, ensure_ascii=True, separators=(",", ":"))
            if len(raw) > MAX_STATE_BYTES:
                raise ValueError("scheduler checkpoint size")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_suffix(".tmp")
            if temp.is_symlink():
                raise ValueError("redirected temporary checkpoint")
            temp.write_text(raw, encoding="utf-8")
            from hakimi.core.runtime_io import atomic_replace
            atomic_replace(temp,self.path)
        except (OSError, ValueError):
            self.healthy = False

    def restore(self, base, now):
        self.path = Path(base) / "state" / "conversation_scheduler.json"
        try:
            if self.path.is_symlink() or self.path.resolve() != self.path.absolute():
                raise ValueError("redirected scheduler checkpoint")
            if not self.path.exists():
                return
            with self.path.open("rb") as stream:
                raw = stream.read(MAX_STATE_BYTES+1)
            if len(raw) > MAX_STATE_BYTES:
                raise ValueError("scheduler checkpoint size")
            data = json.loads(raw)
            if data.get("version") != 1 or not isinstance(data.get("groups"), dict) or len(data["groups"]) > MAX_SESSIONS:
                raise ValueError("invalid scheduler checkpoint")
            def number(value):
                if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1e12:
                    raise ValueError("invalid scheduler number")
                return float(value)
            global_at = number(data["global_at"])
            if global_at > now:
                raise ValueError("scheduler clock rollback")
            groups = OrderedDict()
            for session, row in data["groups"].items():
                state = GroupState()
                state.memory_source={node for node in row.get('memory_source',[])[:6]
                                     if isinstance(node,str) and re.fullmatch('[de][0-9a-f]{15}',node)}
                if not SESSION.fullmatch(session):
                    raise ValueError("invalid scheduler session")
                for name in ("at", "calls", "replies", "skips", "last_reply", "last_offer"):
                    setattr(state, name, number(row[name]))
                for name in ("turns", "turn_at", "listen_round", "listen_started", "listen_due", "context_high_water", "cooldown_until", "listen_cutoff", "listen_next_check"):
                    setattr(state, name, number(row.get(name, 0)))
                # A process restart cannot recover an in-flight DSH result; do not
                # charge another refinement for that same window.
                if row.get('listen_review_started'):
                    state.listen_round = state.listen_started = state.listen_due = state.listen_cutoff = state.listen_next_check = 0
                state.first_reply_author = str(row.get("first_reply_author", ""))
                state.window_collecting = bool(state.listen_round)
                state.listen_source_ids = [str(mid) for mid in row.get("listen_source_ids", [])[:12] if isinstance(mid, (str, int))]
                state.listen_trigger_id = str(row.get("listen_trigger_id", ""))[:128]
                state.reply_lane = str(row.get("reply_lane", ""))
                if state.reply_lane not in ("", "at1", "at2", "at3"):raise ValueError("invalid reply lane")
                state.listen_reply = row.get("listen_reply", "")
                if not isinstance(state.listen_reply, str) or len(state.listen_reply) > 600:
                    raise ValueError("invalid listening reply excerpt")
                if state.listen_started and now-state.listen_started > 600:
                    state.listen_round = state.listen_started = state.listen_due = 0
                if max(state.at, state.last_reply, state.last_offer) > now:
                    raise ValueError("scheduler clock rollback")
                for name in ("anchor", "source", "offered"):
                    tokens = row[name]
                    if not isinstance(tokens, list) or len(tokens) > 768 or any(not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{16}", token) for token in tokens):
                        raise ValueError("invalid topic features")
                    setattr(state, name, set(tokens))
                ids = row["own_ids"]
                if not isinstance(ids, list) or len(ids) > 12 or any(not isinstance(mid, str) or not re.fullmatch(r"-?[0-9]{1,20}", mid) for mid in ids):
                    raise ValueError("invalid own message identifiers")
                state.own_ids = deque(ids, maxlen=12)
                users = row.get("reply_users", [])
                if not isinstance(users, list) or len(users)>4 or any(not isinstance(uid,str) or not re.fullmatch(r"[0-9a-f]{16}", uid) for uid in users):
                    raise ValueError("invalid reply audience")
                state.reply_users = set(users)
                groups[session] = state
            self.groups = groups
            self.global_calls, self.global_at = number(data["global_calls"]), global_at
            self.last_outcome = str(data.get("last_outcome", ""))[:100]
            self.completed_outcomes = deque(data.get("completed_outcomes", [])[-128:], maxlen=128)
            sources = data.get("offer_sources", {})
            if not isinstance(sources, dict) or len(sources) > 32:
                raise ValueError("invalid offered topic sources")
            checked = OrderedDict()
            for trigger, row in sources.items():
                if (not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", trigger)
                        or not isinstance(row, dict) or not SESSION.fullmatch(str(row.get("session", "")))
                        or not isinstance(row.get("features"), list) or len(row["features"]) > 128
                        or any(not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{16}", token) for token in row["features"])):
                    raise ValueError("invalid offered topic source")
                checked[trigger] = row
                users = row.get("participants", [])
                if not isinstance(users, list) or len(users)>4 or any(not isinstance(uid,str) or not re.fullmatch(r"[0-9a-f]{16}", uid) for uid in users):
                    raise ValueError("invalid offered audience")
            self.offer_sources = checked
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
            self.healthy = False
