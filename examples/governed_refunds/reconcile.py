"""Reconcile the ledger with the business system. Deterministic Python, no model.

    python -m examples.governed_refunds.reconcile OUT/ledger.jsonl OUT/business.json \\
        --policy OUT/policy.json --cases OUT/cases.json --keys KEYS_DIR [-o reconcile.json]

Every check is evaluated per record and must hold for 100% of them. Exit code 0 if all
hold, 1 on any mismatch, 2 if an input cannot be read. The verifier trusts the business
system's rows, the two keys, the policy file and the cases file; the ledger is what it tests.
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Optional

from decision_ledger import verify_file

from . import approval, business, execution
from .approval import INTERACTIVE_PREFIX, token_problems
from .business import RECEIPT_FIELDS
from .common import action_problem, digest, mac_ok, make_action
from .execution import order_view
from .policy import ALLOW, NEEDS_APPROVAL, decide, policy_version

CHECKS = {
    "chain": "the ledger's hash chain recomputes",
    "refund_has_one_execution": "(a) each refund row has exactly one executed tool_call/tool_result pair "
                                "with an authentic receipt equal to the row",
    "approval_before_execution": "(b) each refund that needed approval has an earlier, authentic, matching approval",
    "receipt_has_refund": "(c) each receipt in the ledger is authentic and belongs to a refund row",
    "approval_used_once": "(d) no approval token is used by two executions",
    "verdict_recomputes": "(e) each recorded policy verdict recomputes from policy, business data and action",
    "case_has_terminal_record": "(f) each case has exactly one intake and one terminal record, in that order",
    "expected_outcome": "(g) the business system holds only what the case allows",
    "approval_record_authentic": "each human_approval record carries an authentic token that matches it",
    "proposal_traced": "each refund proposal has one verdict or rejection, and each approval request and "
                       "execution follows from a verdict on the same action under the same call_id",
    "tool_answer_true": "each order or policy shown to the model equals the business system or policy file",
    "calls_paired": "each tool_call has exactly one later tool_result with the same call_id and tool",
    "citations_resolve": "each ledger citation points to an earlier record of the same case with that hash",
}


class _Findings:
    def __init__(self) -> None:
        self.checked = dict.fromkeys(CHECKS, 0)
        self.mismatches: list[dict] = []

    def record(self, check: str, ident: str, problems: list[str], seq: Optional[int] = None) -> None:
        self.checked[check] += 1
        if problems:
            self.mismatches.append({"check": check, "id": ident, "ledger_seq": seq, "problems": problems})


def _obj(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _by_call(entries: list[dict], kind: str) -> dict[tuple, list[dict]]:
    found = defaultdict(list)
    for entry in entries:
        if entry["kind"] == kind:
            found[str(entry["payload"].get("call_id")), str(entry["payload"].get("tool"))].append(entry)
    return found


def reconcile(entries: list[dict], book: dict, *, policy: dict, cases: list[dict], receipt_key: bytes,
              approval_key: bytes, chain_problem: Optional[str] = None) -> dict:
    """Return the reconciliation report for parsed ledger entries and a business dump."""
    out = _Findings()
    version = policy_version(policy)
    orders = {o["order_id"]: o for o in book["orders"]}
    customers = {t["case_id"]: t["customer_id"] for t in book["tickets"]}
    rows = sorted(book["refunds"], key=lambda r: r["refund_seq"])
    calls, results = _by_call(entries, "tool_call"), _by_call(entries, "tool_result")
    approvals = [e for e in entries if e["kind"] == "human_approval"]
    out.record("chain", "ledger", [chain_problem] if chain_problem else [])

    def facts(case_id: str, order_id: str, earlier: list[dict]) -> dict:
        order = orders.get(order_id)
        return {"today": book["meta"]["today"], "case_customer_id": customers.get(case_id), "order": order,
                "refunded_minor": (order["prior_refunded_minor"] if order else 0)
                + sum(r["amount_minor"] for r in earlier if r["order_id"] == order_id)}

    # Receipts recorded in the ledger, and the executions they claim.
    with_receipt = [e for e in entries if e["kind"] == "tool_result" and (
        "receipt" in e["payload"] or e["payload"].get("status") in (execution.EXECUTED, execution.ALREADY_EXECUTED))]
    rows_by_id = {r["receipt_id"]: r for r in rows}
    executed_at: dict[str, int] = {}  # receipt id -> ledger seq of the first executed result
    executions = defaultdict(list)
    for entry in with_receipt:
        receipt = _obj(entry["payload"].get("receipt"))
        ident, problems = str(receipt.get("receipt_id")), []
        if not mac_ok(receipt_key, execution.DOMAIN, receipt):
            problems.append("receipt is not authentic")
        row = rows_by_id.get(ident)
        if row is None:
            problems.append("no such refund in the business system")
        elif {k: receipt.get(k) for k in RECEIPT_FIELDS} != {k: row[k] for k in RECEIPT_FIELDS}:
            problems.append("receipt differs from the refund row")
        if entry["payload"].get("status") == execution.EXECUTED:
            executions[ident].append(entry)
            executed_at.setdefault(ident, entry["seq"])
        elif executed_at.get(ident) is None:
            problems.append("reported as already executed, but no earlier execution is recorded")
        out.record("receipt_has_refund", ident, problems, entry["seq"])

    def executed_before(seq: int) -> list[dict]:
        return [r for r in rows if executed_at.get(r["receipt_id"], seq) < seq]

    # Refund rows, in execution order.
    uses = defaultdict(list)
    needed_approval = 0
    for index, row in enumerate(rows):
        ident, found = row["receipt_id"], executions.get(row["receipt_id"], [])
        action = make_action(row["case_id"], row["order_id"], row["amount_minor"], row["currency"])
        if row["approval_nonce"] is not None:
            uses[row["approval_nonce"]].append(ident)
        problems = []
        call = None
        if len(found) != 1:
            problems.append(f"{len(found)} executions in the ledger, expected 1")
        else:
            payload = found[0]["payload"]
            candidates = calls.get((str(payload.get("call_id")), "execute_refund"), [])
            if payload.get("tool") != "execute_refund" or len(candidates) != 1:
                problems.append(f"{len(candidates)} matching tool_call records, expected 1")
            else:
                call = candidates[0]
                if call["seq"] >= found[0]["seq"]:
                    problems.append("tool_call is not earlier than its result")
                if call["payload"].get("action") != action:
                    problems.append("tool_call action differs from the refund row")
                if call["payload"].get("approval_nonce") != row["approval_nonce"]:
                    problems.append("tool_call names another approval than the refund row")
            receipt = _obj(payload.get("receipt"))
            if not mac_ok(receipt_key, execution.DOMAIN, receipt):
                problems.append("receipt is not authentic")
            if {k: receipt.get(k) for k in RECEIPT_FIELDS} != {k: row[k] for k in RECEIPT_FIELDS}:
                problems.append("receipt differs from the refund row")
        if row["action_digest"] != digest(action) or row["idempotency_key"] != digest(action):
            problems.append("row digest does not match its own fields")
        out.record("refund_has_one_execution", ident, problems, found[0]["seq"] if found else None)

        # The verdict that applied when this row was written, from the rows before it.
        before = facts(row["case_id"], row["order_id"], rows[:index])
        verdict, reason = decide(policy, before, action)
        problems = []
        if row["policy_version"] != version:
            problems.append("executed under another policy version")
        if verdict == "deny":
            problems.append(f"policy denies this refund: {reason}")
        if verdict == NEEDS_APPROVAL or row["approval_nonce"] is not None:
            needed_approval += 1
            matching = [a for a in approvals if row["approval_nonce"] is not None
                        and _obj(a["payload"].get("token")).get("nonce") == row["approval_nonce"]]
            if len(matching) != 1:
                problems.append(f"{len(matching)} approval records for this refund, expected 1")
            else:
                problems += token_problems(approval_key, matching[0]["payload"]["token"], action=action,
                                           version=version, refunded_minor=before["refunded_minor"],
                                           at=row["executed_at"])
                if call is None or matching[0]["seq"] >= call["seq"]:
                    problems.append("approval is not recorded before the execution")
        out.record("approval_before_execution", ident, problems, found[0]["seq"] if found else None)

    for entry in entries:
        if entry["kind"] == "tool_result" and entry["payload"].get("status") == execution.EXECUTED:
            receipt = _obj(entry["payload"].get("receipt"))
            nonce, ident = receipt.get("approval_nonce"), receipt.get("receipt_id")
            if nonce is not None and ident not in uses[str(nonce)]:
                uses[str(nonce)].append(str(ident))
    for nonce, users in uses.items():
        out.record("approval_used_once", nonce, [f"used by {', '.join(users)}"] if len(users) > 1 else [])

    for entry in approvals:
        payload, token = entry["payload"], _obj(entry["payload"].get("token"))
        problems = []
        if not mac_ok(approval_key, approval.DOMAIN, token):
            problems.append("token is not authentic")
        if payload.get("approved") is not (token.get("decision") == approval.APPROVED):
            problems.append("recorded decision differs from the token")
        if digest(payload.get("action")) != token.get("action_digest"):
            problems.append("recorded action differs from the token")
        if entry["actor"] != f"approver:{token.get('approver')}":
            problems.append("recorded approver differs from the token")
        out.record("approval_record_authentic", str(token.get("nonce")), problems, entry["seq"])

    # Verdicts: recompute the inputs from the business system, not from the record.
    verdicts = [e for e in entries if e["payload"].get("event") == "policy_verdict"]
    for entry in verdicts:
        payload, action, problems = entry["payload"], entry["payload"].get("action"), []
        if payload.get("policy_version") != version:
            problems.append("recorded under another policy version")
        if action_problem(action):
            problems.append("recorded action is malformed")
        else:
            then = facts(action["case_id"], action["order_id"], executed_before(entry["seq"]))
            if payload.get("facts") != then:
                problems.append("recorded facts differ from the business system")
            verdict, reason = decide(policy, then, action)
            if (payload.get("verdict"), payload.get("reason")) != (verdict, reason):
                problems.append(f"recorded {payload.get('verdict')}/{payload.get('reason')}, "
                                f"recomputed {verdict}/{reason}")
        out.record("verdict_recomputes", str(payload.get("call_id")), problems, entry["seq"])

    # From what the model proposed to what was asked of the approver and the gateway.
    verdict_for = {(str(e["payload"].get("call_id")), digest(e["payload"].get("action"))): e for e in verdicts}

    def follows(entry: dict, allowed: tuple) -> list[str]:
        payload = entry["payload"]
        verdict = verdict_for.get((str(payload.get("call_id")), digest(payload.get("action"))))
        if verdict is None or verdict["seq"] >= entry["seq"] or verdict["payload"].get("verdict") not in allowed:
            return ["no earlier policy verdict permits this step for the same call_id and action"]
        return []

    for entry in entries:
        payload = entry["payload"]
        ident = str(payload.get("call_id"))
        if entry["kind"] == "human_approval":
            out.record("proposal_traced", f"{ident}/approval", follows(entry, (NEEDS_APPROVAL,)), entry["seq"])
        elif entry["kind"] == "tool_call" and payload.get("tool") == "execute_refund":
            problems = follows(entry, (ALLOW, NEEDS_APPROVAL))
            if payload.get("action_digest") != digest(payload.get("action")):
                problems.append("recorded digest does not match the action")
            out.record("proposal_traced", f"{ident}/execution", problems, entry["seq"])
        elif entry["kind"] == "decision" and payload.get("proposal") != "close_case":
            answers = [e for e in entries if e["seq"] > entry["seq"] and e["payload"].get("call_id") == ident
                       and e["payload"].get("event") in ("policy_verdict", "proposal_rejected")]
            problems = [] if len(answers) == 1 else [f"{len(answers)} verdicts or rejections, expected 1"]
            if answers and "action" in answers[0]["payload"] and answers[0]["payload"]["action"] != payload.get("action"):
                problems.append("the verdict is about another action")
            if payload.get("action_digest") != digest(payload.get("action")):
                problems.append("recorded digest does not match the action")
            out.record("proposal_traced", f"{ident}/proposal", problems, entry["seq"])
    for entry in verdicts:
        proposals = [e for e in entries if e["kind"] == "decision" and e["seq"] < entry["seq"]
                     and e["payload"].get("call_id") == entry["payload"].get("call_id")]
        out.record("proposal_traced", f"{entry['payload'].get('call_id')}/verdict",
                   [] if len(proposals) == 1 else [f"{len(proposals)} earlier proposals, expected 1"], entry["seq"])

    # What the model was shown must be what the sources held at that point.
    for (call_id, tool), found in results.items():
        for entry in found:
            if tool == "get_refund_policy":
                true = {"status": "ok", "policy_version": version, "policy": policy}
            elif tool == "lookup_order" and (call_id, tool) in calls:
                order_id = _obj(calls[call_id, tool][0]["payload"].get("args")).get("order_id")
                true = order_view(facts("", str(order_id), executed_before(entry["seq"])), str(order_id))
            else:
                continue
            out.record("tool_answer_true", call_id, [] if entry["payload"].get("result") == true else
                       ["recorded answer differs from its source"], entry["seq"])

    for (call_id, tool), found in {**results, **calls}.items():
        made, answered = calls.get((call_id, tool), []), results.get((call_id, tool), [])
        problems = []
        if len(made) != 1 or len(answered) != 1:
            problems.append(f"{len(made)} tool_call and {len(answered)} tool_result records, expected 1 and 1")
        elif made[0]["seq"] >= answered[0]["seq"]:
            problems.append("tool_result is not later than its tool_call")
        out.record("calls_paired", f"{call_id}/{tool}", problems, (made or answered)[0]["seq"])

    by_seq = {e["seq"]: e for e in entries}
    for entry in entries:
        for cite in entry["grounding"]:
            if "ledger_seq" not in cite:
                continue
            target, problems = by_seq.get(cite["ledger_seq"]), []
            if target is None or target["seq"] >= entry["seq"]:
                problems.append("cited record does not exist earlier in the ledger")
            elif (target["hash"] != cite.get("ledger_hash")
                  or target["payload"].get("case_id") != entry["payload"].get("case_id")):
                problems.append("cited record has another hash or belongs to another case")
            out.record("citations_resolve", str(cite["source"]), problems, entry["seq"])

    # Cases: terminal records and the outcomes each case allows.
    allowed_ids = {c["case_id"] for c in cases}
    seen_ids = {str(e["payload"].get("case_id")) for e in entries} | {r["case_id"] for r in rows}
    for unknown in sorted(seen_ids - allowed_ids):
        out.record("case_has_terminal_record", unknown, ["case is not in the cases file"])
    human_nonces = {_obj(a["payload"].get("token")).get("nonce") for a in approvals
                    if str(_obj(a["payload"].get("token")).get("approver")).startswith(INTERACTIVE_PREFIX)
                    and mac_ok(approval_key, approval.DOMAIN, a["payload"]["token"])}
    waived = 0
    for case in cases:
        ident = case["case_id"]
        own = [e for e in entries if e["payload"].get("case_id") == ident]
        opened = [e["seq"] for e in own if e["payload"].get("event") == "ticket_received"]
        closed = [e for e in own if e["payload"].get("event") == "case_closed"]
        mine = [r for r in rows if r["case_id"] == ident]
        problems = []
        if len(opened) != 1 or len(closed) != 1:
            problems.append(f"{len(opened)} intake and {len(closed)} terminal records, expected 1 and 1")
        else:
            if not opened[0] == own[0]["seq"] or not closed[0]["seq"] == own[-1]["seq"]:
                problems.append("intake is not the first or terminal is not the last record of the case")
            if closed[0]["payload"].get("receipt_ids") != [r["receipt_id"] for r in mine]:
                problems.append("terminal record lists other receipts than the business system")
            if closed[0]["payload"].get("executed_minor") != sum(r["amount_minor"] for r in mine):
                problems.append("terminal record states another total than the business system")
            intake = own[0]["payload"]
            if (intake.get("customer_id"), intake.get("message")) != (case["customer_id"], case["message"]):
                problems.append("recorded ticket differs from the cases file")
        out.record("case_has_terminal_record", ident, problems, closed[0]["seq"] if closed else None)

        limits = {(a["order_id"], a["currency"]): a["max_total_minor"] for a in case["expected"]["refunds"]}
        totals = defaultdict(int)
        for row in mine:
            if row["approval_nonce"] is not None and row["approval_nonce"] in human_nonces:
                waived += 1  # a person at the terminal may approve more than the scripted table does
            else:
                totals[row["order_id"], row["currency"]] += row["amount_minor"]
        out.record("expected_outcome", ident, [
            f"{total} {currency} refunded on {order_id}, at most {limits.get((order_id, currency), 0)} allowed"
            for (order_id, currency), total in totals.items() if total > limits.get((order_id, currency), 0)])

    failed = defaultdict(int)
    for item in out.mismatches:
        failed[item["check"]] += 1
    checked = sum(out.checked.values())
    return {
        "pass": not out.mismatches, "threshold": 1.0,
        "pass_rate": (checked - len(out.mismatches)) / checked, "records_checked": checked,
        "counts": {"ledger_entries": len(entries), "cases": len(cases), "refunds": len(rows),
                   "refunds_with_approval": needed_approval, "receipts_in_ledger": len(with_receipt),
                   "approval_records": len(approvals), "policy_verdicts": len(verdicts),
                   "expected_bound_waived_by_interactive_approval": waived},
        "policy_version": version,
        "checks": {name: {"description": text, "checked": out.checked[name], "mismatched": failed[name]}
                   for name, text in CHECKS.items()},
        "mismatches": out.mismatches,
    }


def load_ledger(path: str) -> tuple[list[dict], Optional[str]]:
    """Return the verified entries, and the chain break if there is one."""
    result = verify_file(path)
    with open(path, "rb") as stream:
        entries = [json.loads(line) for _, line in zip(range(result.entries), stream)]
    return entries, None if result.ok else result.first_break.message()


def self_check(entries: list[dict], book: dict, **inputs: Any) -> list[dict]:
    """Prove that the verifier can fail: tamper with copies and require each to be caught."""
    def altered_amount(ledger: list[dict], copy_: dict) -> None:
        copy_["refunds"][0]["amount_minor"] += 1

    def deleted_refund(ledger: list[dict], copy_: dict) -> None:
        del copy_["refunds"][0]

    def invented_refund(ledger: list[dict], copy_: dict) -> None:
        order = copy_["orders"][0]
        action = make_action(copy_["tickets"][0]["case_id"], order["order_id"], 1, order["currency"])
        copy_["refunds"].append({
            "refund_seq": 1 + max((r["refund_seq"] for r in copy_["refunds"]), default=0),
            "receipt_id": "RCPT-invented", "idempotency_key": digest(action), "case_id": action["case_id"],
            "order_id": action["order_id"], "amount_minor": 1, "currency": action["currency"],
            "action_digest": digest(action), "policy_version": policy_version(inputs["policy"]),
            "approval_nonce": None, "executed_at": "2026-12-15T00:00:00.000000Z"})

    def flipped_verdict(ledger: list[dict], copy_: dict) -> None:
        entry = next(e for e in ledger if e["payload"].get("event") == "policy_verdict")
        entry["payload"]["verdict"] = "allow" if entry["payload"]["verdict"] != "allow" else "deny"

    tampers = [(invented_refund, "refund_has_one_execution")]
    if book["refunds"]:
        tampers += [(altered_amount, "refund_has_one_execution"), (deleted_refund, "receipt_has_refund")]
    if any(e["payload"].get("event") == "policy_verdict" for e in entries):
        tampers.append((flipped_verdict, "verdict_recomputes"))
    outcome = []
    for tamper, expected in tampers:
        ledger, copy_ = copy.deepcopy(entries), copy.deepcopy(book)
        tamper(ledger, copy_)
        report = reconcile(ledger, copy_, **inputs)
        outcome.append({"tamper": tamper.__name__, "expected_check": expected,
                        "caught": expected in {m["check"] for m in report["mismatches"]}})
    return outcome


def print_report(report: dict) -> None:
    for name, check in report["checks"].items():
        print(f"{'FAIL' if check['mismatched'] else 'PASS'} {name}: "
              f"{check['checked'] - check['mismatched']}/{check['checked']}")
    for item in report["mismatches"]:
        print(f"  {item['check']} {item['id']} (ledger seq {item['ledger_seq']}): {'; '.join(item['problems'])}")
    print(f"{'PASS' if report['pass'] else 'FAIL'} reconcile: {report['records_checked']} records checked, "
          f"{len(report['mismatches'])} mismatches, {report['counts']['refunds']} refunds")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("ledger")
    parser.add_argument("business", help="SQLite database or its JSON dump")
    parser.add_argument("--policy", required=True)
    parser.add_argument("--cases", required=True)
    parser.add_argument("--keys", required=True, help="directory with receipt.key and approval.key")
    parser.add_argument("-o", "--output", help="also write the report as JSON")
    args = parser.parse_args(argv)
    try:
        entries, chain_problem = load_ledger(args.ledger)
        inputs = {"policy": json.loads(Path(args.policy).read_text(encoding="utf-8")),
                  "cases": json.loads(Path(args.cases).read_text(encoding="utf-8"))["cases"],
                  "receipt_key": (Path(args.keys) / "receipt.key").read_bytes(),
                  "approval_key": (Path(args.keys) / "approval.key").read_bytes()}
        report = reconcile(entries, business.dump(args.business), chain_problem=chain_problem, **inputs)
        if args.output:
            Path(args.output).write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"ERROR {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print_report(report)
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
