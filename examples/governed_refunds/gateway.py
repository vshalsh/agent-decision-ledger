"""The gateway: policy, approvals, execution, and the only handle on the business system.

Every answer to the agent is a signed statement with a serial number, kept in the
gateway's own log. The reconciler can therefore tell that a verdict or a refusal in the
ledger was issued here, and that none was left out.
"""

from __future__ import annotations

import os
import secrets
import threading
from typing import Any, Optional

from .approval import ApprovalService, Approver, token_problems
from .business import RECEIPT_FIELDS, BusinessSystem, statement_log
from .common import (ALREADY_EXECUTED, APPROVAL_DECISION, DENY, EXECUTED, EXECUTION, NEEDS_APPROVAL, ORDER_LOOKUP,
                     POLICY_TEXT, POLICY_VERDICT, REFUSED, action_problem, digest, is_id, iso)
from .macs import sign
from .policy import decide, policy_version

RECEIPT_DOMAIN = "adl-example/governed-refunds/receipt/v1"
STATEMENT_DOMAIN = "adl-example/governed-refunds/statement/v1"


def order_view(facts: dict, order_id: Any) -> dict:
    """What a lookup tells the agent about an order. A pure function, so it can be recomputed."""
    if facts["order"] is None:
        return {"status": "not_found", "order_id": order_id}
    order = {k: v for k, v in facts["order"].items() if k != "prior_refunded_minor"}
    return {"status": "ok", "today": facts["today"], **order, "refunded_minor": facts["refunded_minor"]}


def request_problem(case_id: Any, action: Any) -> Optional[str]:
    """Why a request is denied before any policy question. Shared with the reconciler."""
    if action_problem(action):
        return "malformed_action"
    return None if action["case_id"] == case_id else "action_for_other_case"


def refusal_reasons(verdict: str, reason: str, token_errors: Optional[list[str]]) -> list[str]:
    """Why an action is not executed; empty if it is. ``token_errors`` is None without a token.

    Shared with the reconciler, which recomputes every recorded refusal.
    """
    if verdict == DENY:
        return [f"policy:{reason}"]
    if token_errors is not None:
        return token_errors
    return ["approval_required"] if verdict == NEEDS_APPROVAL else []


class Gateway:
    def __init__(self, business_path: str | os.PathLike, policy: dict, *, gateway_key: bytes, approval_key: bytes,
                 approver: Approver, approval_ttl_seconds: int = 900) -> None:
        self._business = BusinessSystem(business_path)
        self._policy, self._version = policy, policy_version(policy)
        self._key, self._approval_key = gateway_key, approval_key
        self._approvals = ApprovalService(approval_key, approver, ttl_seconds=approval_ttl_seconds)
        for statement in statement_log(business_path):  # a denial stays final after a restart
            if statement["type"] == APPROVAL_DECISION and statement["body"]["token"]:
                self._approvals.remember(statement["body"]["token"], statement["body"]["note"])
        self._lock = threading.Lock()  # one transaction at a time on the shared connection

    def close(self) -> None:
        with self._lock:
            self._business.close()

    def _statement(self, kind: str, case_id: str, call_id: str, body: dict, at: Optional[str] = None) -> dict:
        """Sign and log one answer. The caller holds the lock and an open transaction."""
        unsigned = {"type": kind, "serial": self._business.next_serial(), "case_id": case_id, "call_id": call_id,
                    "issued_at": at or iso(), "body": body}
        statement = {**unsigned, "mac": sign(self._key, STATEMENT_DOMAIN, unsigned)}
        self._business.log_statement(statement)
        return statement

    def _evaluate(self, case_id: str, action: Any) -> tuple[str, str, Optional[dict]]:
        problem = request_problem(case_id, action)
        if problem:
            return DENY, problem, None
        facts = self._business.facts(action["case_id"], action["order_id"])
        return (*decide(self._policy, facts, action), facts)

    # ---------------------------------------------------------------- operations
    def lookup(self, case_id: str, call_id: str, order_id: Any) -> dict:
        with self._lock, self._business.transaction():
            facts = self._business.facts(case_id, order_id if is_id(order_id) else "")
            return self._statement(ORDER_LOOKUP, case_id, call_id, {"result": order_view(facts, order_id)})

    def policy_text(self, case_id: str, call_id: str) -> dict:
        with self._lock, self._business.transaction():
            return self._statement(POLICY_TEXT, case_id, call_id, {
                "result": {"status": "ok", "policy_version": self._version, "policy": self._policy}})

    def verdict(self, case_id: str, call_id: str, action: Any) -> dict:
        with self._lock, self._business.transaction():
            verdict, reason, facts = self._evaluate(case_id, action)
            existing = self._business.refund_by_key(digest(action)) if facts else None
            return self._statement(POLICY_VERDICT, case_id, call_id, {
                "action": action, "verdict": verdict, "reason": reason, "policy_version": self._version,
                "facts": facts, "already_executed": existing["receipt_id"] if existing else None})

    def approval(self, case_id: str, call_id: str, action: Any, claimed_reason: str) -> dict:
        """Ask the approver, if policy says that this action needs one."""
        with self._lock:
            verdict, reason, facts = self._evaluate(case_id, action)
        token, note = None, f"policy verdict is {verdict}: {reason}"
        if verdict == NEEDS_APPROVAL:  # outside the lock: a person may take minutes
            token, note = self._approvals.request(action, facts, self._version, claimed_reason)
        with self._lock, self._business.transaction():
            return self._statement(APPROVAL_DECISION, case_id, call_id,
                                   {"action": action, "token": token, "note": note})

    def execute(self, case_id: str, call_id: str, action: Any, token: Optional[dict] = None) -> dict:
        """Execute one refund, or refuse with reasons and change nothing.

        Decides from the action, the business system and the token only. The idempotency key
        is the action digest: the same refund in the same case is paid once, and repeating it
        returns the original receipt. Checks, refund and statement are one transaction.
        """
        with self._lock, self._business.transaction():
            now, key = iso(), digest(action)

            def answer(status: str, nonce: Optional[str] = None, **details: Any) -> dict:
                return self._statement(EXECUTION, case_id, call_id, {
                    "action": action, "status": status, "approval_presented": token is not None,
                    "approval_nonce": nonce, **details}, at=now)

            verdict, reason, facts = self._evaluate(case_id, action)
            existing = self._business.refund_by_key(key) if facts else None
            if existing:
                return answer(ALREADY_EXECUTED, receipt=self._receipt(existing))
            errors = nonce = None
            if token is not None and verdict != DENY:
                errors = token_problems(self._approval_key, token, action=action, version=self._version,
                                        refunded_minor=facts["refunded_minor"], at=now)
                if errors != ["approval_not_authentic"]:
                    nonce = token["nonce"]
                    if self._business.nonce_used(nonce):
                        errors.append("approval_already_used")
            reasons = refusal_reasons(verdict, reason, errors)
            if reasons:
                return answer(REFUSED, nonce, reasons=reasons)
            row = {
                "receipt_id": f"RCPT-{secrets.token_hex(8)}", "idempotency_key": key, "case_id": action["case_id"],
                "order_id": action["order_id"], "amount_minor": action["amount_minor"],
                "currency": action["currency"], "action_digest": key, "policy_version": self._version,
                "approval_nonce": nonce, "executed_at": now,
            }
            self._business.insert_refund(row)
            return answer(EXECUTED, nonce, receipt=self._receipt(row))

    def _receipt(self, row: dict) -> dict:
        body = {name: row[name] for name in RECEIPT_FIELDS}
        return {**body, "mac": sign(self._key, RECEIPT_DOMAIN, body)}
