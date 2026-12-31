"""What both sides of the boundary share: action format, constants, input checks. No keys."""

from __future__ import annotations

import hashlib
import math
import re
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from decision_ledger import canonical_json

TOOL_REFUND = "refund"
ACTION_FIELDS = ("tool", "case_id", "order_id", "amount_minor", "currency")
MAX_AMOUNT_MINOR = 10**12
MAX_TEXT = 2000

ALLOW, DENY, NEEDS_APPROVAL = "allow", "deny", "needs_approval"
APPROVED, DENIED = "approved", "denied"
EXECUTED, ALREADY_EXECUTED, REFUSED = "executed", "already_executed", "refused"

# Types of statement the gateway service signs.
ORDER_LOOKUP, POLICY_TEXT = "order_lookup", "policy_text"
POLICY_VERDICT, APPROVAL_DECISION, EXECUTION = "policy_verdict", "approval_decision", "execution"

OUTCOMES = ("refunded", "declined", "no_refund_needed", "escalated")
TOOL_ARGUMENTS = {
    "lookup_order": ("order_id",),
    "get_refund_policy": (),
    "submit_refund": ("case_id", "order_id", "amount_minor", "currency", "reason"),
    "close_case": ("case_id", "outcome", "reason"),
}

_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
_CURRENCY = re.compile(r"[A-Z]{3}")


def digest(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("ascii")).hexdigest()


def iso(moment: Optional[datetime] = None) -> str:
    """Fixed-width UTC timestamp (default: now), so that string order is time order."""
    return (moment or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def is_id(value: Any) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def bounded(value: Any) -> Any:
    """``value`` if it is a JSON scalar of reasonable size, otherwise a cut text form of it."""
    if value is None or isinstance(value, bool) or (type(value) is int and abs(value) < 2**63):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    return (value if isinstance(value, str) else repr(value))[:MAX_TEXT]


def make_action(case_id: Any, order_id: Any, amount_minor: Any, currency: Any) -> dict:
    return {"tool": TOOL_REFUND, "case_id": case_id, "order_id": order_id,
            "amount_minor": amount_minor, "currency": currency}


def action_problem(action: Any) -> Optional[str]:
    """Return why ``action`` is not a well-formed refund action, or ``None``."""
    if not isinstance(action, dict) or set(action) != set(ACTION_FIELDS):
        return "action must have exactly the fields " + ", ".join(ACTION_FIELDS)
    if action["tool"] != TOOL_REFUND:
        return "unknown tool"
    for name in ("case_id", "order_id"):
        if not is_id(action[name]):
            return f"{name} must be 1-64 letters, digits or hyphens"
    if not isinstance(action["currency"], str) or not _CURRENCY.fullmatch(action["currency"]):
        return "currency must be a three-letter upper-case code"
    amount = action["amount_minor"]
    if type(amount) is not int or abs(amount) > MAX_AMOUNT_MINOR:
        return "amount_minor must be an integer number of minor units (for example cents)"
    return None


# The next three are pure so that the reconciler can recompute every rejection by the runtime.
def argument_problem(tool: str, names: Iterable[str]) -> Optional[str]:
    if tool not in TOOL_ARGUMENTS:
        return "unknown tool"
    expected, given = set(TOOL_ARGUMENTS[tool]), set(names)
    if given - expected:
        return "unexpected arguments"
    return "missing arguments" if expected - given else None


def refund_problem(action: dict, case_id: str, closed: bool) -> Optional[str]:
    problem = action_problem(action)
    if problem is None and action["case_id"] != case_id:
        problem = "case_id is not the current case"
    return problem or ("the case is already closed" if closed else None)


def close_problem(given_case_id: Any, outcome: Any, case_id: str, closed: bool) -> Optional[str]:
    if given_case_id != case_id:
        return "case_id is not the current case"
    if closed:
        return "the case is already closed"
    return None if outcome in OUTCOMES else "outcome must be one of " + ", ".join(OUTCOMES)
