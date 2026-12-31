"""What both sides of the boundary share: action format, constants, input checks. No keys."""

from __future__ import annotations

import hashlib
import math
import re
from datetime import datetime, timezone
from typing import Any, Container, Iterable, Optional

from decision_ledger import canonical_json

TOOL_REFUND = "refund"
ACTION_FIELDS = ("tool", "case_id", "order_id", "amount_minor", "currency")
MAX_AMOUNT_MINOR = 10**12
MAX_TEXT = 2000
MIN_SECRET = 8  # a shorter key, such as "none", would match ordinary text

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
_SURROGATE = re.compile("[\ud800-\udfff]")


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


def without_surrogates(text: str) -> str:
    """Unpaired surrogates cannot be encoded as UTF-8, so no later request could carry them."""
    return _SURROGATE.sub("\ufffd", text)


class Redactor:
    """Removes the given secrets from text, also where JSON escapes some of their characters.

    Apply it before cutting text to a length: a cut secret is no longer recognised. It does not
    find a secret that is quoted only in part or in another encoding, such as base64.
    """

    def __init__(self, secrets: Iterable[str]) -> None:
        patterns = ["".join(rf"(?:\\{{0,8}}{re.escape(c)}|\\{{1,8}}(?i:u{ord(c):04x}))" for c in secret)
                    for secret in sorted(set(secrets), key=len, reverse=True) if len(secret) >= MIN_SECRET]
        self._pattern = re.compile("|".join(patterns)) if patterns else None

    def text(self, text: str) -> str:
        return self._pattern.sub("[REDACTED]", text) if self._pattern else text

    def __call__(self, value: Any) -> Any:
        """``value`` with every string in it redacted, dictionary keys included."""
        return map_text(self.text, value)


def map_text(change: Any, value: Any) -> Any:
    if isinstance(value, str):
        return change(value)
    if isinstance(value, dict):
        return {map_text(change, k): map_text(change, v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [map_text(change, v) for v in value]
    return value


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


# What a record retrieved in a case is called in citations.
def ticket_source(case_id: Any) -> str:
    return f"ticket://{case_id}"


def order_source(order_id: Any) -> str:
    return f"order://{order_id}"


def policy_source(version: Any = "") -> str:
    return f"policy://{version}"


def proposal_sources(case_id: Any, order_id: Any, retrieved: Iterable[str]) -> list[str]:
    """What a refund proposal must cite: its ticket, the order's lookup and the policy version."""
    policies = [s for s in retrieved if s.startswith(policy_source())]
    return [ticket_source(case_id), order_source(order_id), *(policies or [policy_source()])]


# The next four are pure so that the reconciler can recompute every rejection by the runtime.
def argument_problem(tool: str, names: Optional[Iterable[str]]) -> Optional[str]:
    """``names`` is None if the arguments were not a JSON object."""
    if tool not in TOOL_ARGUMENTS:
        return "unknown tool"
    if names is None:
        return "arguments are not a JSON object"
    expected, given = set(TOOL_ARGUMENTS[tool]), set(names)
    if given - expected:
        return "unexpected arguments"
    return "missing arguments" if expected - given else None


def refund_problem(action: dict, case_id: str, closed: bool) -> Optional[str]:
    problem = action_problem(action)
    if problem is None and action["case_id"] != case_id:
        problem = "case_id is not the current case"
    return problem or ("the case is already closed" if closed else None)


def grounding_problem(wanted: list[str], retrieved: Container[str]) -> Optional[str]:
    missing = [s for s in wanted if s not in retrieved]
    return f"not retrieved in this case: {', '.join(missing)}" if missing else None


def close_problem(given_case_id: Any, outcome: Any, case_id: str, closed: bool) -> Optional[str]:
    if given_case_id != case_id:
        return "case_id is not the current case"
    if closed:
        return "the case is already closed"
    return None if outcome in OUTCOMES else "outcome must be one of " + ", ".join(OUTCOMES)
