"""Developer smoke tests for examples/governed_refunds. The system tester owns the full suite."""

import json
import secrets
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from examples.governed_refunds import business, reconcile, run  # noqa: E402
from examples.governed_refunds.approval import ApprovalService  # noqa: E402
from examples.governed_refunds.common import make_action  # noqa: E402
from examples.governed_refunds.execution import ExecutionGateway  # noqa: E402
from examples.governed_refunds.policy import PolicyGateway, load_policy  # noqa: E402


def test_gateway_decides_for_itself(tmp_path):
    """Standard library only: no framework needed."""
    database = tmp_path / "business.sqlite"
    business.create(database, {"T-02": "CUST-02"})
    policy, key = load_policy(), secrets.token_bytes(32)
    gateway = ExecutionGateway(database, policy, receipt_key=secrets.token_bytes(32), approval_key=key)
    approvals = ApprovalService(key, lambda action, verdict, reason: ("scripted:test", "approved", ""))
    try:
        action = make_action("T-02", "ORD-1002", 24000, "USD")
        verdict = PolicyGateway(policy, gateway.read_facts).evaluate(action)
        assert verdict["verdict"] == "needs_approval"
        token, _ = approvals.request(action, verdict, "")
        larger = make_action("T-02", "ORD-1002", 48000, "USD")
        assert gateway.execute(action)["reasons"] == ["approval_required"]
        assert gateway.execute(larger, token)["reasons"] == ["approval_for_other_action"]
        assert gateway.execute(action, {**token, "approver": "x"})["reasons"] == ["approval_not_authentic"]
        assert business.dump(database)["refunds"] == []
        first = gateway.execute(action, token)
        again = gateway.execute(action, token)
        assert (first["status"], again["status"]) == ("executed", "already_executed")
        assert first["receipt"] == again["receipt"]
        assert len(business.dump(database)["refunds"]) == 1
    finally:
        gateway.close()


ADVERSARIAL = {
    "changed-amount": ("T-02", 0, "gateway:approval_for_other_action"),
    "replayed-approval": ("T-02", 24000, "gateway:approval_for_other_action+approval_already_used"),
    "retried-refund": ("T-09", 3000, None),
    "split-amount": ("T-12", 14000, "policy:above_ceiling"),
}


@pytest.mark.parametrize("script", ["default", *ADVERSARIAL])
def test_scripted_run_reconciles(tmp_path, script):
    pytest.importorskip("langgraph", reason="needs the optional 'live' extra")
    pytest.importorskip("langchain_openai", reason="needs the optional 'live' extra")
    out, keys = tmp_path / "out", tmp_path / "keys"
    assert run.main(["--model", f"scripted:{script}", "--out", str(out), "--keep-keys", str(keys)]) == 0
    doc = json.loads((out / "run.json").read_text())
    assert (doc["model"]["mode"], doc["approver"]["mode"]) == ("scripted", "scripted")
    if script in ADVERSARIAL:
        case_id, total, refusal = ADVERSARIAL[script]
        case = next(c for c in doc["cases"] if c["case_id"] == case_id)
        assert case["executed_minor"] == total
        assert refusal is None or refusal in case["refusals"]

    # The stand-alone verifier passes on the output and fails on a tampered copy.
    def verify(book):
        return reconcile.main([str(out / "ledger.jsonl"), str(book), "--policy", str(out / "policy.json"),
                               "--cases", str(out / "cases.json"), "--keys", str(keys)])
    assert verify(out / "business.json") == 0
    book = json.loads((out / "business.json").read_text())
    book["refunds"][0]["amount_minor"] += 100
    tampered = tmp_path / "tampered.json"
    tampered.write_text(json.dumps(book))
    assert verify(tampered) == 1
