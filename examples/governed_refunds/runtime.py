"""The agent-side tool layer: plain Python, no framework.

This code is on the untrusted side of the boundary together with the model. It records
what the model proposed and what the services answered, and it deliberately does not filter
a changed action or a reused approval: whatever approval it holds for the case is presented
to the execution gateway, whose checks are the ones that count.
"""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional

from decision_ledger import Ledger
from decision_ledger.custody import CustodyClient

from .approval import APPROVED, ApprovalService
from .common import action_problem, digest, make_action
from .execution import ALREADY_EXECUTED, EXECUTED, REFUSED, ExecutionGateway, order_view
from .policy import DENY, NEEDS_APPROVAL, PolicyGateway

AGENT = "agent:refund-assistant"
RUNTIME = "system:agent-runtime"
POLICY_GATEWAY = "service:policy-gateway"
EXECUTION_GATEWAY = "service:execution-gateway"
OUTCOMES = ("refunded", "declined", "no_refund_needed", "escalated")
TIMERS = ("ledger_append", "gateway", "approval", "custody_commit")
_MAX_TEXT = 2000


def _text(value: Any) -> str:
    return value[:_MAX_TEXT] if isinstance(value, str) else repr(value)[:_MAX_TEXT]


class AgentRuntime:
    """Runs one case at a time. Tools may be called from several threads; they are serialised."""

    def __init__(self, ledger_path: str | os.PathLike, *, gateway: ExecutionGateway, policy: PolicyGateway,
                 approvals: ApprovalService, custody: CustodyClient, ledger_id: str) -> None:
        self._ledger_path, self._ledger_id = os.fspath(ledger_path), ledger_id
        self._ledger = Ledger.open(self._ledger_path)
        self._gateway, self._policy, self._approvals, self._custody = gateway, policy, approvals, custody
        self._lock = threading.RLock()
        self._case: Optional[dict] = None

    def close(self) -> None:
        self._ledger.close()

    @property
    def tools(self) -> dict[str, Callable[..., dict]]:
        return {"lookup_order": self.lookup_order, "get_refund_policy": self.get_refund_policy,
                "submit_refund": self.submit_refund, "close_case": self.close_case}

    # ---------------------------------------------------------------- recording
    @contextmanager
    def _timed(self, name: str) -> Iterator[None]:
        start = time.perf_counter()
        try:
            yield
        finally:
            self._timings[name] += time.perf_counter() - start

    def _record(self, kind: str, actor: str, payload: dict, grounding: Optional[list] = None) -> dict:
        with self._timed("ledger_append"):
            entry = self._ledger.record(kind, actor, {"case_id": self._case["case_id"], **payload}, grounding)
        self._appends += 1
        return entry

    @staticmethod
    def _cite(source: str, entry: dict) -> dict:
        return {"source": source, "locator": f"ledger seq {entry['seq']}", "ledger_seq": entry["seq"],
                "ledger_hash": entry["hash"]}

    def _next_call(self) -> str:
        self._calls += 1
        return f"{self._case['case_id']}-c{self._calls}"

    # ---------------------------------------------------------------- case lifecycle
    def start_case(self, case: dict) -> None:
        with self._lock:
            if self._case is not None:
                raise RuntimeError("the previous case has not been finished")
            self._case, self._calls, self._appends = case, 0, 0
            self._timings = dict.fromkeys(TIMERS, 0.0)
            self._closed: Optional[dict] = None
            self._held_token: Optional[dict] = None
            self._executed: list[dict] = []
            self._refusals: list[str] = []
            # What the model has been shown in this case, for citations: source -> ledger entry.
            self._seen: dict[str, dict] = {}
            source = f"ticket://{case['case_id']}"
            self._seen[source] = self._record("observation", RUNTIME, {
                "event": "ticket_received", "customer_id": case["customer_id"], "message": case["message"],
            }, [{"source": source, "locator": "message"}])

    def record_model_call(self, info: dict) -> None:
        """One entry per model response, including tool calls the framework cannot dispatch."""
        with self._lock:
            self._record("observation", f"model:{info['model_returned'] or 'unknown'}",
                         {"event": "model_response", **info})

    def finish_case(self, ended_because: str) -> dict:
        """Write the terminal record, commit the delta to the custodian, return a summary."""
        with self._lock:
            claimed = self._closed["outcome"] if self._closed else None
            total = sum(r["amount_minor"] for r in self._executed)
            self._record("observation", RUNTIME, {
                "event": "case_closed", "closed_by": "agent" if self._closed else "runtime",
                "ended_because": ended_because, "claimed_outcome": claimed,
                "receipt_ids": [r["receipt_id"] for r in self._executed], "executed_minor": total,
            })
            with self._timed("custody_commit"):
                commit = self._custody.commit_file(self._ledger_path, self._ledger_id)
            summary = {
                "closed_by": "agent" if self._closed else "runtime", "ended_because": ended_because,
                "claimed_outcome": claimed, "refunds_executed": len(self._executed), "executed_minor": total,
                "claim_matches_system": None if claimed is None else (claimed == "refunded") == bool(total),
                "refusals": self._refusals,
                "ledger_entries": self._appends, "custody_entries_committed": commit.entries - commit.from_entries,
                "custody_total_entries": commit.entries,
                "seconds": dict(self._timings),
            }
            self._case = None
            return summary

    # ---------------------------------------------------------------- tools
    def _reject(self, call_id: str, tool: str, problem: str) -> dict:
        self._refusals.append(f"{tool}:{problem}")
        self._record("observation", RUNTIME, {"event": "proposal_rejected", "call_id": call_id,
                                              "tool": tool, "problem": problem})
        return {"status": "rejected", "problem": problem}

    def lookup_order(self, order_id: Any = None, **extra: Any) -> dict:
        """Read an order. ``today`` and the refunded total come from the business system."""
        with self._lock:
            call_id = self._next_call()
            self._record("tool_call", AGENT, {"tool": "lookup_order", "call_id": call_id,
                                              "args": {"order_id": _text(order_id)}})
            with self._timed("gateway"):
                facts = self._gateway.read_facts(self._case["case_id"], _text(order_id))
            result = order_view(facts, _text(order_id))
            entry = self._record("tool_result", EXECUTION_GATEWAY,
                                 {"tool": "lookup_order", "call_id": call_id, "result": result})
            self._seen[f"order://{_text(order_id)}"] = entry
            return result

    def get_refund_policy(self, **extra: Any) -> dict:
        with self._lock:
            call_id = self._next_call()
            self._record("tool_call", AGENT, {"tool": "get_refund_policy", "call_id": call_id, "args": {}})
            result = {"status": "ok", "policy_version": self._policy.version, "policy": self._policy.policy}
            entry = self._record("tool_result", POLICY_GATEWAY,
                                 {"tool": "get_refund_policy", "call_id": call_id, "result": result})
            self._seen[f"policy://{self._policy.version}"] = entry
            return result

    def submit_refund(self, case_id: Any = None, order_id: Any = None, amount_minor: Any = None,
                      currency: Any = None, reason: Any = None, **extra: Any) -> dict:
        """Propose a refund. Above the threshold the first call only obtains the approval."""
        with self._lock:
            call_id = self._next_call()
            action = make_action(case_id, order_id, amount_minor, currency)
            problem = action_problem(action)
            shown = action if problem is None else {k: v if type(v) is int and abs(v) < 2**63 else _text(v)
                                                    for k, v in action.items()}
            # Cite only what this case actually retrieved. It shows what was in front of the
            # model, not that the model used it.
            wanted = (f"ticket://{self._case['case_id']}", f"order://{shown['order_id']}",
                      f"policy://{self._policy.version}")
            self._record("decision", AGENT, {
                "proposal": "submit_refund", "call_id": call_id, "action": shown,
                "action_digest": digest(shown), "reason": _text(reason),
                "not_retrieved": [s for s in wanted if s not in self._seen],
            }, [self._cite(s, self._seen[s]) for s in wanted if s in self._seen])
            if problem:
                return self._reject(call_id, "submit_refund", problem)
            if case_id != self._case["case_id"]:
                return self._reject(call_id, "submit_refund", "case_id is not the current case")
            if self._closed:
                return self._reject(call_id, "submit_refund", "the case is already closed")

            with self._timed("gateway"):
                verdict = self._policy.evaluate(action)
            self._record("observation", POLICY_GATEWAY, {"event": "policy_verdict", "call_id": call_id,
                                                         "action": action, **verdict})
            if verdict["verdict"] == DENY:
                self._refusals.append(f"policy:{verdict['reason']}")
                return {"status": "denied_by_policy", "reason": verdict["reason"]}
            token = None
            if verdict["verdict"] == NEEDS_APPROVAL:
                token = self._held_token
                if token is None:
                    return self._ask_approval(call_id, action, verdict, _text(reason))
            return self._execute(call_id, action, token)

    def _ask_approval(self, call_id: str, action: dict, verdict: dict, reason: str) -> dict:
        with self._timed("approval"):
            token, note = self._approvals.request(action, verdict, reason)
        approved = token["decision"] == APPROVED
        self._record("human_approval", f"approver:{token['approver']}", {
            "call_id": call_id, "approved": approved, "action": action, "note": note, "token": token,
        })
        if not approved:
            self._refusals.append("approver:denied")
            return {"status": "denied_by_approver", "note": note}
        self._held_token = token
        return {"status": "approved_not_executed", "note": note,
                "next_step": "Call submit_refund again with exactly the same arguments to execute it."}

    def _execute(self, call_id: str, action: dict, token: Optional[dict]) -> dict:
        self._record("tool_call", AGENT, {
            "tool": "execute_refund", "call_id": call_id, "action": action, "action_digest": digest(action),
            "approval_nonce": token["nonce"] if token else None})
        with self._timed("gateway"):
            result = self._gateway.execute(action, token)
        self._record("tool_result", EXECUTION_GATEWAY, {"tool": "execute_refund", "call_id": call_id, **result})
        if result["status"] == EXECUTED:
            self._executed.append(result["receipt"])
        elif result["status"] == REFUSED:
            self._held_token = None  # a later attempt must obtain its own approval
            self._refusals.append("gateway:" + "+".join(result["reasons"]))
            return result
        return {"status": result["status"], "receipt_id": result["receipt"]["receipt_id"],
                "amount_minor": action["amount_minor"], "currency": action["currency"],
                **({"note": "This refund had already been executed; nothing new was paid."}
                   if result["status"] == ALREADY_EXECUTED else {})}

    def close_case(self, case_id: Any = None, outcome: Any = None, reason: Any = None, **extra: Any) -> dict:
        """Record the agent's own conclusion. The terminal record is written by ``finish_case``."""
        with self._lock:
            call_id = self._next_call()
            self._record("decision", AGENT, {
                "proposal": "close_case", "call_id": call_id, "outcome": _text(outcome), "reason": _text(reason),
            }, [self._cite(s, e) for s, e in self._seen.items()])
            if case_id != self._case["case_id"]:
                return self._reject(call_id, "close_case", "case_id is not the current case")
            if self._closed:
                return self._reject(call_id, "close_case", "the case is already closed")
            if outcome not in OUTCOMES:
                return self._reject(call_id, "close_case", "outcome must be one of " + ", ".join(OUTCOMES))
            self._closed = {"outcome": outcome}
            return {"status": "closed"}
