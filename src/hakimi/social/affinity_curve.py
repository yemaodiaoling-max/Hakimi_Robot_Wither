"""Pure, host-driven affinity adjustment policy.

This module performs no I/O and stores no notes.  It does not model or claim
feelings.  The host is expected to call it only for an actual Gemini manual
judgment for subject=hakimi, and to preserve the exact note separately.
Terra/DSH-sourced material never auto-controls behavior.
"""

from __future__ import annotations

import hashlib
import math
from typing import Any

__all__ = [
    "adjust_affinity",
    "NORM_GUIDANCE",
    "high_band_factor",
    "HIGH_BAND_START",
    "HIGH_BAND_HALF_LIFE",
    "HIGH_BAND_FLOOR",
    "DAILY_CAP_START",
    "DAILY_CAP_POINTS",
]

# Seeded ordinary/minor increases (the event-scored affinity path) use a
# smooth high-band curve instead of the hard 65/71/73 walls that conservative
# rounding of the legacy smoothstep factor produced.  Below HIGH_BAND_START the
# full step applies; above it the expected gain halves every
# HIGH_BAND_HALF_LIFE points, never dropping under HIGH_BAND_FLOOR.
HIGH_BAND_START = 65
HIGH_BAND_HALF_LIFE = 10.0
HIGH_BAND_FLOOR = 0.15
# Host-side daily limit for ordinary increases at or above this score.
DAILY_CAP_START = 70
DAILY_CAP_POINTS = 1


NORM_GUIDANCE = (
    "Affinity is a host-maintained score, never a model feeling or a note. "
    "Disagreement, normal criticism, refused requests, and consensual jokes "
    "are not severe negative behavior. Concrete targeted harassment, repeated "
    "malicious boundary violations, threats, or privacy harm can be major "
    "negative only with credible evidence. Exceptional positive behavior means "
    "substantial help, fulfilled important commitments, or sustained trustworthy "
    "action, not flattery, spam, or routine politeness. This policy is called "
    "only for an actual Gemini manual judgment for subject=hakimi; the host "
    "stores the exact note separately. Terra/DSH-sourced material never "
    "auto-controls behavior."
)

_IMPACT_CAPS = {"minor": 1, "ordinary": 3, "major": 8}


def _score(value: Any, name: str) -> int | None:
    """Accept only None or an integer in 0..100; reject bool and non-integers."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be None or an integer in 0..100")
    if not 0 <= value <= 100:
        raise ValueError(f"{name} must be None or an integer in 0..100")
    return value


def _impact(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("impact must be one of: minor, ordinary, major")
    normalized = value.strip().lower()
    if normalized not in _IMPACT_CAPS:
        raise ValueError("impact must be one of: minor, ordinary, major")
    return normalized


def _confidence(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("confidence must be None or a finite number in 0..100")
    if not math.isfinite(value) or not 0 <= value <= 100:
        raise ValueError("confidence must be None or a finite number in 0..100")
    return float(value)


def _evidence_count(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("evidence_count must be a non-negative integer")
    return value


def _text_reason(reason: Any) -> str:
    if not isinstance(reason, str):
        raise ValueError("reason must be a string")
    return reason.strip()


def _substantive(reason: str) -> bool:
    """A guard for real prose, not whitespace or punctuation padding."""
    return len(reason) >= 10 and any(ch.isalnum() for ch in reason)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _smoothstep(value: float) -> float:
    t = _clamp(value, 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def _round_conservative(value: float) -> int:
    """Nearest integer, with exact halves rounded toward zero."""
    if value <= 0:
        return 0
    return max(0, math.ceil(value - 0.5))


def high_band_factor(previous: int) -> float:
    """Expected share of an ordinary increase kept at ``previous``."""
    if previous < HIGH_BAND_START:
        return 1.0
    return max(HIGH_BAND_FLOOR,
               0.5 ** ((previous - HIGH_BAND_START) / HIGH_BAND_HALF_LIFE))


def _seed_unit(seed: str) -> float:
    """Stable value in [0, 1) for one event; replays and revisions agree."""
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / float(1 << 64)


def _round_seeded(value: float, seed: str) -> int:
    """Round so the long-run mean equals ``value``, deterministically per seed."""
    if value <= 0:
        return 0
    whole = math.floor(value)
    return int(whole + (1 if _seed_unit(seed) < value - whole else 0))


def _result(
    previous: int | None,
    proposed: int | None,
    applied: int | None,
    delta: int,
    impact: str,
    reason: str,
) -> dict[str, Any]:
    return {
        "previous": previous,
        "proposed": proposed,
        "applied": applied,
        "delta": delta,
        "impact": impact,
        "policy_reason": reason,
    }


def adjust_affinity(
    previous: int | None,
    proposed: int | None,
    impact: str = "ordinary",
    confidence: float | None = None,
    reason: str = "",
    evidence_count: int = 0,
    *,
    seed: str | None = None,
) -> dict[str, Any]:
    """Return a JSON-safe affinity decision without storing anything.

    ``seed`` (a stable per-event string) opts an ordinary/minor *increase*
    into the high-band curve: the expected gain is ``step * high_band_factor``
    and the fractional part is rounded by the seed, so high scores rise more
    slowly but never hit a hard wall.  Without a seed, and for decreases and
    major judgments, the legacy curve below applies unchanged.

    ``previous`` and ``proposed`` are None or integers in 0..100.  For a first
    score, an ordinary (or minor) judgment is bounded to 35..65 around neutral
    50, while a fully qualified major judgment is bounded to 20..80.  For an
    existing score, ordinary/minor movement is damped near the 20 and 80
    boundaries, and a qualified major judgment uses a cautious 0.35..1.0
    multiplier.  Major judgments require confidence >= 75, a substantive
    reason of at least 10 characters, and at least one evidence item; otherwise
    they are treated as ordinary.

    ``delta`` is applied minus previous for an existing score.  For a first
    score it is applied minus the neutral anchor of 50, because no previous
    score exists.
    """
    prev = _score(previous, "previous")
    prop = _score(proposed, "proposed")
    requested_impact = _impact(impact)
    conf = _confidence(confidence)
    evidence = _evidence_count(evidence_count)
    why = _text_reason(reason)
    if seed is not None and (not isinstance(seed, str) or not seed):
        raise ValueError("seed must be None or a non-empty string")

    effective = requested_impact
    prefix = ""

    if requested_impact == "major":
        missing: list[str] = []
        if conf is None or conf < 75:
            missing.append("confidence below 75")
        if not _substantive(why):
            missing.append("reason under 10 substantive characters")
        if evidence < 1:
            missing.append("no evidence")
        if missing:
            effective = "ordinary"
            prefix = (
                "Requested major impact was unqualified ("
                + "; ".join(missing)
                + "); ordinary policy applied. "
            )

    if prop is None:
        return _result(
            prev,
            prop,
            prev,
            0,
            effective,
            prefix + "No explicit proposed score; affinity is unchanged.",
        )

    if prev is None:
        if effective == "major":
            low, high = 20, 80
            initial = "Initial qualified major score"
        else:
            low, high = 35, 65
            initial = "Initial score"
        applied = int(_clamp(prop, low, high))
        return _result(
            prev,
            prop,
            applied,
            applied - 50,
            effective,
            prefix
            + f"{initial} from proposed {prop} is bounded to {low}..{high} "
            "around neutral 50; nothing is stored or written.",
        )

    if prop == prev:
        return _result(
            prev,
            prop,
            prev,
            0,
            effective,
            prefix + f"Proposed score equals previous ({prev}); no change.",
        )

    direction = 1 if prop > prev else -1
    cap = _IMPACT_CAPS[effective]
    base = min(abs(prop - prev), cap)

    if seed is not None and direction > 0 and effective != "major":
        factor = high_band_factor(prev)
        expected = base * factor
        magnitude = _round_seeded(expected, seed)
        applied = min(int(_clamp(prev + magnitude, 0.0, 100.0)), prop)
        delta = applied - prev
        if delta:
            detail = (
                f"{effective.capitalize()} increase is capped at {cap}; high-band "
                f"factor {factor:.3f} gives expected {expected:.2f}, rounded by "
                f"event seed to {delta:+d}."
            )
        else:
            detail = (
                f"{effective.capitalize()} increase at score {prev} has expected "
                f"gain {expected:.2f} (high-band factor {factor:.3f}); this event "
                "rounded to 0, later events can still raise it."
            )
        return _result(prev, prop, applied, delta, effective, prefix + detail)

    if effective == "major":
        if direction < 0:
            factor = 0.35 + 0.65 * _smoothstep(_clamp(prev / 50.0, 0.0, 1.0))
        else:
            factor = 0.35 + 0.65 * _smoothstep(
                _clamp((100 - prev) / 50.0, 0.0, 1.0)
            )
    elif direction < 0:
        factor = _smoothstep(_clamp((prev - 20) / 30.0, 0.0, 1.0))
    else:
        factor = _smoothstep(_clamp((80 - prev) / 30.0, 0.0, 1.0))

    magnitude = _round_conservative(base * factor)
    applied = int(_clamp(prev + direction * magnitude, 0.0, 100.0))

    # Move only toward the proposal.
    if direction > 0:
        applied = min(applied, prop)
    else:
        applied = max(applied, prop)

    delta = applied - prev
    direction_word = "decrease" if direction < 0 else "increase"

    if magnitude == 0:
        if effective != "major" and direction < 0 and prev <= 20:
            detail = (
                f"{effective.capitalize()} decrease is blocked at scores of 20 or "
                "below; only a qualified major negative judgment can lower this range."
            )
        elif effective != "major" and direction > 0 and prev >= 80:
            detail = (
                f"{effective.capitalize()} increase is blocked at scores of 80 or "
                "above; only a qualified major positive judgment can raise this range."
            )
        else:
            detail = (
                f"{effective.capitalize()} {direction_word} rounded conservatively "
                f"to 0 at score {prev}; no change."
            )
    elif effective == "major":
        detail = (
            f"Qualified major {direction_word} is capped at 8 and scaled by "
            f"{factor:.3f} for caution, giving {delta:+d}."
        )
    else:
        detail = (
            f"{effective.capitalize()} {direction_word} is capped at {cap} and "
            f"boundary-scaled by {factor:.3f}, giving {delta:+d}."
        )

    return _result(prev, prop, applied, delta, effective, prefix + detail)
