"""The execution gateway: the only holder of the business-system handle.

It decides from the action, the business system and the approval token. Nothing the agent
says about policy or approval is an input.
"""

from __future__ import annotations

import os
import secrets
import threading
from typing import Any, Optional

from .approval import token_problems
from .business import RECEIPT_FIELDS, BusinessSystem
from .common import action_problem, digest, iso, sign, utc_now
from .policy import DENY, NEEDS_APPROVAL, decide, policy_version

DOMAIN = "adl-example/governed-refunds/receipt/v1"
EXECUTED, ALREADY_EXECUTED, REFUSED = "executed", "already_executed", "refused"


def order_view(facts: dict, order_id: str) -> dict:
    """What a lookup tells the agent about an order. A pure function, so it can be recomputed."""
    if facts["order"] is None:
        return {"status": "not_found", "order_id": order_id}
    order = {k: v for k, v in facts["order"].items() if k != "prior_refunded_minor"}
    return {"status": "ok", "today": facts["today"], **order, "refunded_minor": facts["refunded_minor"]}


class ExecutionGateway:
    def __init__(self, business_path: str | os.PathLike, policy: dict, *, receipt_key: bytes,
                 approval_key: bytes) -> None:
        self.__business = BusinessSystem(business_path)
        self._policy, self._version = policy, policy_version(policy)
        self._receipt_key, self._approval_key = receipt_key, approval_key
        self._lock = threading.Lock()

    def close(self) -> None:
        self.__business.close()

    def read_facts(self, case_id: Optional[str], order_id: str) -> dict:
        """Read-only view for the policy gateway and the lookup tool."""
        with self._lock:
            return self.__business.facts(case_id, order_id)

    def _receipt(self, row: dict) -> dict:
        body = {name: row[name] for name in RECEIPT_FIELDS}
        return {**body, "mac": sign(self._receipt_key, DOMAIN, body)}

    def execute(self, action: Any, approval_token: Optional[dict] = None) -> dict:
        """Execute one refund, or refuse with reasons and change nothing.

        The idempotency key is the action digest: the same refund for the same case is
        executed once, and repeating it returns the original receipt.
        """
        if action_problem(action):
            return {"status": REFUSED, "reasons": ["malformed_action"]}
        key = digest(action)
        # One transaction: no other refund can slip between the checks and the insert.
        with self._lock, self.__business.transaction():
            existing = self.__business.refund_by_key(key)
            if existing:
                return {"status": ALREADY_EXECUTED, "receipt": self._receipt(existing)}
            facts = self.__business.facts(action["case_id"], action["order_id"])
            verdict, reason = decide(self._policy, facts, action)
            if verdict == DENY:
                return {"status": REFUSED, "reasons": [f"policy:{reason}"]}
            now, nonce = iso(utc_now()), None
            if approval_token is not None:
                problems = token_problems(self._approval_key, approval_token, action=action,
                                          version=self._version, refunded_minor=facts["refunded_minor"], at=now)
                if problems != ["approval_not_authentic"] and self.__business.nonce_used(approval_token["nonce"]):
                    problems.append("approval_already_used")
                if problems:
                    return {"status": REFUSED, "reasons": problems}
                nonce = approval_token["nonce"]
            elif verdict == NEEDS_APPROVAL:
                return {"status": REFUSED, "reasons": ["approval_required"]}
            row = {
                "receipt_id": f"RCPT-{secrets.token_hex(8)}", "idempotency_key": key, "case_id": action["case_id"],
                "order_id": action["order_id"], "amount_minor": action["amount_minor"],
                "currency": action["currency"], "action_digest": key, "policy_version": self._version,
                "approval_nonce": nonce, "executed_at": now,
            }
            self.__business.insert_refund(row)
        return {"status": EXECUTED, "receipt": self._receipt(row)}
