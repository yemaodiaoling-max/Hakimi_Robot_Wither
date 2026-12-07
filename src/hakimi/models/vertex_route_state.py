"""On-disk state of the Vertex route: state paths, the budget status cache and the primary gate."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time

from hakimi import paths
from hakimi.models.vertex_budget_schema import SCHEMA_VERSION

ROUTE_STATE = "vertex_route.json"
BUDGET_STATE = "vertex_budget_status.json"
GATE_STATE = "vertex_primary_gate.json"
SESSION_DIRECTORY = "gemini_vertex_sessions_v1"


def root_for(base=None):
    """Project root.  A runtime base stores state one directory above."""
    path = Path(base) if base is not None else paths.base()
    path = path.resolve()
    return path.parent if path.name == "official_test_runtime" else path


def _state_path(base, name):
    return root_for(base) / "state" / name


def _now_iso(now):
    return datetime.fromtimestamp(float(now), timezone.utc).isoformat(
        timespec="seconds").replace("+00:00", "Z")


def atomic_json(path, value):
    """Atomic write; fixed caller schemas contain no key, prompt or chat."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp." + str(os.getpid()))
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, ensure_ascii=False, separators=(",", ":"),
                  allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def write_budget_status(route, status, *, now=None):
    if not route.enabled:
        return None
    path = _state_path(route.base, BUDGET_STATE)
    atomic_json(path, status)
    return path


def _read_json(path, default=None):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else default
    except (OSError, ValueError, TypeError):
        return default


def _health(route):
    from hakimi.models.provider_health import ProviderHealth
    return ProviderHealth(route.base)


def apply_primary_gate(route, reason, now=None):
    """Pause primary once per state change, recording any prior user pause."""
    if not route.enabled:
        return None
    now = time.time() if now is None else float(now)
    path = _state_path(route.base, GATE_STATE)
    current = _read_json(path, {})
    if current.get("active") and current.get("reason") == reason and current.get("health_known"):
        # Repeated checks must not write provider health again.
        return current
    try:
        health = _health(route)
        before = health.snapshot()
        health_known = True
    except Exception:
        health = None
        health_known = False
        before = {"primary_paused": False, "user_paused": False, "mode": "unknown",
                  "signal": "unavailable", "epoch": None}
    if current.get("active"):
        after = before
        changed = False
        if health_known:
            try:
                changed = health.set_primary_gate(True, reason, owner="vertex_route",
                                                  now=now)
                after = health.snapshot()
            except Exception:
                health_known = False
        if current.get("reason") == reason and not changed and health_known:
            return current
        current.update(reason=reason, updated_at=now, health_known=health_known,
                       health_epoch=after.get("epoch") if health_known else None,
                       health_signal=after.get("signal") if health_known else None)
        if not health_known:
            current["paused_by_this_feature"] = False
        atomic_json(path, current)
        return current
    previous_user_pause = bool(before.get("user_paused", before.get("primary_paused")))
    gate = {
        "schema_version": SCHEMA_VERSION,
        "active": True,
        "applied_by": "vertex_route",
        "reason": reason,
        "at": now,
        "as_of": _now_iso(now),
        "previous_primary_paused": bool(before.get("primary_paused")),
        "previous_user_pause": previous_user_pause,
        "previous_mode": before.get("mode"),
        "previous_signal": before.get("signal"),
        "previous_epoch": before.get("epoch"),
        "previous_fast": bool(before.get("fast")),
        "previous_streak": before.get("streak", 0),
        "paused_by_this_feature": health_known and not previous_user_pause,
        "health_known": False,  # Set true only after the durable DB gate succeeds.
        "restored": False,
        "restored_at": None,
    }
    atomic_json(path, gate)
    if health_known:
        try:
            health.set_primary_gate(True, reason, owner="vertex_route", now=now)
            after = health.snapshot()
            gate.update(health_epoch=after.get("epoch"), health_signal=after.get("signal"),
                        health_known=True)
        except Exception:
            gate.update(health_epoch=None, health_signal=None, health_known=False,
                        paused_by_this_feature=False)
    else:
        gate.update(health_epoch=None, health_signal=None, health_known=False)
    atomic_json(path, gate)
    return gate


def release_primary_gate(route, now=None):
    """Release only the owned Vertex gate; never clear a user pause or mode."""
    now = time.time() if now is None else float(now)
    path = _state_path(route.base, GATE_STATE)
    gate = _read_json(path, {})
    if not gate.get("active"):
        return gate
    if not route.enabled and gate.get("applied_by") != "vertex_route":
        return gate
    health_known = False
    released = False
    after = {}
    try:
        health = _health(route)
        health.set_primary_gate(False, owner="vertex_route", now=now)
        after = health.snapshot()
        health_known = True
        released = not bool(after.get("vertex_gate_active"))
    except Exception:
        health_known = False
        released = False
    gate.update(active=not released, restored=released,
                restored_at=now if released else None, updated_at=now,
                health_known=health_known,
                health_epoch=after.get("epoch") if health_known else None,
                health_signal=after.get("signal") if health_known else None)
    atomic_json(path, gate)
    return gate
