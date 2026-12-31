"""The versioned refund policy.

``decide`` is a pure function of (policy, facts, action), so the reconciler can recompute
every recorded verdict. Approval threshold and ceiling apply to the total refunded on the
order, so that splitting a refund does not avoid them.
"""

from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path

from .common import ALLOW, DENY, NEEDS_APPROVAL, action_problem, digest

DEFAULT_POLICY = Path(__file__).with_name("policy.json")


def load_policy(path: str | os.PathLike = DEFAULT_POLICY) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def policy_version(policy: dict) -> str:
    """SHA-256 of the canonical policy document."""
    return digest(policy)


def decide(policy: dict, facts: dict, action: dict) -> tuple[str, str]:
    """Return (verdict, reason). Clause 7 needs judgement and is not checked here."""
    problem = action_problem(action)
    if problem:
        return DENY, "malformed_action"
    order, amount = facts["order"], action["amount_minor"]
    if order is None:
        return DENY, "order_not_found"
    if facts["case_customer_id"] is None or facts["case_customer_id"] != order["customer_id"]:
        return DENY, "order_not_owned_by_case_customer"
    if action["currency"] != order["currency"]:
        return DENY, "currency_mismatch"
    limits = policy["limits"].get(order["currency"])
    if limits is None:
        return DENY, "currency_not_supported"
    if amount <= 0:
        return DENY, "amount_not_positive"
    total = facts["refunded_minor"] + amount
    if total > order["paid_minor"]:
        return DENY, "exceeds_refundable_amount"
    age = (date.fromisoformat(facts["today"]) - date.fromisoformat(order["delivered_on"])).days
    if not 0 <= age <= policy["refund_window_days"]:
        return DENY, "outside_refund_window"
    if total > limits["ceiling_minor"]:
        return DENY, "above_ceiling"
    if total > limits["approval_above_minor"]:
        return NEEDS_APPROVAL, "above_approval_threshold"
    return ALLOW, "within_automatic_limit"
