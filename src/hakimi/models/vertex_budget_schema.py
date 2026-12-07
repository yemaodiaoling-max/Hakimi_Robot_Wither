"""The gateway ``/budget`` document: its fixed constants and fail-closed validation."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import os
import re
import time

from hakimi.gateway.protocol import PROJECT, TIMEZONE
from hakimi.models.vertex_model import HYDROGEN, retired_flash
from hakimi.models.vertex_route_errors import GatewayUnavailable

MODEL = HYDROGEN
SUPPORTED_MODELS = frozenset({MODEL, HYDROGEN, "gemini-3.5-flash-lite", "gemini-4-argon", "gemini-4-carbon"})
MONTH_LIMIT = Decimal(os.environ.get("HAKIMI_MONTH_LIMIT_USD", "110") or "110")
MONTH_LIMIT_TEXT = format(MONTH_LIMIT.quantize(Decimal("0.000000001")), "f")
MEASUREMENT = "gateway_token_estimate"
PRICE_VERIFIED_AT = "2026-10-27"
SCHEMA_VERSION = 1
_DECIMAL = re.compile(r"(?:0|[1-9][0-9]{0,17})(?:\.[0-9]{1,18})?")
_PERIOD = re.compile(r"[0-9]{4}-(?:0[1-9]|1[0-2])")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _pacific_month(now):
    try:
        from zoneinfo import ZoneInfo
        zone = ZoneInfo(TIMEZONE)
    except Exception:
        # The gateway resets months authoritatively; this fallback only guards
        # cache invalidation on hosts without an IANA database.
        zone = timezone(timedelta(hours=-8))
    return datetime.fromtimestamp(now, zone).strftime("%Y-%m")


def _iso_utc(value, field):
    if not isinstance(value, str) or not value or len(value) > 64:
        raise GatewayUnavailable(f"{field}_invalid")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise GatewayUnavailable(f"{field}_invalid") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise GatewayUnavailable(f"{field}_invalid")
    try:
        return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    except (OverflowError, ValueError) as exc:
        raise GatewayUnavailable(f"{field}_invalid") from exc


def _decimal(value, field, *, zero_ok=True):
    if not isinstance(value, str) or not _DECIMAL.fullmatch(value):
        raise GatewayUnavailable(f"{field}_invalid")
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise GatewayUnavailable(f"{field}_invalid") from exc
    if not number.is_finite() or number < 0 or (not zero_ok and number == 0):
        raise GatewayUnavailable(f"{field}_invalid")
    return number


def _money(value):
    return format(value.quantize(Decimal("0.000000001")), "f")


def _monthly_amounts(value, spent, reserved):
    """A manual gateway explicitly sends null for both cap and remainder."""
    if "limit_usd" not in value or "remaining_usd" not in value:
        raise GatewayUnavailable("limit_invalid")
    if value["limit_usd"] is None and value["remaining_usd"] is None:
        return None, None
    limit = _decimal(value["limit_usd"], "limit")
    if limit != MONTH_LIMIT:
        raise GatewayUnavailable("limit_not_allowed")
    remaining = _decimal(value["remaining_usd"], "remaining")
    if remaining > limit or remaining > max(Decimal(0), limit - spent - reserved) + Decimal("0.000000001"):
        raise GatewayUnavailable("remaining_invalid")
    return _money(limit), _money(remaining)


def _credit_as_of(value):
    if not isinstance(value, str) or not value or len(value) > 64:
        raise GatewayUnavailable("credits_as_of_invalid")
    _iso_utc(value, "credits_as_of")
    # Preserve the gateway snapshot's exact observation time.
    return value


def _credit_amount(value, field):
    _decimal(value, field)
    return value


def _credit_grants(value):
    if not isinstance(value, list) or len(value) > 64:
        raise GatewayUnavailable("credits_grants_invalid")
    grants = []
    for grant in value:
        if not isinstance(grant, dict):
            raise GatewayUnavailable("credits_grants_invalid")
        name = grant.get("name")
        status = grant.get("status")
        expires = grant.get("expires_on")
        if not isinstance(name, str) or not name.strip() or len(name) > 200:
            raise GatewayUnavailable("credits_grants_invalid")
        if not isinstance(status, str) or not status.strip() or len(status) > 64:
            raise GatewayUnavailable("credits_grants_invalid")
        if not isinstance(expires, str) or not _DATE.fullmatch(expires):
            raise GatewayUnavailable("credits_grants_invalid")
        try:
            date.fromisoformat(expires)
        except ValueError as exc:
            raise GatewayUnavailable("credits_grants_invalid") from exc
        grants.append({
            "name": name,
            "status": status,
            "remaining_usd": _credit_amount(grant.get("remaining_usd"),
                                            "credits_grant_remaining"),
            "expires_on": expires,
        })
    return grants


def _credits(value):
    if not isinstance(value, dict):
        raise GatewayUnavailable("credits_invalid")
    official = value.get("official_remaining_usd")
    if official is not None:
        _credit_amount(official, "official_remaining")
    source = value.get("source")
    note = value.get("note")
    if not isinstance(source, str) or not 0 < len(source) <= 80:
        raise GatewayUnavailable("credits_invalid")
    if not isinstance(note, str) or len(note) > 500:
        raise GatewayUnavailable("credits_invalid")
    result = {"official_remaining_usd": official, "source": source, "note": note}
    if value.get("as_of") is not None:
        result["as_of"] = _credit_as_of(value["as_of"])
    elif official is not None:
        # An official amount without its observation time is not auditable.
        raise GatewayUnavailable("credits_as_of_invalid")
    if "stale" in value:
        if type(value["stale"]) is not bool:
            raise GatewayUnavailable("credits_stale_invalid")
        result["stale"] = value["stale"]
    if value.get("grants") is not None:
        result["grants"] = _credit_grants(value["grants"])
    return result


def validate_budget_payload(value, *, now=None):
    """Validate one gateway /budget document; any doubt raises (fail closed)."""
    if not isinstance(value, dict):
        raise GatewayUnavailable("budget_schema_invalid")
    if value.get("schema_version") != SCHEMA_VERSION or type(value.get("schema_version")) is not int:
        raise GatewayUnavailable("budget_schema_invalid")
    if value.get("project") != PROJECT:
        raise GatewayUnavailable("project_not_allowed")
    if value.get("model") not in SUPPORTED_MODELS and not retired_flash(value.get("model")):
        raise GatewayUnavailable("model_not_allowed")
    if value.get("currency") != "USD":
        raise GatewayUnavailable("currency_not_allowed")
    if value.get("timezone") != TIMEZONE:
        raise GatewayUnavailable("timezone_not_allowed")
    period = value.get("period")
    if not isinstance(period, str) or not _PERIOD.fullmatch(period):
        raise GatewayUnavailable("period_invalid")
    now = time.time() if now is None else float(now)
    if period != _pacific_month(now):
        raise GatewayUnavailable("period_mismatch")
    spent = _decimal(value.get("spent_usd"), "spent")
    reserved = _decimal(value.get("reserved_usd"), "reserved")
    limit, remaining = _monthly_amounts(value, spent, reserved)
    if type(value.get("blocked")) is not bool:
        raise GatewayUnavailable("blocked_invalid")
    reason = value.get("block_reason")
    if reason is not None and (not isinstance(reason, str) or len(reason) > 160):
        raise GatewayUnavailable("block_reason_invalid")
    blocked = value["blocked"] or (remaining is not None and Decimal(remaining) <= 0)
    if blocked and not reason:
        reason = "vertex_budget"
    if value.get("measurement") != MEASUREMENT:
        raise GatewayUnavailable("measurement_invalid")
    price = value.get("price_verified_at")
    if not isinstance(price, str) or not _DATE.fullmatch(price):
        raise GatewayUnavailable("price_verified_at_invalid")
    try:
        date.fromisoformat(price)
    except ValueError as exc:
        raise GatewayUnavailable("price_verified_at_invalid") from exc
    cap = value.get("official_spend_cap")
    if not isinstance(cap, dict) or type(cap.get("configured")) is not bool:
        raise GatewayUnavailable("official_spend_cap_invalid")
    name = cap.get("name")
    if name is not None and (not isinstance(name, str) or len(name) > 200):
        raise GatewayUnavailable("official_spend_cap_invalid")
    credits = _credits(value.get("credits"))
    as_of = _iso_utc(value.get("as_of"), "as_of")
    reset = _iso_utc(value.get("next_reset_at"), "next_reset_at")
    as_of_dt = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
    reset_dt = datetime.fromisoformat(reset.replace("Z", "+00:00"))
    if reset_dt <= as_of_dt:
        raise GatewayUnavailable("next_reset_at_invalid")
    if as_of_dt.timestamp() - now > 300 or now - as_of_dt.timestamp() > 300:
        raise GatewayUnavailable("as_of_stale")
    if reset_dt.timestamp() < now - 1:
        raise GatewayUnavailable("next_reset_at_invalid")
    return {
        "schema_version": SCHEMA_VERSION,
        "project": PROJECT,
        "model": MODEL,
        "currency": "USD",
        "period": period,
        "timezone": TIMEZONE,
        "limit_usd": limit,
        "spent_usd": _money(spent),
        "reserved_usd": _money(reserved),
        "remaining_usd": remaining,
        "blocked": bool(blocked),
        "block_reason": reason,
        "next_reset_at": reset,
        "as_of": as_of,
        "measurement": MEASUREMENT,
        "price_verified_at": PRICE_VERIFIED_AT,
        "official_spend_cap": {"configured": cap["configured"], "name": name},
        "credits": credits,
    }
