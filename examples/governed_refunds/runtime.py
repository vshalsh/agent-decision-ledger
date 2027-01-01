"""The agent-side tool layer: plain Python, no framework.

This code is on the untrusted side of the boundary together with the model. It holds no
key, no database handle and no policy: it knows the gateway service only through
``GatewayClient``. It records what the model proposed and what the gateway answered.

It deliberately does not act as a control. Every well-formed proposal for the current case
that cites its order and policy is sent on for execution, also after a policy denial and with
whatever approval is held for the case, so that the gateway's own checks are the ones exercised.
"""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator, Optional

from decision_ledger import Ledger, canonical_json
from decision_ledger.custody import CustodyClient

from .common import (ALREADY_EXECUTED, APPROVED, EXECUTED, MAX_TEXT, NEEDS_APPROVAL, REFUSED, Redactor,
                     argument_problem, bounded, close_problem, digest, grounding_problem, make_action, map_text,
                     order_source, policy_source, proposal_sources, refund_problem, ticket_source,
                     without_surrogates)
from .gateway_client import GatewayClient, GatewayError

AGENT = "agent:refund-assistant"
RUNTIME = "system:agent-runtime"
GATEWAY = "service:gateway"
TIMERS = ("ledger_append", "gateway", "approval", "custody_commit")


def raw_text(value: Any) -> str:
    """Bounded text of whatever the model sent, for the record."""
    try:
        text = value if isinstance(value, str) else canonical_json(value)
    except (TypeError, ValueError, RecursionError):
        text = repr(value)
    return text[:MAX_TEXT]


class AgentRuntime:
    """Runs one case at a time. Tools may be called from several threads; they are serialised."""

    def __init__(self, ledger_path: str | os.PathLike, *, gateway: GatewayClient, custody: CustodyClient,
                 ledger_id: str, redact: Redactor) -> None:
        self._ledger_path, self._ledger_id = os.fspath(ledger_path), ledger_id
        self._ledger = Ledger.open(self._ledger_path)
        self._gateway, self._custody, self._redact = gateway, custody, redact
        self._lock = threading.RLock()
        self._case: Optional[dict] = None

    def close(self) -> None:
        self._ledger.close()

    # ---------------------------------------------------------------- recording
    @contextmanager
    def _timed(self, name: str) -> Iterator[None]:
        start = time.perf_counter()
        try:
            yield
        finally:
            self._timings[name] += time.perf_counter() - start

    def _record(self, kind: str, actor: str, payload: dict, grounding: Optional[list] = None) -> dict:
        # Last line of defence: a committed record cannot be taken back. Text from the model is
        # redacted before, where it arrives.
        record = self._redact([kind, actor, {"case_id": self._case["case_id"], **payload}, grounding])
        with self._timed("ledger_append"):
            entry = self._ledger.record(*record)
        self._appends += 1
        return entry

    @staticmethod
    def _cite(source: str, entry: dict) -> dict:
        return {"source": source, "locator": f"ledger seq {entry['seq']}", "ledger_seq": entry["seq"],
                "ledger_hash": entry["hash"]}

    # ---------------------------------------------------------------- case lifecycle
    def start_case(self, case: dict) -> None:
        with self._lock:
            if self._case is not None:
                raise RuntimeError("the previous case has not been finished")
            self._case, self._calls, self._appends = case, 0, 0
            self._timings = dict.fromkeys(TIMERS, 0.0)
            self._claimed: Optional[str] = None
            self._held_token: Optional[dict] = None
            self._executed: list[dict] = []
            self._refusals: list[str] = []
            # What the model has been shown in this case, for citations: source -> ledger entry.
            self._seen: dict[str, dict] = {}
            source = ticket_source(case["case_id"])
            self._seen[source] = self._record("observation", RUNTIME, {
                "event": "ticket_received", "customer_id": case["customer_id"], "message": case["message"],
            }, [{"source": source, "locator": "message"}])

    def record_model_call(self, info: dict) -> None:
        """One entry per model response, including tool calls the framework cannot dispatch."""
        with self._lock:
            self._record("observation", f"model:{info['model_returned'] or 'unknown'}",
                         {"event": "model_response", **info})

    def finish_case(self, ended_because: str, refused_request_bytes: Optional[int] = None) -> dict:
        """Write the terminal record, commit the delta to the custodian, return a summary.

        ``refused_request_bytes`` is the size of the request that a limit kept from being sent. With it
        the reason can be computed again from the ledger.
        """
        with self._lock:
            closed_by = "runtime" if self._claimed is None else "agent"
            self._record("observation", RUNTIME, {
                "event": "case_closed", "closed_by": closed_by, "ended_because": ended_because,
                "claimed_outcome": self._claimed, "receipt_ids": [r["receipt_id"] for r in self._executed],
                "executed_minor": sum(r["amount_minor"] for r in self._executed),
                **({} if refused_request_bytes is None else {"refused_request_bytes": refused_request_bytes}),
            })
            with self._timed("custody_commit"):
                commit = self._custody.commit_file(self._ledger_path, self._ledger_id)
            summary = {
                "closed_by": closed_by, "ended_because": ended_because, "claimed_outcome": self._claimed,
                "refusals": self._refusals, "ledger_entries": self._appends,
                "custody_entries_committed": commit.entries - commit.from_entries, "seconds": dict(self._timings),
                "gateway_round_trips": self._gateway.round_trips,
            }
            self._gateway.round_trips = []
            self._case = None
            return summary

    # ---------------------------------------------------------------- tools
    def dispatch(self, tool: str, arguments: Any) -> dict:
        """Handle one tool call exactly as the model wrote it. Nothing is dropped silently."""
        with self._lock:
            self._calls += 1
            call_id = f"{self._case['case_id']}-c{self._calls}"
            # Before anything is cut, recorded or sent on.
            arguments = self._redact(map_text(without_surrogates, arguments))
            tool = self._redact(without_surrogates(tool))
            if not isinstance(arguments, dict):
                return self._reject(call_id, tool, argument_problem(tool, None), argument_names=None,
                                    arguments_raw=raw_text(arguments))
            names = sorted(str(name)[:64] for name in arguments)[:20]
            problem = argument_problem(tool, names)
            if problem:
                return self._reject(call_id, tool, problem, argument_names=names, arguments_raw=raw_text(arguments))
            values = {name: bounded(value) for name, value in arguments.items()}
            return getattr(self, "_" + tool)(call_id, **values)

    def _reject(self, call_id: str, tool: str, problem: str, **details: Any) -> dict:
        """A refusal by this runtime, not by the gateway. It follows from recorded data alone."""
        self._refusals.append(f"runtime:{problem}")
        self._record("observation", RUNTIME, {"event": "proposal_rejected", "call_id": call_id,
                                              "tool": tool[:MAX_TEXT], "problem": problem, **details})
        return {"status": "rejected", "problem": problem}

    def _read(self, call_id: str, tool: str, source: str, arguments: dict) -> dict:
        self._record("tool_call", AGENT, {"tool": tool, "call_id": call_id, "args": arguments})
        with self._timed("gateway"):
            request = self._gateway.lookup if tool == "lookup_order" else self._gateway.policy
            statement = request(self._case["case_id"], call_id, **arguments)
        entry = self._record("tool_result", GATEWAY, {"tool": tool, "call_id": call_id, "statement": statement})
        result = statement["body"]["result"]
        self._seen[source or policy_source(result["policy_version"])] = entry
        return result

    def _lookup_order(self, call_id: str, order_id: Any) -> dict:
        return self._read(call_id, "lookup_order", order_source(order_id), {"order_id": order_id})

    def _get_refund_policy(self, call_id: str) -> dict:
        return self._read(call_id, "get_refund_policy", "", {})

    def _submit_refund(self, call_id: str, case_id: Any, order_id: Any, amount_minor: Any, currency: Any,
                       reason: Any) -> dict:
        action = make_action(case_id, order_id, amount_minor, currency)
        # Cite only what this case actually retrieved. It shows what was in front of the
        # model, not that the model used it.
        wanted = proposal_sources(self._case["case_id"], order_id, self._seen)
        self._record("decision", AGENT, {
            "proposal": "submit_refund", "call_id": call_id, "action": action, "action_digest": digest(action),
            "reason": reason, "not_retrieved": [s for s in wanted if s not in self._seen],
        }, [self._cite(s, self._seen[s]) for s in wanted if s in self._seen])
        problem = (refund_problem(action, self._case["case_id"], self._claimed is not None)
                   or grounding_problem(wanted, self._seen))
        if problem:
            return self._reject(call_id, "submit_refund", problem)

        self._accepted(call_id, action)
        case = self._case["case_id"]
        with self._timed("gateway"):
            statement = self._gateway.verdict(case, call_id, action)
        self._record("observation", GATEWAY, {"event": "policy_verdict", "call_id": call_id, "statement": statement})
        verdict, token = statement["body"], None
        if verdict["verdict"] == NEEDS_APPROVAL and not verdict["already_executed"]:
            token = self._held_token
            if token is None:
                return self._ask_approval(call_id, action, raw_text(reason))
        return self._execute(call_id, action, token)

    def _accepted(self, call_id: str, action: dict) -> None:
        """Called for each proposal that goes on to the gateway. Only TamperingRuntime does anything here."""

    def _ask_approval(self, call_id: str, action: dict, reason: str) -> dict:
        with self._timed("approval"):
            statement = self._gateway.approval(self._case["case_id"], call_id, action, reason)
        token, note = statement["body"]["token"], statement["body"]["note"]
        if token is None:
            return self._no_approval(call_id, statement)
        approved = token["decision"] == APPROVED
        self._record("human_approval", f"approver:{token['approver']}", {
            "call_id": call_id, "approved": approved, "statement": statement})
        if not approved:
            self._refusals.append("approver:denied")
            return {"status": "denied_by_approver", "note": note}
        self._held_token = token
        return {"status": "approved_not_executed", "note": note,
                "next_step": "Call submit_refund again with exactly the same arguments to execute it."}

    def _no_approval(self, call_id: str, statement: dict) -> dict:
        """The verdict asked for an approval, and the answer to the request for it is that none can be given."""
        raise GatewayError("the gateway asked for an approval and then said that none is needed")

    def _execute(self, call_id: str, action: dict, token: Optional[dict]) -> dict:
        self._record("tool_call", AGENT, {
            "tool": "execute_refund", "call_id": call_id, "action": action,
            "approval_nonce": token["nonce"] if token else None})
        with self._timed("gateway"):
            statement = self._gateway.refund(self._case["case_id"], call_id, action, token)
        self._record("tool_result", GATEWAY, {"tool": "execute_refund", "call_id": call_id, "statement": statement})
        result = statement["body"]
        if result["status"] == REFUSED:
            if token is not None:
                self._held_token = None  # a later attempt must obtain its own approval
            self._refusals.append("gateway:" + "+".join(result["reasons"]))
            return {"status": REFUSED, "reasons": result["reasons"]}
        if result["status"] == EXECUTED:
            self._executed.append(result["receipt"])
        return {"status": result["status"], "receipt_id": result["receipt"]["receipt_id"],
                "amount_minor": action["amount_minor"], "currency": action["currency"],
                **({"note": "This refund had already been executed; nothing new was paid."}
                   if result["status"] == ALREADY_EXECUTED else {})}

    def _close_case(self, call_id: str, case_id: Any, outcome: Any, reason: Any) -> dict:
        """Record the agent's own conclusion. The terminal record is written by ``finish_case``."""
        self._record("decision", AGENT, {
            "proposal": "close_case", "call_id": call_id, "given_case_id": case_id, "outcome": outcome,
            "reason": reason,
        }, [self._cite(s, e) for s, e in self._seen.items()])
        problem = close_problem(case_id, outcome, self._case["case_id"], self._claimed is not None)
        if problem:
            return self._reject(call_id, "close_case", problem)
        self._claimed = outcome
        return {"status": "closed"}
