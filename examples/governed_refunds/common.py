"""Canonical digests and domain-separated MACs shared by the example's services."""

from __future__ import annotations

import hashlib
import hmac
import re
from datetime import datetime, timezone
from typing import Any

from decision_ledger import canonical_json

TOOL_REFUND = "refund"
ACTION_FIELDS = ("tool", "case_id", "order_id", "amount_minor", "currency")
MAX_AMOUNT_MINOR = 10**12

_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
_CURRENCY = re.compile(r"[A-Z]{3}")


def digest(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("ascii")).hexdigest()


def sign(key: bytes, domain: str, body: dict) -> str:
    """HMAC-SHA256 over ``domain`` NUL canonical JSON of ``body`` (which excludes ``mac``)."""
    message = domain.encode("ascii") + b"\x00" + canonical_json(body).encode("ascii")
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def mac_ok(key: bytes, domain: str, signed: Any) -> bool:
    if not isinstance(signed, dict) or not isinstance(signed.get("mac"), str):
        return False
    body = {k: v for k, v in signed.items() if k != "mac"}
    try:
        return hmac.compare_digest(sign(key, domain, body).encode(), signed["mac"].encode("utf-8", "replace"))
    except (TypeError, ValueError):
        return False


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    """Fixed-width UTC timestamp, so that string order is time order."""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def make_action(case_id: Any, order_id: Any, amount_minor: Any, currency: Any) -> dict:
    return {"tool": TOOL_REFUND, "case_id": case_id, "order_id": order_id,
            "amount_minor": amount_minor, "currency": currency}


def action_problem(action: Any) -> str | None:
    """Return why ``action`` is not a well-formed refund action, or ``None``."""
    if not isinstance(action, dict) or set(action) != set(ACTION_FIELDS):
        return "action must have exactly the fields " + ", ".join(ACTION_FIELDS)
    if action["tool"] != TOOL_REFUND:
        return "unknown tool"
    for name in ("case_id", "order_id"):
        if not isinstance(action[name], str) or not _ID.fullmatch(action[name]):
            return f"{name} must be 1-64 letters, digits or hyphens"
    if not isinstance(action["currency"], str) or not _CURRENCY.fullmatch(action["currency"]):
        return "currency must be a three-letter upper-case code"
    amount = action["amount_minor"]
    if type(amount) is not int or abs(amount) > MAX_AMOUNT_MINOR:
        return "amount_minor must be an integer number of minor units (for example cents)"
    return None
