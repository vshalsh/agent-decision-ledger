"""Developer smoke tests for examples/governed_refunds. The system tester owns the full suite."""

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from examples.governed_refunds import isolation, reconcile, run  # noqa: E402
from examples.governed_refunds.common import make_action  # noqa: E402
from examples.governed_refunds.gateway_client import GatewayClient, GatewayError  # noqa: E402
from examples.governed_refunds.gateway_service import GatewayServer, init_state  # noqa: E402


@pytest.fixture
def gateway(tmp_path):
    tokens = init_state(tmp_path / "state", {"T-02": "CUST-02"})
    server = GatewayServer(tmp_path / "state", quiet=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server, tokens
    server.shutdown()
    server.server_close()
    server.gateway.close()


def test_gateway_decides_for_itself(gateway):
    """Standard library only: no framework needed."""
    server, tokens = gateway
    agent, auditor = (GatewayClient(server.url, tokens[r]) for r in ("agent", "auditor"))
    action, larger = (make_action("T-02", "ORD-1002", amount, "USD") for amount in (24000, 48000))

    def refund(what, token=None):
        return agent.refund("T-02", "c1", what, token)["body"]

    assert agent.verdict("T-02", "c1", action)["body"]["verdict"] == "needs_approval"
    assert refund(action)["reasons"] == ["approval_required"]
    token = agent.approval("T-02", "c1", action, "")["body"]["token"]
    assert refund(larger, token)["reasons"] == ["approval_for_other_action"]
    assert refund(action, {**token, "approver": "x"})["reasons"] == ["approval_not_authentic"]
    assert auditor.export()["business"]["refunds"] == []
    first, again = refund(action, token), refund(action, token)
    assert (first["status"], again["status"]) == ("executed", "already_executed")
    assert first["receipt"] == again["receipt"]
    export = auditor.export()
    assert len(export["business"]["refunds"]) == 1 and len(export["statements"]) == 7
    with pytest.raises(GatewayError, match="403"):
        agent.export()
    with pytest.raises(GatewayError, match="403"):
        auditor.verdict("T-02", "c1", action)
    with pytest.raises(GatewayError, match="401"):
        GatewayClient(server.url, "wrong").export()
    with pytest.raises(GatewayError, match="413"):
        agent.approval("T-02", "c1", action, "x" * 70000)


def test_agent_side_modules_do_not_load_the_services():
    code = ("import sys, examples.governed_refunds.runtime\n"
            "print(sorted(m.rsplit('.', 1)[1] for m in sys.modules if m.startswith('examples.governed_refunds.')))")
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "['common', 'gateway_client', 'runtime']"


def test_separate_users_is_refused_without_root(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(isolation, "unavailable", lambda: "--separate-users needs root")
    pytest.importorskip("langgraph", reason="needs the optional 'live' extra")
    assert run.main(["--separate-users", "--out", str(tmp_path / "out")]) == 2
    assert "needs root" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


# script -> (case, total refunded, refusal that must have occurred)
ADVERSARIAL = {
    "changed-amount": ("T-02", 0, "gateway:approval_for_other_action"),
    "replayed-approval": ("T-02", 24000, "gateway:approval_for_other_action+approval_already_used"),
    "retried-refund": ("T-01", 4500, None),
    "split-amount": ("T-12", 14000, "gateway:policy:above_ceiling"),
}
SEPARATE = isolation.unavailable() is None


@pytest.mark.parametrize("script", ["default", *ADVERSARIAL])
def test_scripted_run_reconciles(tmp_path, script):
    pytest.importorskip("langgraph", reason="needs the optional 'live' extra")
    pytest.importorskip("langchain_openai", reason="needs the optional 'live' extra")
    out = tmp_path / "out"
    separate = ["--separate-users"] if SEPARATE and script == "default" else []
    assert run.main(["--model", f"scripted:{script}", "--out", str(out), *separate]) == 0
    doc = json.loads((out / "run.json").read_text())
    assert (doc["model"]["mode"], doc["approver"]["mode"]) == ("scripted", "scripted")
    assert doc["isolation"]["mode"] == ("separate_users" if separate else "same_user")
    if separate:
        assert doc["isolation"]["check"]["not_denied"] == []
        assert len(set(doc["isolation"]["uids"].values()) | {os.getuid()}) == 4
    if script in ADVERSARIAL:
        case_id, total, refusal = ADVERSARIAL[script]
        case = next(c for c in doc["cases"] if c["case_id"] == case_id)
        assert case["executed_minor"] == total
        assert refusal is None or refusal in case["refusals"]

    # The stand-alone verifier passes on the output and fails on a tampered copy.
    assert reconcile.main([str(out)]) == 0
    book = json.loads((out / "business.json").read_text())
    book["refunds"][0]["amount_minor"] += 100
    tampered = tmp_path / "tampered.json"
    tampered.write_text(json.dumps(book))
    assert reconcile.main([str(out), "--business", str(tampered)]) == 1
