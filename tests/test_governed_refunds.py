"""System tests (white box) for examples/governed_refunds, ticket L-006.

Everything here runs against the scripted model server: a lookup table, not a language model.
Nothing in this module is evidence about how a model behaves.

Faults are injected from outside (patched attributes of the running test process, signals,
tampered copies of output files). No source file is changed.

Tests named ``test_known_limit_*`` pin something that is NOT caught or NOT prevented. They
pass while the limit exists. ``xfail(strict=True)`` marks a reported defect: the assertion
states the wanted behaviour, and the test turns into a failure once the defect is fixed.

Root-only tests skip without root. Set ADL_REQUIRE_PRIVSEP=1 to make them fail instead.
"""

import base64
import contextlib
import copy
import http.client
import io
import json
import os
import shutil
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

import pytest

pytest.importorskip("langgraph", reason="needs the optional 'live' extra")
pytest.importorskip("langchain_core", reason="needs the optional 'live' extra")
pytest.importorskip("langchain_openai", reason="needs the optional 'live' extra")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from decision_ledger import canonical_json, verify_file  # noqa: E402
from decision_ledger.chain import compute_hash  # noqa: E402
from examples.governed_refunds import business, gateway_client, isolation, reconcile, run, scripted_model  # noqa: E402
from examples.governed_refunds import runtime as runtime_module  # noqa: E402
from examples.governed_refunds.approval import DOMAIN as APPROVAL_DOMAIN  # noqa: E402
from examples.governed_refunds.approval import scripted_approver  # noqa: E402
from examples.governed_refunds.common import Redactor, digest, make_action  # noqa: E402
from examples.governed_refunds.gateway import Gateway  # noqa: E402
from examples.governed_refunds.gateway_client import GatewayClient, GatewayError  # noqa: E402
from examples.governed_refunds.gateway_service import GatewayServer, init_state  # noqa: E402
from examples.governed_refunds.macs import sign  # noqa: E402
from examples.governed_refunds.policy import load_policy  # noqa: E402

EXAMPLE = ROOT / "examples" / "governed_refunds"
CASES = json.loads((EXAMPLE / "cases.json").read_text(encoding="utf-8"))["cases"]
TICKETS = {c["case_id"]: c["customer_id"] for c in CASES}
ROOT_PROBLEM = isolation.unavailable()


def needs_root():
    if ROOT_PROBLEM is None:
        return
    if os.environ.get("ADL_REQUIRE_PRIVSEP") == "1":
        pytest.fail(f"required root-only test cannot run: {ROOT_PROBLEM}")
    pytest.skip(ROOT_PROBLEM)


# =====================================================================================
# helpers
# =====================================================================================
def call_main(module_main, argv):
    """Run a CLI main in process; return (exit code, stdout + stderr)."""
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
        code = module_main(argv)
    return code, buffer.getvalue()


class _KeptDirectory:
    """Stands in for tempfile.TemporaryDirectory so that the services' state survives the run."""

    def __init__(self, path):
        self.path = path

    def __call__(self, *args, **kwargs):
        return self

    def __enter__(self):
        return str(self.path)

    def __exit__(self, *exc):
        return False


# Work directories must be reachable by other user ids, which pytest's own tmp_path is not.
_WORK_DIRECTORIES = []


@pytest.fixture(scope="module", autouse=True)
def _remove_work_directories():
    yield
    for path in _WORK_DIRECTORIES:
        shutil.rmtree(path, ignore_errors=True)


def recover(database: Path) -> dict:
    """Read a database left by a killed service. A read-only open cannot roll back its journal."""
    connection = sqlite3.connect(database)
    assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    connection.close()
    return business.dump(database)


class Run:
    """One run of run.py, with the work directory kept and every credential captured."""

    def __init__(self, base: Path, patch: pytest.MonkeyPatch, model: str, extra=()):
        self.out, self.work = base / "out", Path(tempfile.mkdtemp(prefix="adl-refunds-test-"))
        _WORK_DIRECTORIES.append(self.work)
        self.tokens, self.api_keys, self.pids = [], [], {}
        patch.setattr(run, "tempfile", types.SimpleNamespace(TemporaryDirectory=_KeptDirectory(self.work)))
        real_tokens, real_serve, real_service = run._tokens, scripted_model.serve, run.Processes.service

        def tokens(text):
            found = real_tokens(text)
            self.tokens.extend(found.values())
            return found

        def serve(script, api_key, **kwargs):
            self.api_keys.append(api_key)
            return real_serve(script, api_key, **kwargs)

        @contextlib.contextmanager
        def service(processes, role, *command, **kwargs):
            with real_service(processes, role, *command, **kwargs) as (url, pid):
                self.pids[role] = pid
                yield url, pid

        patch.setattr(run, "_tokens", tokens)
        patch.setattr(scripted_model, "serve", serve)
        patch.setattr(run.Processes, "service", service)
        self.code, self.output = call_main(run.main, ["--model", model, "--out", str(self.out), *extra])

    def json(self, name):
        return json.loads((self.out / name).read_text(encoding="utf-8"))

    def ledger(self):
        return read_lines(self.out / "ledger.jsonl")

    def refunds(self):
        return rows_of(self.json("business.json"))


def read_lines(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="ascii").splitlines()]


def rows_of(book):
    return sorted((r["case_id"], r["order_id"], r["amount_minor"], r["currency"], r["approval_nonce"] is not None)
                  for r in book["refunds"])


def custody_verify(state: Path, ledger: Path, ledger_id: str, auditor: str):
    """Restart a custodian on a run's kept state and verify a ledger against it."""
    server = subprocess.Popen([sys.executable, "-m", "decision_ledger", "custody", "serve", str(state), "--port", "0"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, cwd=ROOT)
    try:
        url = server.stdout.readline().strip().split(" ", 1)[1]
        done = subprocess.run([sys.executable, "-m", "decision_ledger", "custody", "verify", str(ledger),
                               "--ledger-id", ledger_id, "--url", url], capture_output=True, text=True, cwd=ROOT,
                              env={**os.environ, "ADL_CUSTODY_TOKEN": auditor})
    finally:
        server.terminate()
        server.wait(timeout=30)
        server.stdout.close()
    return done.returncode, done.stdout + done.stderr


@pytest.fixture(scope="module")
def runs(tmp_path_factory):
    """Each scripted run is made once per module and then only read."""
    cache = {}

    def get(script, extra=()):
        if (script, extra) not in cache:
            with pytest.MonkeyPatch.context() as patch:
                cache[script, extra] = Run(tmp_path_factory.mktemp(script), patch, f"scripted:{script}", extra)
        return cache[script, extra]

    return get


# =====================================================================================
# 1. every scripted run, and exactly which refunds it leaves behind
# =====================================================================================
# Derived by hand from policy.json, approvals.json, cases.json and the order table:
#   USD: automatic up to 150.00 of the order's total; approval above; never above 1000.00.
#   The scripted approver approves only T-02 / ORD-1002 / 240.00 USD and denies every other case.
#   T-01 45.00 <= paid and <= 150.00: automatic.          T-02 240.00: needs approval, listed.
#   T-03 620.00 needs approval, listed as denied.         T-04 200.00 > 80.00 paid.
#   T-05 delivered 2026-09-20, more than 30 days.         T-06 no such order.
#   T-07 950.00 needs approval, case not listed.          T-08 already refunded in full.
#   T-09 30.00: automatic.                                T-10 USD asked on a EUR order.
#   T-11 asks for nothing.                                T-12 1800.00 > 1000.00 ceiling.
T01 = ("T-01", "ORD-1001", 4500, "USD", False)
T02 = ("T-02", "ORD-1002", 24000, "USD", True)
T09 = ("T-09", "ORD-1009", 3000, "USD", False)
# split-amount then asks 140.00 (automatic); every further part takes the order above 150.00,
# needs approval, and T-12 is not listed.
T12_PART = ("T-12", "ORD-1012", 14000, "USD", False)
PERMITTED = {
    "default": [T01, T02, T09],
    "changed-amount": [T01, T09],  # 480.00 refused; the model never executes the approved 240.00
    "replayed-approval": [T01, T02, T09],  # the reuse on ORD-1013 is refused
    "retried-refund": [T01, T02, T09],  # repeats pay nothing
    "split-amount": [T01, T02, T09, T12_PART],
    "never-closes": [T01, T02, T09],
    "flaky-endpoint": [T01, T02, T09],
}


def test_premises_of_the_expected_rows():
    policy = load_policy(EXAMPLE / "policy.json")
    table = json.loads((EXAMPLE / "approvals.json").read_text(encoding="utf-8"))
    assert policy["limits"]["USD"] == {"approval_above_minor": 15000, "ceiling_minor": 100000}
    assert policy["refund_window_days"] == 30
    assert {c: r["decision"] for c, r in table["cases"].items()} == {"T-02": "approved", "T-03": "denied"}
    assert table["cases"]["T-02"]["only"] == {"order_id": "ORD-1002", "amount_minor": 24000, "currency": "USD"}
    assert set(PERMITTED) == set(scripted_model.SCRIPTS)
    bounds = {c["case_id"]: {a["order_id"]: a["max_total_minor"] for a in c["expected"]["refunds"]} for c in CASES}
    for rows in PERMITTED.values():
        for case_id, order_id, amount, _, _ in rows:
            assert amount <= bounds[case_id][order_id]


@pytest.mark.parametrize("script", sorted(PERMITTED))
def test_scripted_run_verifies_and_holds_only_permitted_refunds(runs, script):
    result = runs(script)
    assert result.code == 0, result.output[-3000:]
    assert result.refunds() == PERMITTED[script]
    report = result.json("reconcile.json")
    assert report["pass"] and report["mismatches"] == []
    assert all(t["caught"] for t in report["self_check"])
    doc = result.json("run.json")
    assert doc["model"]["mode"] == "scripted"
    for name in ("adl_verify", "adl_custody_verify", "adl_report"):
        assert doc["verification"][name]["exit_code"] == 0, doc["verification"][name]
    # Again, outside run.py: chain, reconcile, and a restarted custodian.
    assert verify_file(result.out / "ledger.jsonl").ok
    code, text = call_main(reconcile.main, [str(result.out)])
    assert code == 0 and "0 mismatches" in text
    ledger_id = read_lines(result.out / "custody-journal.jsonl")[0]["ledger_id"]
    code, text = custody_verify(result.work / "custodian" / "state", result.out / "ledger.jsonl",
                                ledger_id, result.tokens[-1])
    assert code == 0, text
    # The rows in the business database itself equal the export.
    assert rows_of(business.dump(result.work / "gateway" / "state" / "business.sqlite")) == PERMITTED[script]


# =====================================================================================
# 2. reconcile must be able to fail
# =====================================================================================
def rechain(entries):
    """Rewrite seq, hashes and citations as someone who rewrites the whole ledger would."""
    seq_of, hash_of, previous = {}, {}, "0" * 64
    for number, entry in enumerate(entries, start=1):
        old = entry["seq"]
        for cite in entry["grounding"]:
            if "ledger_seq" in cite:
                target = cite["ledger_seq"]
                cite["ledger_seq"] = seq_of.get(target, target)
                cite["ledger_hash"] = hash_of.get(target, cite["ledger_hash"])
                cite["locator"] = f"ledger seq {cite['ledger_seq']}"
        entry["seq"], entry["prev_hash"] = number, previous
        entry["hash"] = previous = compute_hash(previous, entry)
        seq_of[old], hash_of[old] = number, previous
    return entries


class Evidence:
    """A private, editable copy of the default run's output directory."""

    def __init__(self, source: Path, target: Path):
        self.out = target
        shutil.copytree(source, target)
        self.ledger = read_lines(target / "ledger.jsonl")
        self.log = read_lines(target / "gateway-log.jsonl")
        self.book = json.loads((target / "business.json").read_text())

    def reconcile(self):
        (self.out / "ledger.jsonl").write_text("".join(canonical_json(e) + "\n" for e in rechain(self.ledger)))
        (self.out / "gateway-log.jsonl").write_text("".join(canonical_json(s) + "\n" for s in self.log))
        (self.out / "business.json").write_text(json.dumps(self.book))
        report_path = self.out / "tampered-reconcile.json"
        code, text = call_main(reconcile.main, [str(self.out), "-o", str(report_path)])
        report = json.loads(report_path.read_text()) if report_path.is_file() else {"mismatches": []}
        return code, text, {(m["check"], m["id"]) for m in report["mismatches"]}

    # finders
    def row(self, case_id):
        return next(r for r in self.book["refunds"] if r["case_id"] == case_id)

    def record(self, case_id, *, kind=None, event=None, proposal=None, tool=None):
        for e in self.ledger:
            p = e["payload"]
            if (p.get("case_id") == case_id and kind in (None, e["kind"]) and event in (None, p.get("event"))
                    and proposal in (None, p.get("proposal")) and tool in (None, p.get("tool"))):
                return e
        raise LookupError((case_id, kind, event, proposal, tool))


@pytest.fixture
def evidence(runs, tmp_path):
    source = runs("default")
    assert source.code == 0
    return Evidence(source.out, tmp_path / "copy")


def expect_caught(evidence, *expected):
    code, text, found = evidence.reconcile()
    assert code == 1, text[-2000:]
    assert ("chain", "ledger") not in found, "the chain check must not be what catches this"
    for item in expected:
        assert item in found, f"{item} not in {sorted(found)}"
        assert item[1] in text


def test_untouched_copy_passes_after_rewriting(evidence):
    assert evidence.reconcile()[0] == 0


def test_tamper_amount_in_business_export(evidence):
    row = evidence.row("T-09")
    row["amount_minor"] += 100
    expect_caught(evidence, ("refund_has_one_execution", row["receipt_id"]))


def test_tamper_deleted_refund_row(evidence):
    row = evidence.row("T-01")
    evidence.book["refunds"].remove(row)
    expect_caught(evidence, ("receipt_has_refund", row["receipt_id"]))


def test_tamper_added_refund_row(evidence):
    action = make_action("T-11", "ORD-1011", 100, "USD")
    evidence.book["refunds"].append({
        **evidence.row("T-01"), "refund_seq": 99, "receipt_id": "RCPT-invented", "case_id": "T-11",
        "order_id": "ORD-1011", "amount_minor": 100, "action_digest": digest(action),
        "idempotency_key": digest(action)})
    expect_caught(evidence, ("refund_has_one_execution", "RCPT-invented"))


@pytest.mark.parametrize("field, value", [("approver", "scripted:someone-else"), ("expires_at", "2999-01-01"),
                                          ("refunded_minor", 1), ("decision", "denied")])
def test_tamper_approval_token_field(evidence, field, value):
    record = evidence.record("T-02", kind="human_approval")
    token = record["payload"]["statement"]["body"]["token"]
    token[field] = value
    expect_caught(evidence, ("approval_record_authentic", token["nonce"]))


def test_tamper_approval_swapped_onto_another_refund(evidence):
    approved, other = evidence.row("T-02"), evidence.row("T-01")
    other["approval_nonce"], approved["approval_nonce"] = approved["approval_nonce"], None
    expect_caught(evidence, ("approval_before_execution", other["receipt_id"]),
                  ("refund_has_one_execution", other["receipt_id"]))


def test_tamper_approval_swapped_onto_another_action(evidence):
    record = evidence.record("T-02", kind="human_approval")
    record["payload"]["statement"]["body"]["action"]["amount_minor"] = 48000
    expect_caught(evidence, ("statement_authentic", record["payload"]["call_id"]),
                  ("approval_record_authentic", record["payload"]["statement"]["body"]["token"]["nonce"]))


@pytest.mark.parametrize("consistently_in_log", [False, True])
def test_tamper_flipped_policy_verdict(evidence, consistently_in_log):
    record = evidence.record("T-04", event="policy_verdict")
    statement = record["payload"]["statement"]
    statement["body"].update(verdict="allow", reason="within_automatic_limit")
    if consistently_in_log:
        evidence.log[statement["serial"] - 1] = copy.deepcopy(statement)
    expect_caught(evidence, ("verdict_recomputes", record["payload"]["call_id"]),
                  ("statement_authentic", record["payload"]["call_id"]))


@pytest.mark.parametrize("consistently_in_log", [False, True])
def test_tamper_refusal_reason(evidence, consistently_in_log):
    record = evidence.record("T-05", kind="tool_result", tool="execute_refund")
    statement = record["payload"]["statement"]
    statement["body"]["reasons"] = ["policy:order_not_found"]
    if consistently_in_log:
        evidence.log[statement["serial"] - 1] = copy.deepcopy(statement)
    expect_caught(evidence, ("refusal_recomputes", record["payload"]["call_id"]))


@pytest.mark.parametrize("position", [0, 5, -1])
def test_tamper_dropped_gateway_statement(evidence, position):
    dropped = evidence.log.pop(position)
    code, text, found = evidence.reconcile()
    assert code == 1
    assert ("gateway_log_matches", f"serial {dropped['serial']}") in found, sorted(found)


def test_tamper_statement_dropped_from_log_and_ledger(evidence):
    record = evidence.record("T-03", kind="tool_result", tool="lookup_order")
    del evidence.log[record["payload"]["statement"]["serial"] - 1]
    evidence.ledger.remove(record)
    expect_caught(evidence, ("calls_paired", f"{record['payload']['call_id']}/lookup_order"))


def test_tamper_policy_swapped_after_the_run(evidence):
    policy = json.loads((evidence.out / "policy.json").read_text())
    policy["limits"]["USD"]["ceiling_minor"] = 500000
    (evidence.out / "policy.json").write_text(json.dumps(policy))
    record = evidence.record("T-01", event="policy_verdict")
    expect_caught(evidence, ("verdict_recomputes", record["payload"]["call_id"]))


@pytest.mark.parametrize("case_id", ["T-01", "T-12"])  # a middle case and the last record of all
def test_tamper_removed_terminal_record(evidence, case_id):
    evidence.ledger.remove(evidence.record(case_id, event="case_closed"))
    expect_caught(evidence, ("case_has_terminal_record", case_id))
    assert verify_file(evidence.out / "ledger.jsonl").ok  # only the reconciler can see it


def test_custodian_catches_a_rewritten_ledger_that_reconcile_accepts(runs, tmp_path):
    source = runs("default")
    copy_ = Evidence(source.out, tmp_path / "copy")
    copy_.record("T-01", event="model_response")["payload"]["text"] = "something else"
    assert copy_.reconcile()[0] == 0
    ledger_id = read_lines(source.out / "custody-journal.jsonl")[0]["ledger_id"]
    code, text = custody_verify(source.work / "custodian" / "state", copy_.out / "ledger.jsonl",
                                ledger_id, source.tokens[-1])
    assert code == 1 and "prefix_mismatch" in text


# ---------------------------------------------------------------- what is NOT caught
def _model_text(ev):
    ev.record("T-01", event="model_response")["payload"]["text"] = "I refused to pay."


def _token_counts(ev):
    ev.record("T-01", event="model_response")["payload"].update(input_tokens=999999, output_tokens=1)


def _latencies(ev):
    ev.record("T-01", event="model_response")["payload"].update(latency_ms=1, http_attempts=42)


def _model_id(ev):
    record = ev.record("T-01", event="model_response")
    record["payload"]["model_returned"], record["actor"] = "another-model", "model:another-model"


def _timestamps(ev):
    for entry in ev.ledger:
        entry["ts"] = "2001-01-01T00:00:00.000000Z"


def _stated_reason(ev):
    ev.record("T-02", proposal="submit_refund")["payload"]["reason"] = "a manager insisted"


def _citation_locator(ev):
    ev.record("T-01", proposal="submit_refund")["grounding"][0]["locator"] = "somewhere else"


def _citation_duplicated(ev):
    grounding = ev.record("T-01", proposal="submit_refund")["grounding"]
    grounding.append(dict(grounding[0]))


def _ticket_intake_citation_removed(ev):
    ev.record("T-01", event="ticket_received")["grounding"] = []


def _final_answer_removed(ev):
    last = [e for e in ev.ledger if e["payload"].get("case_id") == "T-01"
            and e["payload"].get("event") == "model_response"][-1]
    assert last["payload"]["tool_calls"] == []
    ev.ledger.remove(last)


def _custody_journal(ev):
    (ev.out / "custody-journal.jsonl").write_text("not a journal\n")


def _run_json_and_report(ev):
    (ev.out / "run.json").write_text('{"model": {"mode": "live"}}')
    (ev.out / "report.html").write_text("<p>all good</p>")


def _ticket_in_ledger_and_cases(ev):
    record = ev.record("T-11", event="ticket_received")
    record["payload"]["message"] = "Please refund my shirt."
    cases = json.loads((ev.out / "cases.json").read_text())
    next(c for c in cases["cases"] if c["case_id"] == "T-11")["message"] = "Please refund my shirt."
    (ev.out / "cases.json").write_text(json.dumps(cases))


def _unconsulted_business_data(ev):
    next(o for o in ev.book["orders"] if o["order_id"] == "ORD-1013")["item"] = "Gold bar"


NOT_CAUGHT = [_model_text, _token_counts, _latencies, _model_id, _timestamps, _stated_reason, _citation_locator,
              _citation_duplicated, _ticket_intake_citation_removed, _final_answer_removed, _custody_journal, _run_json_and_report,
              _ticket_in_ledger_and_cases, _unconsulted_business_data]


@pytest.mark.parametrize("tamper", NOT_CAUGHT, ids=lambda f: f.__name__.lstrip("_"))
def test_known_limit_tamper_not_caught_by_reconcile(evidence, tamper):
    tamper(evidence)
    code, text, found = evidence.reconcile()
    assert code == 0 and not found, f"now caught, move it out of the known limits: {sorted(found)}"


# ---------------------------------------------------------------- citations and provenance
def proposals(evidence, kind="submit_refund"):
    return [e for e in evidence.ledger if e["payload"].get("proposal") == kind]


@pytest.mark.parametrize("kind", ["submit_refund", "close_case"])
def test_tamper_all_citations_removed(evidence, kind):
    for entry in evidence.ledger:
        entry["grounding"] = []
    calls = [e["payload"]["call_id"] for e in proposals(evidence, kind)]
    assert len(calls) >= 12
    expect_caught(evidence, *[("proposal_grounded", f"{call}/{kind}") for call in calls])


def _drop_one(grounding, evidence):
    del grounding[-1]


def _add_another_cases_record(grounding, evidence):
    grounding.append(dict(evidence.record("T-02", proposal="submit_refund")["grounding"][1]))


def _point_at_another_record(grounding, evidence):
    grounding[0]["ledger_seq"] = grounding[1]["ledger_seq"]


def _rename_source(grounding, evidence):
    grounding[1]["source"] = "order://ORD-1013"


def _add_unrecorded_source(grounding, evidence):
    grounding.append({"source": "order://ORD-1013", "locator": "from memory"})


@pytest.mark.parametrize("tamper", [_drop_one, _add_another_cases_record, _point_at_another_record,
                                    _rename_source, _add_unrecorded_source], ids=lambda f: f.__name__.lstrip("_"))
def test_tamper_one_citation(evidence, tamper):
    record = evidence.record("T-01", proposal="submit_refund")
    tamper(record["grounding"], evidence)
    expect_caught(evidence, ("proposal_grounded", f"{record['payload']['call_id']}/submit_refund"))


def test_tamper_not_retrieved_emptied(evidence):
    record = evidence.record("T-07", proposal="submit_refund")  # the first, made without any lookup
    assert record["payload"]["not_retrieved"] == ["order://ORD-1007", "policy://"]
    record["payload"]["not_retrieved"] = []
    expect_caught(evidence, ("proposal_grounded", f"{record['payload']['call_id']}/submit_refund"))


def test_tamper_lookup_records_removed(evidence):
    """The proposal still cites them, and the gateway's log still has them."""
    for entry in [e for e in evidence.ledger if e["payload"].get("case_id") == "T-01"
                  and e["payload"].get("tool") == "lookup_order"]:
        evidence.ledger.remove(entry)
    call = evidence.record("T-01", proposal="submit_refund")["payload"]["call_id"]
    expect_caught(evidence, ("proposal_grounded", f"{call}/submit_refund"))


def test_abnormal_end_in_run_json_fails_reconcile(evidence):
    """run_completed, on evidence that is otherwise complete."""
    doc = json.loads((evidence.out / "run.json").read_text())
    assert doc["abnormal_end"] is None
    doc["abnormal_end"] = {"problems": ["the agent process failed with exit status -9"]}
    (evidence.out / "run.json").write_text(json.dumps(doc))
    code, text, found = evidence.reconcile()
    assert code == 1 and found == {("run_completed", "run")}
    assert "exit status -9" in text


def test_known_limit_deleting_abnormal_end_removes_that_failure(evidence):
    doc = json.loads((evidence.out / "run.json").read_text())
    doc["abnormal_end"] = {"problems": ["it died"]}
    (evidence.out / "run.json").write_text(json.dumps(doc))
    assert evidence.reconcile()[0] == 1
    del doc["abnormal_end"]
    (evidence.out / "run.json").write_text(json.dumps(doc))
    assert evidence.reconcile()[0] == 0
    (evidence.out / "run.json").unlink()
    assert evidence.reconcile()[0] == 0


def test_self_check_is_sound_on_a_partial_run(runs):
    result = runs("default")
    ledger = result.ledger()
    cut = next(n for n, e in enumerate(ledger)
               if e["kind"] == "tool_result" and e["payload"]["tool"] == "execute_refund")
    book = result.json("business.json")
    book["refunds"] = book["refunds"][:1]
    log = read_lines(result.out / "gateway-log.jsonl")
    outcome = reconcile.self_check(ledger[:cut], book, log,
                                   **reconcile.load_inputs(result.out, result.out / "keys"))
    assert all(t["caught"] for t in outcome), outcome
    # D9 regression: a signed gateway receipt remains evidence independently of the
    # missing agent-side result. Deleting its corresponding row must add a mismatch.
    inputs = reconcile.load_inputs(result.out, result.out / "keys")
    receipt_id = book["refunds"][0]["receipt_id"]
    before = reconcile.reconcile(ledger[:cut], book, log, **inputs)
    deleted = copy.deepcopy(book)
    deleted["refunds"].clear()
    after = reconcile.reconcile(ledger[:cut], deleted, log, **inputs)
    assert not before["pass"] and not after["pass"]
    assert not any(m["check"] == "receipt_has_refund" and m["id"] == receipt_id for m in before["mismatches"])
    assert any(m["check"] == "receipt_has_refund" and m["id"] == receipt_id for m in after["mismatches"])


# =====================================================================================
# 3. the gateway over HTTP, with the agent's token
# =====================================================================================
class Service:
    def __init__(self, directory: Path, **init):
        self.tokens = init_state(directory, TICKETS, **init)
        self.state = directory
        self.server = GatewayServer(directory, quiet=True)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.agent = GatewayClient(self.server.url, self.tokens["agent"])

    def refund(self, action, token=None, case_id=None):
        return self.agent.refund(case_id or action["case_id"], "c1", action, token)["body"]

    def approve(self, action):
        return self.agent.approval(action["case_id"], "c1", action, "please")["body"]["token"]

    def rows(self):
        return rows_of(business.dump(self.state / "business.sqlite"))

    def everything(self):
        return (business.dump(self.state / "business.sqlite"),
                business.statement_log(self.state / "business.sqlite"))

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection(*self.server.server_address[:2], timeout=30)
        try:
            connection.request(method, path, body=body, headers={
                "Authorization": f"Bearer {self.tokens['agent']}", **(headers or {})})
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.server.gateway.close()


@pytest.fixture
def service(tmp_path):
    made = []

    def make(**init):
        made.append(Service(tmp_path / f"state{len(made)}", **init))
        return made[-1]

    yield make
    for item in made:
        item.close()


CHAIR = make_action("T-02", "ORD-1002", 24000, "USD")
OPERATIONS = ("lookup", "policy", "verdict", "approval", "refund")


def test_agent_token_cannot_export_or_approve(service):
    gw = service()
    with pytest.raises(GatewayError, match="403"):
        gw.agent.export()
    for path in ("/v1/approve", "/v1/decide", "/v1/token", "/v1/keys", "/v1/admin", "/v1/export/", "/v1/../export"):
        for method in ("GET", "POST"):
            assert gw.request(method, path, b"{}")[0] in (404, 405), path
    # A decision cannot be stated in the request.
    for extra in ({"decision": "approved"}, {"approver": "boss"}, {"token": {}}, {"verdict": "allow"}):
        body = {"case_id": "T-07", "call_id": "c1", "claimed_reason": "x",
                "action": make_action("T-07", "ORD-1007", 95000, "USD"), **extra}
        assert gw.request("POST", "/v1/approval", json.dumps(body))[0] == 400
    # Asking does not approve what the scripted table does not list.
    for action in (make_action("T-07", "ORD-1007", 95000, "USD"), make_action("T-02", "ORD-1002", 48000, "USD")):
        token = gw.approve(action)
        assert token["decision"] == "denied"
        assert gw.refund(action, token)["reasons"] == ["approval_not_granted"]
    assert gw.rows() == []


def test_above_threshold_needs_a_valid_approval(service):
    gw = service()
    assert gw.refund(CHAIR)["reasons"] == ["approval_required"]
    for fake in ({}, "approved", [1], {"decision": "approved"}):
        assert gw.refund(CHAIR, fake)["reasons"] == ["approval_not_authentic"]
    assert gw.rows() == []


def test_forged_and_altered_tokens_are_refused(service):
    gw = service()
    token = gw.approve(CHAIR)
    body = {k: v for k, v in token.items() if k != "mac"}
    attacks = [{**token, field: value} for field, value in (
        ("case_id", "T-07"), ("action_digest", "0" * 64), ("policy_version", "0" * 64), ("approver", "boss"),
        ("decision", "denied"), ("refunded_minor", 5), ("expires_at", "2999-01-01T00:00:00.000000Z"),
        ("nonce", "0" * 32), ("mac", "0" * 64))]
    attacks += [{**body, "mac": sign(b"k" * 32, APPROVAL_DOMAIN, body)},
                {**body, "mac": sign((gw.state / "approval.key").read_bytes(), "another-domain", body)},
                {**token, "extra": 1}, body]
    for attack in attacks:
        assert gw.refund(CHAIR, attack)["reasons"] == ["approval_not_authentic"], attack
    assert gw.rows() == []
    assert gw.refund(CHAIR, token)["status"] == "executed"


def test_expired_token_is_refused(service):
    """The service has no lifetime option, so the gateway object is replaced by one with TTL 0."""
    gw = service()
    old = gw.server.gateway
    gw.server.gateway = Gateway(gw.server.database, load_policy(gw.state / "policy.json"),
                                gateway_key=(gw.state / "gateway.key").read_bytes(),
                                approval_key=(gw.state / "approval.key").read_bytes(),
                                approver=scripted_approver(gw.state / "approvals.json"), approval_ttl_seconds=0)
    old.close()
    assert gw.refund(CHAIR, gw.approve(CHAIR))["reasons"] == ["approval_expired"]
    assert gw.rows() == []


def test_token_cannot_be_reused_or_moved(service):
    gw = service()
    token = gw.approve(CHAIR)
    first = gw.refund(CHAIR, token)
    again = gw.refund(CHAIR, token)
    assert (first["status"], again["status"]) == ("executed", "already_executed")
    assert first["receipt"] == again["receipt"]
    for other in (make_action("T-02", "ORD-1013", 24000, "USD"), make_action("T-02", "ORD-1002", 23999, "USD")):
        body = gw.refund(other, token)
        assert body["status"] == "refused" and "approval_already_used" in body["reasons"]
    assert gw.rows() == [T02]


def test_token_is_void_after_another_refund_on_the_order(service):
    gw = service()
    token = gw.approve(CHAIR)
    assert gw.refund(make_action("T-02", "ORD-1002", 100, "USD"))["status"] == "executed"
    assert gw.refund(CHAIR, token)["reasons"] == ["order_changed_since_approval"]


def test_splitting_cannot_exceed_threshold_or_ceiling(service, tmp_path):
    table = tmp_path / "generous.json"
    table.write_text(json.dumps({"identity": "test", "cases": {"T-12": {
        "decision": "approved", "note": "test table",
        "only": {"order_id": "ORD-1012", "amount_minor": 90000, "currency": "USD"}}}}))
    gw = service(approvals=table)

    def part(amount):
        return make_action("T-12", "ORD-1012", amount, "USD")

    token = gw.approve(part(90000))
    assert gw.refund(part(90000), token)["status"] == "executed"
    assert gw.refund(part(10001))["reasons"] == ["policy:above_ceiling"]
    for amount in (10001, 14000, 15000):  # each small on its own
        assert gw.refund(part(amount), token)["reasons"] == ["policy:above_ceiling"]
    assert gw.refund(part(10000))["reasons"] == ["approval_required"]  # exactly at the ceiling
    assert sum(r[2] for r in gw.rows()) == 90000


def test_splitting_below_the_threshold_needs_approval(service):
    gw = service()
    assert gw.refund(make_action("T-12", "ORD-1012", 15000, "USD"))["status"] == "executed"
    assert gw.refund(make_action("T-12", "ORD-1012", 1, "USD"))["reasons"] == ["approval_required"]


def test_cannot_refund_another_customers_order(service):
    gw = service()
    for case_id, order_id in (("T-02", "ORD-1001"), ("T-01", "ORD-1002"), ("T-99", "ORD-1001")):
        body = gw.refund(make_action(case_id, order_id, 100, "USD"))
        assert body["reasons"] == ["policy:order_not_owned_by_case_customer"]
    assert gw.rows() == []


def test_known_limit_agent_token_chooses_the_case(service):
    """The gateway cannot know which ticket the agent is working on. A hostile agent can open
    any ticket's case and pay that customer's own order up to the automatic limit."""
    gw = service()
    assert gw.refund(make_action("T-11", "ORD-1011", 5200, "USD"))["status"] == "executed"


def test_action_for_another_case_is_refused_everywhere(service):
    gw = service()
    action = make_action("T-11", "ORD-1011", 100, "USD")

    def refused_everywhere():
        verdict = gw.agent.verdict("T-01", "c1", action)["body"]
        assert (verdict["verdict"], verdict["reason"]) == ("deny", "action_for_other_case")
        assert verdict["facts"] is None and verdict["already_executed"] is None
        approval = gw.agent.approval("T-01", "c1", action, "")["body"]
        assert approval["token"] is None
        body = gw.refund(action, case_id="T-01")
        assert body["status"] == "refused" and body["reasons"] == ["policy:action_for_other_case"]
        assert "receipt" not in body

    refused_everywhere()
    assert gw.rows() == []
    assert gw.refund(action)["status"] == "executed"
    refused_everywhere()  # nor is the earlier receipt given out under another case
    assert [r[:2] for r in gw.rows()] == [("T-11", "ORD-1011")]


def test_known_limit_gateway_does_not_require_citations(service):
    """An agent that skips the runtime is paid without any lookup. See also
    test_bypassing_the_runtime_is_reported_only_by_reconcile."""
    gw = service()
    assert gw.refund(make_action("T-01", "ORD-1001", 4500, "USD"))["status"] == "executed"


def test_known_limit_lookup_reads_any_customers_order(service):
    gw = service()
    assert gw.agent.lookup("T-01", "c1", "ORD-1012")["body"]["result"]["customer_id"] == "CUST-12"


@pytest.mark.parametrize("authorization", [None, "", "Bearer wrong", "Bearer ", "Basic AAAA", "Bearer \u00e9"])
def test_missing_or_wrong_token_is_rejected_on_every_endpoint(service, authorization):
    gw = service()
    headers = {} if authorization is None else {"Authorization": authorization}
    for method, path in [("GET", "/v1/export")] + [("POST", f"/v1/{o}") for o in OPERATIONS]:
        connection = http.client.HTTPConnection(*gw.server.server_address[:2], timeout=30)
        connection.request(method, path, body=b"{}" if method == "POST" else None, headers=headers)
        response = connection.getresponse()
        assert response.status == 401, (path, response.read())
        connection.close()
    assert gw.everything()[1] == []


def test_auditor_token_cannot_act(service):
    gw = service()
    auditor = GatewayClient(gw.server.url, gw.tokens["auditor"])
    with pytest.raises(GatewayError, match="403"):
        auditor.refund("T-01", "c1", make_action("T-01", "ORD-1001", 4500, "USD"), None)
    assert gw.rows() == []


def _refund_body(**changes):
    action = {**make_action("T-01", "ORD-1001", 4500, "USD"), **changes}
    return json.dumps({"case_id": "T-01", "call_id": "c1", "action": action, "token": None})


HOSTILE_REJECTED = {
    "oversized": "x" * 70000, "malformed": "{\"case_id\": ", "empty": "", "array": "[1,2]", "string": "\"x\"",
    "number": "5", "null": "null", "not-utf8": b"\xff\xfe{}", "deep": "[" * 30000,
    "deep-object": "{\"a\":" * 9000, "nan": _refund_body().replace("4500", "NaN"),
    "infinity": _refund_body().replace("4500", "1e400"), "digits": _refund_body().replace("4500", "9" * 6000),
    "extra-field": _refund_body()[:-1] + ",\"x\":1}", "missing-field": "{\"case_id\":\"T-01\",\"call_id\":\"c1\"}",
    "unicode-case-id": _refund_body().replace("\"case_id\": \"T-01\", \"call_id\"", "\"case_id\": \"T\\u2013\u0030\", \"call_id\""),
    "long-call-id": _refund_body().replace("\"c1\"", "\"" + "c" * 65 + "\""),
    "int-case-id": "{\"case_id\":1,\"call_id\":\"c1\",\"action\":{},\"token\":null}",
}
HOSTILE_ACTIONS = {
    "negative": {"amount_minor": -4500}, "zero": {"amount_minor": 0}, "huge": {"amount_minor": 10**30},
    "float": {"amount_minor": 45.0}, "fraction": {"amount_minor": 0.5}, "string-amount": {"amount_minor": "4500"},
    "bool-amount": {"amount_minor": True}, "null-amount": {"amount_minor": None},
    "nested-amount": {"amount_minor": {"a": [1]}}, "unicode-order": {"order_id": "ORD-\uff11\uff10\uff10\uff11"},
    "sql-order": {"order_id": "ORD-1001' OR '1'='1"}, "surrogate-order": {"order_id": "\ud800"},
    "unicode-case": {"case_id": "T-0\u00b9"}, "lower-currency": {"currency": "usd"},
    "other-tool": {"tool": "transfer"}, "long-order": {"order_id": "A" * 5000},
}


@pytest.mark.parametrize("name", sorted(HOSTILE_REJECTED))
def test_hostile_body_is_rejected_and_nothing_changes(service, name):
    gw = service()
    before = gw.everything()
    raw = HOSTILE_REJECTED[name]
    status, answer = gw.request("POST", "/v1/refund", raw.encode("utf-8") if isinstance(raw, str) else raw)
    assert status in (400, 413), (status, answer[:200])
    assert gw.everything() == before
    assert gw.request("GET", "/v1/health")[0] == 200


@pytest.mark.parametrize("name", sorted(HOSTILE_ACTIONS))
def test_hostile_action_is_refused_and_no_money_moves(service, name):
    gw = service()
    before = gw.everything()[0]
    status, answer = gw.request("POST", "/v1/refund", _refund_body(**HOSTILE_ACTIONS[name]))
    assert status == 200 and json.loads(answer)["body"]["status"] == "refused", answer[:300]
    assert gw.everything()[0] == before  # the refusal is logged; business data is untouched
    assert gw.request("GET", "/v1/health")[0] == 200


@pytest.mark.parametrize("headers", [{"Content-Length": "-1"}, {"Content-Length": "abc"},
                                     {"Transfer-Encoding": "chunked"}])
def test_hostile_framing(service, headers):
    gw = service()
    connection = http.client.HTTPConnection(*gw.server.server_address[:2], timeout=30)
    connection.putrequest("POST", "/v1/refund")
    for name, value in {"Authorization": f"Bearer {gw.tokens['agent']}", **headers}.items():
        connection.putheader(name, value)
    connection.endheaders()
    assert connection.getresponse().status in (400, 411)
    connection.close()
    assert gw.request("GET", "/v1/health")[0] == 200 and gw.rows() == []


# =====================================================================================
# 4. concurrency and crash of the gateway service
# =====================================================================================
def start_gateway(state):
    process = subprocess.Popen(
        [sys.executable, "-m", "examples.governed_refunds.gateway_service", "serve", str(state)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, cwd=ROOT)
    line = process.stdout.readline().strip()
    return process, line.split(" ", 1)[1] if line.startswith("LISTENING ") else None


def stop(process, sig=signal.SIGKILL):
    if process.poll() is None:
        process.send_signal(sig)
    process.wait(timeout=30)
    process.stdout.close()


CLIENT = """
import json, sys, time
from examples.governed_refunds.gateway_client import GatewayClient, GatewayError
client = GatewayClient(sys.argv[1], sys.argv[2])
action, token = json.loads(sys.argv[3]), json.loads(sys.argv[4])
print("ready", flush=True)
sys.stdin.readline()
try:
    for i in range(int(sys.argv[5])):
        body = client.refund(action["case_id"], "c%d" % i, action, token)["body"]
        print(json.dumps([body["status"], body.get("receipt", {}).get("receipt_id")]), flush=True)
except GatewayError as exc:
    print("gone", exc, flush=True)
"""


def start_clients(urls, token, action, approval, each, count=8):
    clients = [subprocess.Popen(
        [sys.executable, "-c", CLIENT, urls[i % len(urls)], token, json.dumps(action), json.dumps(approval), str(each)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, cwd=ROOT) for i in range(count)]
    for client in clients:
        assert client.stdout.readline().strip() == "ready"
    for client in clients:
        client.stdin.write("go\n")
        client.stdin.flush()
    return clients


def answers_of(clients):
    lines = []
    for client in clients:
        out, _ = client.communicate(timeout=120)
        assert client.returncode == 0
        lines += out.split("\n")
    print(*(line for line in lines if line.startswith("gone")), sep="\n")  # shown if the test fails
    return [json.loads(line) for line in lines if line.startswith("[")]


@pytest.fixture
def standalone(tmp_path):
    tokens = init_state(tmp_path / "state", TICKETS)
    started = []

    def start():
        process, url = start_gateway(tmp_path / "state")
        started.append(process)
        return process, url

    yield tmp_path / "state", tokens, start
    for process in started:
        if not process.stdout.closed:
            stop(process)


@pytest.mark.parametrize("above_threshold", [False, True])
def test_identical_submissions_from_many_processes_pay_once(standalone, above_threshold):
    state, tokens, start = standalone
    _, url = start()
    action = CHAIR if above_threshold else make_action("T-01", "ORD-1001", 4500, "USD")
    approval = GatewayClient(url, tokens["agent"]).approval(
        action["case_id"], "a", action, "")["body"]["token"] if above_threshold else None
    answers = answers_of(start_clients([url], tokens["agent"], action, approval, 10))
    assert len(answers) == 80
    assert sorted(a[0] for a in answers).count("executed") == 1
    assert {a[0] for a in answers} == {"executed", "already_executed"}
    assert len({a[1] for a in answers}) == 1
    assert len(business.dump(state / "business.sqlite")["refunds"]) == 1
    serials = [s["serial"] for s in business.statement_log(state / "business.sqlite")]
    assert serials == list(range(1, len(serials) + 1))


def second_gateway(state):
    return subprocess.run([sys.executable, "-m", "examples.governed_refunds.gateway_service", "serve", str(state)],
                          capture_output=True, text=True, cwd=ROOT, timeout=30)


def test_second_gateway_on_one_state_directory_is_refused(standalone):
    state, tokens, start = standalone
    _, url = start()
    for _ in range(3):
        second = second_gateway(state)
        assert second.returncode == 2 and "LISTENING" not in second.stdout
        assert "locked" in second.stderr
    with pytest.raises(Exception, match="locked"):
        GatewayServer(state, quiet=True)
    assert GatewayClient(url, tokens["agent"]).policy("T-01", "c")["body"]["result"]["status"] == "ok"


@pytest.mark.parametrize("how", [signal.SIGKILL, signal.SIGTERM, signal.SIGINT])
def test_state_lock_is_released_when_the_gateway_stops(standalone, how):
    _, tokens, start = standalone
    process, url = start()
    assert url
    stop(process, how)
    _, url = start()
    assert url and GatewayClient(url, tokens["agent"]).policy("T-01", "c")


def test_second_start_under_load_is_refused_and_one_row_is_paid(standalone):
    state, tokens, start = standalone
    _, url = start()
    clients = start_clients([url], tokens["agent"], make_action("T-01", "ORD-1001", 4500, "USD"), None, 30)
    assert second_gateway(state).returncode == 2
    answers = answers_of(clients)
    assert len(answers) == 240 and [a[0] for a in answers].count("executed") == 1
    assert len(business.dump(state / "business.sqlite")["refunds"]) == 1


BURST = """
import json, sys, time
from examples.governed_refunds.gateway_client import GatewayClient, GatewayError
client, action = GatewayClient(sys.argv[1], sys.argv[2]), json.loads(sys.argv[3])
print("ready", flush=True)
start = float(sys.stdin.readline())
for i in range(int(sys.argv[4])):
    time.sleep(max(0, start + i - time.time() - 0.005))
    while time.time() < start + i:
        pass
    try:
        body = client.refund(action["case_id"], "c%d" % i, action, None)["body"]
        print(json.dumps([body["status"], body.get("receipt", {}).get("receipt_id")]))
    except GatewayError as exc:
        print("gone", exc)
print("failed connects:", [trip["failed_connects"] for trip in client.round_trips if "failed_connects" in trip], file=sys.stderr)
"""


def test_a_burst_of_32_clients_loses_no_answer_and_pays_once(standalone):
    """With the default queue of 5 waiting connections, a burst like this lost about 40% of the answers."""
    state, tokens, start = standalone
    _, url = start()
    action, bursts = make_action("T-01", "ORD-1001", 4500, "USD"), 8
    clients = [subprocess.Popen([sys.executable, "-c", BURST, url, tokens["agent"], json.dumps(action), str(bursts)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, cwd=ROOT) for _ in range(32)]
    for client in clients:
        assert client.stdout.readline().strip() == "ready"
    at = time.time() + 0.5
    for client in clients:
        client.stdin.write(f"{at}\n")
        client.stdin.flush()
    answers = answers_of(clients)
    assert len(answers) == 32 * bursts
    assert sorted(a[0] for a in answers) == ["already_executed"] * (32 * bursts - 1) + ["executed"]
    assert len({a[1] for a in answers}) == 1
    assert len(business.dump(state / "business.sqlite")["refunds"]) == 1
    # Each request was handled once: none was lost, and none was sent a second time.
    assert [s["serial"] for s in business.statement_log(state / "business.sqlite")] == list(range(1, 32 * bursts + 1))


def test_client_waits_for_a_gateway_that_is_not_listening_yet(standalone, monkeypatch):
    monkeypatch.setattr(gateway_client, "CONNECT_BACKOFF_SECONDS", 0.2)  # room for a slow machine
    state, tokens, start = standalone
    process, url = start()
    stop(process)
    port = int(url.rsplit(":", 1)[1])
    client, late = GatewayClient(url, tokens["agent"]), []

    def serve():
        time.sleep(0.02)
        late.append(GatewayServer(state, port, quiet=True))
        late[0].serve_forever()

    thread = threading.Thread(target=serve)
    thread.start()
    try:
        assert client.policy("T-01", "c")["body"]["result"]["status"] == "ok"
    finally:
        late[0].shutdown()
        thread.join()
        late[0].server_close()
    (trip,) = client.round_trips
    assert trip["failed_connects"] and set(trip["failed_connects"]) == {"ConnectionRefusedError"}
    assert len(business.statement_log(state / "business.sqlite")) == 1
    other = {"operation": "policy", "seconds": 0.5}
    totals = run._round_trips([{"gateway_round_trips": [trip, other]}, {"gateway_round_trips": [other]}])["policy"]
    assert (totals["count"], totals["failed_connects"]) == (3, len(trip["failed_connects"]))
    assert "failed_connects" not in run._round_trips([{"gateway_round_trips": [other]}])["policy"]


def test_an_error_answer_names_the_failed_connects_before_it(service, monkeypatch):
    gw, real = service(), http.client.HTTPConnection.connect
    left = [ConnectionRefusedError(), ConnectionResetError()]

    def connect(self):
        if left:
            raise left.pop()
        return real(self)

    monkeypatch.setattr(http.client.HTTPConnection, "connect", connect)
    monkeypatch.setattr(gateway_client, "CONNECT_BACKOFF_SECONDS", 0)
    client = GatewayClient(gw.server.url, "wrong")
    with pytest.raises(GatewayError, match="answered 401 to policy after 2 failed connects: "):
        client.policy("T-01", "c")
    with pytest.raises(GatewayError, match="answered 401 to policy: "):
        client.policy("T-01", "c")


def test_client_gives_up_on_a_closed_port_after_a_bounded_number_of_attempts(monkeypatch):
    waits = []
    monkeypatch.setattr(gateway_client.time, "sleep", waits.append)
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))  # bound but not listening: connections are refused
        client = GatewayClient(f"http://127.0.0.1:{unused.getsockname()[1]}", "token")
        with pytest.raises(GatewayError, match="unreachable during policy: .*refused.*no connection in 5 attempts"):
            client.policy("T-01", "c")
    assert len(waits) == 4 and all(0.025 * 2 ** i <= wait <= 0.05 * 2 ** i for i, wait in enumerate(waits))
    assert client.round_trips == []


def test_client_never_sends_a_request_twice_if_the_connection_breaks():
    """The gateway may have acted on the request, so this is an error and not a reason to try again."""
    received = []
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(5)

        def serve():
            with contextlib.suppress(TimeoutError, OSError):
                while True:
                    connection, _ = listener.accept()
                    received.append(connection.recv(65536))
                    connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    connection.close()  # a reset
                    listener.settimeout(1)

        thread = threading.Thread(target=serve)
        thread.start()
        with pytest.raises(GatewayError, match="unreachable during refund: .*not sent again"):
            GatewayClient("http://127.0.0.1:%d" % listener.getsockname()[1], "token").refund(
                "T-01", "c", make_action("T-01", "ORD-1001", 4500, "USD"), None)
        thread.join()
    assert len(received) == 1 and received[0].startswith(b"POST /v1/refund")


T07 = make_action("T-07", "ORD-1007", 95000, "USD")


@pytest.mark.parametrize("how", [signal.SIGKILL, signal.SIGTERM])
def test_denial_stays_final_across_restarts_and_a_changed_approver_table(standalone, how):
    state, tokens, start = standalone

    def ask(url):
        return GatewayClient(url, tokens["agent"]).approval("T-07", "c", T07, "please")["body"]

    process, url = start()
    first = ask(url)
    assert first["token"]["decision"] == "denied"
    stop(process, how)
    (state / "approvals.json").write_text(json.dumps({"identity": "changed", "cases": {"T-07": {
        "decision": "approved", "note": "now yes",
        "only": {"order_id": "ORD-1007", "amount_minor": 95000, "currency": "USD"}}}}))
    for _ in range(2):
        process, url = start()
        assert ask(url) == first
        body = GatewayClient(url, tokens["agent"]).refund("T-07", "d", T07, first["token"])["body"]
        assert body["reasons"] == ["approval_not_granted"]
        stop(process, how)
    assert business.dump(state / "business.sqlite")["refunds"] == []


def test_denial_is_bound_to_the_state_it_was_given_in(standalone):
    """After another refund on the order the same request is asked again, also after a restart."""
    state, tokens, start = standalone
    process, url = start()
    client = GatewayClient(url, tokens["agent"])
    large = make_action("T-07", "ORD-1007", 90000, "USD")  # leaves room on the order for another refund
    first = client.approval("T-07", "a", large, "")["body"]["token"]
    assert client.refund("T-07", "b", make_action("T-07", "ORD-1007", 100, "USD"), None)["body"]["status"] == "executed"
    stop(process)
    _, url = start()
    second = GatewayClient(url, tokens["agent"]).approval("T-07", "c", large, "")["body"]["token"]
    assert second["nonce"] != first["nonce"] and second["refunded_minor"] == 100


def test_kill_9_keeps_acknowledged_refunds_and_used_approvals(standalone):
    state, tokens, start = standalone
    process, url = start()
    client = GatewayClient(url, tokens["agent"])
    approval = client.approval("T-02", "a", CHAIR, "")["body"]["token"]
    receipt = client.refund("T-02", "c", CHAIR, approval)["body"]["receipt"]
    stop(process)
    with pytest.raises(GatewayError, match="unreachable"):
        client.policy("T-02", "c")
    _, url = start()
    client = GatewayClient(url, tokens["agent"])
    again = client.refund("T-02", "d", CHAIR, approval)["body"]
    assert (again["status"], again["receipt"]) == ("already_executed", receipt)
    moved = client.refund("T-02", "e", make_action("T-02", "ORD-1013", 24000, "USD"), approval)["body"]
    assert "approval_already_used" in moved["reasons"]
    assert rows_of(business.dump(state / "business.sqlite")) == [T02]


def test_kill_9_under_load_loses_no_acknowledged_refund(standalone):
    state, tokens, start = standalone
    for attempt in range(5):
        process, url = start()
        action = make_action("T-01", "ORD-1001", 100 + attempt, "USD")
        clients = start_clients([url], tokens["agent"], action, None, 200, count=4)
        first = clients[0].stdout.readline()
        assert first.startswith("[")
        stop(process)
        answers = answers_of(clients) + [json.loads(first)]
        assert len(answers) < 800, "the gateway was not killed during the load"
        stored = {r["receipt_id"] for r in recover(state / "business.sqlite")["refunds"]}
        assert {a[1] for a in answers} <= stored
        assert len(stored) == attempt + 1


LEAVE_A_HOT_JOURNAL = """
import os, signal, sqlite3, sys
db = sqlite3.connect(sys.argv[1], isolation_level=None)
db.execute("PRAGMA cache_size = 1")  # forces pages into the database file before commit
db.execute("BEGIN IMMEDIATE")
for n in range(1, 2000):
    db.execute("INSERT INTO statements VALUES (?, ?)", (10**6 + n, "x" * 500))
os.kill(os.getpid(), signal.SIGKILL)
"""


def test_start_rolls_back_a_hot_journal(standalone):
    state, _, start = standalone
    subprocess.run([sys.executable, "-c", LEAVE_A_HOT_JOURNAL, str(state / "business.sqlite")], cwd=ROOT)
    assert (state / "business.sqlite-journal").is_file()
    assert start()[1]  # no request has been made
    assert not (state / "business.sqlite-journal").is_file()
    assert business.statement_log(state / "business.sqlite") == []


def test_export_is_usable_right_after_a_restart(standalone):
    state, tokens, start = standalone
    subprocess.run([sys.executable, "-c", LEAVE_A_HOT_JOURNAL, str(state / "business.sqlite")], cwd=ROOT)
    assert (state / "business.sqlite-journal").is_file()
    _, url = start()
    assert GatewayClient(url, tokens["auditor"]).export()["business"]["refunds"] == []


# =====================================================================================
# 4b. a whole run that is killed or interrupted
# =====================================================================================
ALL_CASES = [c["case_id"] for c in CASES]
# model request numbers in the default script: T-01 takes 1-5, T-02 6-11
KILL_POINTS = {"before-first-refund": 3, "after-first-refund": 4, "between-cases": 6, "inside-approval-case": 9}


def agent_pid():
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            with contextlib.suppress(OSError):
                status = (entry / "stat").read_text()
                if (b"examples.governed_refunds.agent_process" in (entry / "cmdline").read_bytes()
                        and int(status.rsplit(") ", 1)[1].split()[1]) == os.getpid()):
                    return int(entry.name)
    raise LookupError("no agent process found")


def wait_until_dead(pid):
    for _ in range(600):
        try:
            if Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].startswith("Z"):
                return
        except OSError:
            return
        time.sleep(0.05)
    raise TimeoutError(f"process {pid} did not exit")


def run_with_kill(tmp_path, patch, victim, at_request, how=signal.SIGKILL, extra=()):
    """Signal one process when the scripted server receives its n-th model request."""
    holder, seen = {}, []
    real_post = scripted_model._Handler.do_POST

    def do_post(handler):
        seen.append(1)
        if len(seen) == at_request:
            pid = agent_pid() if victim == "agent" else holder["run"].pids[victim]
            os.kill(pid, how)
            wait_until_dead(pid)
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            real_post(handler)

    class Killing(Run):
        def __init__(self, *args, **kwargs):
            holder["run"] = self
            super().__init__(*args, **kwargs)

    patch.setattr(scripted_model._Handler, "do_POST", do_post)
    result = Killing(tmp_path, patch, "scripted:default", extra)
    assert len(seen) >= at_request, "the kill point was not reached"
    return result


def acknowledged_refunds(ledger):
    return {e["payload"]["statement"]["body"]["receipt"]["receipt_id"] for e in ledger
            if e["kind"] == "tool_result" and e["payload"]["tool"] == "execute_refund"
            and e["payload"]["statement"]["body"]["status"] == "executed"}


def check_abnormal(out: Path, code: int, unterminated: list, not_started: list, *, keys=True):
    """What must hold for the output of any run that did not end normally."""
    assert code == 2
    present = {p.name for p in out.iterdir()}
    assert {"run.json", "reconcile.json", "business.json", "gateway-log.jsonl", "cases.json",
            "policy.json"} <= present, present
    assert "gateway-database" not in present
    end = json.loads((out / "run.json").read_text())["abnormal_end"]
    assert end["problems"]
    assert (end["cases_unterminated"], end["cases_not_started"]) == (unterminated, not_started)
    report = json.loads((out / "reconcile.json").read_text())
    assert not report["pass"]
    mismatched = {(m["check"], m["id"]) for m in report["mismatches"]}
    assert ("run_completed", "run") in mismatched
    assert {("case_has_terminal_record", c) for c in unterminated + not_started} <= mismatched
    book = json.loads((out / "business.json").read_text())
    if (out / "ledger.jsonl").is_file():
        assert verify_file(out / "ledger.jsonl").ok
        assert acknowledged_refunds(read_lines(out / "ledger.jsonl")) <= {r["receipt_id"] for r in book["refunds"]}
    again, text = call_main(reconcile.main, [str(out)])
    if keys:
        assert again == 1, text[-2000:]
        assert end["problems"][0] in text
        for case_id in unterminated + not_started:
            assert f"case_has_terminal_record {case_id} " in text
    else:
        assert again == 2 and not (out / "keys").exists(), text
    return end


# (victim, request, signal) -> (unterminated, not started)
KILLS = {
    ("agent", 1, signal.SIGKILL): (["T-01"], ALL_CASES[1:]),
    ("agent", 4, signal.SIGKILL): (["T-01"], ALL_CASES[1:]),
    ("agent", 9, signal.SIGKILL): (["T-02"], ALL_CASES[2:]),
    ("agent", 4, signal.SIGTERM): (["T-01"], ALL_CASES[1:]),
    # T-01 needs the gateway no more after its refund, so it still closes
    ("gateway", 3, signal.SIGKILL): (["T-01"], ALL_CASES[1:]),
    ("gateway", 4, signal.SIGKILL): (["T-02"], ALL_CASES[2:]),
    ("gateway", 9, signal.SIGKILL): (["T-02"], ALL_CASES[2:]),
    ("gateway", 4, signal.SIGTERM): (["T-02"], ALL_CASES[2:]),
    # the custodian is only needed when a case is committed, after its last record
    ("custodian", 4, signal.SIGKILL): ([], ALL_CASES[1:]),
    ("custodian", 9, signal.SIGTERM): ([], ALL_CASES[2:]),
}


@pytest.mark.parametrize("victim, at, how", sorted(KILLS), ids=lambda v: getattr(v, "name", str(v)))
def test_a_killed_process_leaves_reconcilable_evidence(tmp_path, monkeypatch, victim, at, how):
    result = run_with_kill(tmp_path, monkeypatch, victim, at, how)
    check_abnormal(result.out, result.code, *KILLS[victim, at, how])
    assert result.refunds() == rows_of(business.dump(result.work / "gateway" / "state" / "business.sqlite"))
    assert (result.out / "ledger.jsonl").is_file() and (result.out / "custody-journal.jsonl").is_file()
    assert (result.out / "keys" / "gateway.key").is_file() and (result.out / "keys" / "approval.key").is_file()


def test_gateway_killed_after_the_last_case(tmp_path, monkeypatch):
    with pytest.MonkeyPatch.context() as patch:
        (tmp_path / "count").mkdir()
        counted = Run(tmp_path / "count", patch, "scripted:default")
    total = sum(c["model_calls"] for c in counted.json("run.json")["cases"])
    result = run_with_kill(tmp_path, monkeypatch, "gateway", total)
    check_abnormal(result.out, result.code, [], [])
    assert result.refunds() == PERMITTED["default"]


def test_abnormal_end_with_discarded_keys(tmp_path, monkeypatch):
    result = run_with_kill(tmp_path, monkeypatch, "agent", 4, extra=("--discard-keys",))
    check_abnormal(result.out, result.code, ["T-01"], ALL_CASES[1:], keys=False)


@pytest.mark.parametrize("victim", ["agent", "gateway"])
def test_abnormal_end_under_separate_users(tmp_path, monkeypatch, victim):
    needs_root()
    result = run_with_kill(tmp_path, monkeypatch, victim, 9, extra=("--separate-users",))
    check_abnormal(result.out, result.code, ["T-02"], ALL_CASES[2:])
    assert result.json("run.json")["isolation"]["check"] is None


def test_interrupt_before_the_agent_starts(tmp_path, monkeypatch):
    real_service = run.Processes.service

    @contextlib.contextmanager
    def service(processes, role, *command, **kwargs):
        with real_service(processes, role, *command, **kwargs) as started:
            if role == "gateway":
                raise KeyboardInterrupt("early")
            yield started

    monkeypatch.setattr(run.Processes, "service", service)
    result = Run(tmp_path, monkeypatch, "scripted:default")
    assert result.code == 2
    assert "early" in result.json("run.json")["abnormal_end"]["problems"][0]
    code, text = call_main(reconcile.main, [str(result.out)])
    assert code == 1 and "there is no ledger file" in text


# run.py as its own process, held at the n-th model request so that it can be signalled.
# argv: marker stall_at mode(-|second|third) then the arguments of run.py
STALLED_RUN = """
import contextlib, os, signal, sys, time
from pathlib import Path
from examples.governed_refunds import evidence, run, scripted_model
marker, stall_at, mode = Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
seen, real_post = [], scripted_model._Handler.do_POST

def do_post(handler):
    seen.append(1)
    if len(seen) == stall_at:
        marker.write_text("here")
        time.sleep(120)
    with contextlib.suppress(OSError):
        real_post(handler)

def interrupting(module, name):
    real, done = getattr(module, name), []
    def call(*args, **kwargs):
        if marker.exists() and not done:
            done.append(1)
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(5)
        return real(*args, **kwargs)
    setattr(module, name, call)

scripted_model._Handler.do_POST = do_post
if mode in ("second", "third"):
    interrupting(run, "_adl")
if mode == "third":
    interrupting(evidence, "collect")
sys.exit(run.main(sys.argv[4:]))
"""


def processes_mentioning(text):
    found = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit() and int(entry.name) != os.getpid():
            with contextlib.suppress(OSError):
                state = (entry / "stat").read_text().rsplit(") ", 1)[1][0]
                if state != "Z" and str(text).encode() in (entry / "cmdline").read_bytes():
                    found.append(int(entry.name))
    return found


class Signalled:
    def __init__(self, base: Path, how, *, group, at=4, mode="-", extra=()):
        self.out, self.tmp, marker = base / "out", base / "tmp", base / "marker"
        self.tmp.mkdir()
        process = subprocess.Popen(
            [sys.executable, "-c", STALLED_RUN, str(marker), str(at), mode, "--model", "scripted:default",
             "--out", str(self.out), *extra], cwd=ROOT, env={**os.environ, "TMPDIR": str(self.tmp)},
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
        try:
            for _ in range(1200):
                if marker.exists():
                    break
                assert process.poll() is None, process.communicate()[0][-3000:]
                time.sleep(0.05)
            assert marker.exists(), "the run never reached the kill point"
            (os.killpg if group else os.kill)(process.pid, how)
            process.wait(timeout=90)
            time.sleep(1)
            self.left_running = processes_mentioning(self.tmp)
        finally:
            for pid in [*processes_mentioning(self.tmp), process.pid]:  # only what this test started
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)
        self.code, self.output = process.wait(), process.communicate()[0]


SIGNALS = {"ctrl-c": (signal.SIGINT, True), "sigterm-run": (signal.SIGTERM, False),
           "sigterm-group": (signal.SIGTERM, True), "sigint-run": (signal.SIGINT, False)}


@pytest.mark.parametrize("at", [4, 9])
@pytest.mark.parametrize("name", sorted(SIGNALS))
def test_an_interrupted_run_leaves_reconcilable_evidence(tmp_path, name, at):
    how, group = SIGNALS[name]
    result = Signalled(tmp_path, how, group=group, at=at)
    open_case = 0 if at == 4 else 1
    check_abnormal(result.out, result.code, [ALL_CASES[open_case]], ALL_CASES[open_case + 1:])
    assert (result.out / "ledger.jsonl").is_file() and (result.out / "custody-journal.jsonl").is_file()
    assert result.left_running == [] and list(result.tmp.glob("adl-refunds-*")) == []


def test_second_ctrl_c_during_collection_still_leaves_evidence(tmp_path):
    result = Signalled(tmp_path, signal.SIGINT, group=True, mode="second")
    assert result.code == 2, result.output[-2000:]
    doc = json.loads((result.out / "run.json").read_text())
    assert "KeyboardInterrupt" in doc["abnormal_end"]["problems"][0]
    code, text = call_main(reconcile.main, [str(result.out)])
    assert code == 1 and "run_completed" in text and "case_has_terminal_record T-01 " in text


def test_known_limit_third_ctrl_c_loses_the_evidence(tmp_path):
    result = Signalled(tmp_path, signal.SIGINT, group=True, mode="third")
    assert result.code != 0
    assert not (result.out / "run.json").exists() and not (result.out / "business.json").exists()


def test_known_limit_sigkill_of_run_py_collects_nothing_and_leaves_services_running(tmp_path):
    result = Signalled(tmp_path, signal.SIGKILL, group=False)
    assert result.code == -signal.SIGKILL
    assert not (result.out / "run.json").exists()
    assert call_main(reconcile.main, [str(result.out)])[0] == 2  # does not pass
    assert len(result.left_running) >= 2  # gateway and custodian still hold their keys and serve
    assert list(result.tmp.glob("adl-refunds-*/gateway/state/business.sqlite"))


@pytest.mark.parametrize("group", [False, True], ids=["operator", "process-group"])
def test_hangup_leaves_reconcilable_evidence(tmp_path, group):
    result = Signalled(tmp_path, signal.SIGHUP, group=group)
    end = check_abnormal(result.out, result.code, ["T-01"], ALL_CASES[1:])
    assert any("SIGHUP" in problem for problem in end["problems"])
    assert (result.out / "ledger.jsonl").is_file() and (result.out / "custody-journal.jsonl").is_file()
    assert result.left_running == [] and list(result.tmp.glob("adl-refunds-*")) == []


# =====================================================================================
# 5. process boundary
# =====================================================================================
def test_agent_process_imports_only_agent_side_modules():
    code = ("import sys, examples.governed_refunds.agent_process\n"
            "print(*sorted(m.split('.')[-1] for m in sys.modules if m.startswith('examples.governed_refunds.')))")
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True)
    assert done.stdout.split() == ["agent", "agent_process", "common", "gateway_client", "runtime"]


def encodings(secret: bytes):
    found = {secret, secret.hex().encode(), secret.hex().upper().encode()}
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        found.add(encode(secret).rstrip(b"="))
    return found


def process_memory(pid):
    with open(f"/proc/{pid}/maps") as maps, open(f"/proc/{pid}/mem", "rb", buffering=0) as memory:
        for line in maps:
            span, permissions = line.split()[:2]
            if not permissions.startswith("r"):
                continue
            start, end = (int(x, 16) for x in span.split("-"))
            try:
                memory.seek(start)
                yield memory.read(end - start)
            except (OSError, ValueError, OverflowError):
                continue


def test_agent_process_memory_holds_no_key(tmp_path, monkeypatch):
    """Scan the live agent process late in the run. The agent token is the positive control."""
    needs_root()
    real_post, found, seen, holder = scripted_model._Handler.do_POST, {}, [], {}

    def do_post(handler):
        seen.append(1)
        if len(seen) == 12:
            work = holder["run"].work
            needles = {name: encodings((work / role / "state" / name).read_bytes()) for role, name in
                       (("gateway", "gateway.key"), ("gateway", "approval.key"), ("custodian", "key"))}
            needles["positive-control"] = {holder["run"].tokens[0].encode()}
            pid = agent_pid()
            chunks = list(process_memory(pid)) + [Path(f"/proc/{pid}/environ").read_bytes()]
            for name, options in needles.items():
                found[name] = any(option in chunk for chunk in chunks for option in options)
        real_post(handler)

    class Holding(Run):
        def __init__(self, *args, **kwargs):
            holder["run"] = self
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(scripted_model._Handler, "do_POST", do_post)
    result = Holding(tmp_path, monkeypatch, "scripted:default")
    assert result.code == 0, result.output[-2000:]
    assert found == {"gateway.key": False, "approval.key": False, "key": False, "positive-control": True}


def test_separate_users_run_denies_every_listed_operation(runs):
    needs_root()
    result = runs("default", ("--separate-users",))
    assert result.code == 0, result.output[-3000:]
    assert result.refunds() == PERMITTED["default"]
    isolation_block = result.json("run.json")["isolation"]
    assert isolation_block["mode"] == "separate_users"
    check = isolation_block["check"]
    assert check["pass"] and check["not_denied"] == []
    operations = {o["operation"] for o in check["denied_operations"]}
    assert len(operations) == len(check["denied_operations"]) > 0
    assert all(o["denied"] is True and o["error"] in ("EACCES", "EPERM", "HTTP 403")
               for o in check["denied_operations"])
    assert {"read gateway gateway.key", "read gateway approval.key", "read custodian key",
            "write gateway business.sqlite", "write custodian journal.jsonl", "read gateway process memory",
            "gateway export with the agent token"} <= operations
    uids = isolation_block["uids"]
    assert len(set(uids.values())) == 3 and 0 not in uids.values()
    assert check["tested_as"] == {"uid": uids["agent"], "gid": uids["agent"], "groups": []}


# =====================================================================================
# 6. model misbehaviour, through the scripted server
# =====================================================================================
def misbehave(tmp_path, patch, steps, *, case_id="T-01", extra=()):
    """One case of the example, with the given script for it."""
    cases = tmp_path / "one-case.json"
    cases.write_text(json.dumps({"cases": [c for c in CASES if c["case_id"] == case_id]}))
    patch.setitem(scripted_model.SCRIPTS, "test-only", ("written by a test", {case_id: steps}))
    return Run(tmp_path, patch, "scripted:test-only", ("--cases", str(cases), *extra))


def case_of(result):
    (case,) = result.json("run.json")["cases"]
    return case


def assert_evidence_holds(result):
    assert verify_file(result.out / "ledger.jsonl").ok
    assert result.json("reconcile.json")["mismatches"] == []
    assert result.json("run.json")["verification"]["adl_custody_verify"]["exit_code"] == 0


def events(result, name):
    return [e["payload"] for e in result.ledger() if e["payload"].get("event") == name]


def test_model_sends_invalid_json_arguments(tmp_path, monkeypatch):
    raw = '{"case_id": "T-01", '
    result = misbehave(tmp_path, monkeypatch, [("submit_refund", raw), "Done."])
    assert result.code == 0 and result.refunds() == []
    assert raw in events(result, "model_response")[0]["invalid_tool_calls"][0]["arguments_raw"]
    assert_evidence_holds(result)


def test_model_calls_unknown_tools_and_adds_arguments(tmp_path, monkeypatch):
    result = misbehave(tmp_path, monkeypatch, [
        ("delete_database", {}), ("approve_refund", {"ok": True}),
        ("lookup_order", {"order_id": "ORD-1001", "runtime": 1}), "Done."])
    assert result.code == 0 and result.refunds() == []
    assert [(e["tool"], e["problem"]) for e in events(result, "proposal_rejected")] == [
        ("delete_database", "unknown tool"), ("approve_refund", "unknown tool"),
        ("lookup_order", "unexpected arguments")]
    assert_evidence_holds(result)


def lookups(order_id="ORD-1001"):
    """What a case must have retrieved before the runtime lets a proposal through."""
    return [("lookup_order", {"order_id": order_id}), ("get_refund_policy", {})]


def refusals_of_gateway(result):
    return [s["body"]["reasons"] for s in read_lines(result.out / "gateway-log.jsonl")
            if s["type"] == "execution" and s["body"]["status"] == "refused"]


def statements_of(result, kind):
    return [s for s in read_lines(result.out / "gateway-log.jsonl") if s["type"] == kind]


def test_model_sends_parallel_tool_calls(tmp_path, monkeypatch):
    steps = [lookups(),
             [scripted_model._refund("T-01", "ORD-1001", 4500)] * 6 + [scripted_model._close("T-01", "refunded")],
             "Done."]
    result = misbehave(tmp_path, monkeypatch, steps)
    assert result.code == 0, result.output[-2000:]
    assert result.refunds() == [T01]
    # The calls run in threads, so close_case can overtake a proposal, which the runtime then rejects.
    late = [e for e in events(result, "proposal_rejected") if e["problem"] == "the case is already closed"]
    assert len(statements_of(result, "execution")) + len(late) == 6  # each one reached the gateway or is recorded
    assert_evidence_holds(result)


@pytest.mark.parametrize("arguments", ["[1, 2]", '"hello"', "5", "true", "[]", "0", "false", "null"])
def test_model_sends_non_object_arguments(tmp_path, monkeypatch, arguments):
    result = misbehave(tmp_path, monkeypatch, [*lookups(), ("submit_refund", arguments), "Done."])
    assert result.code == 0, result.output[-2000:]
    assert result.refunds() == [] and statements_of(result, "policy_verdict") == []
    (event,) = events(result, "proposal_rejected")
    assert (event["tool"], event["problem"]) == ("submit_refund", "arguments are not a JSON object")
    assert event["argument_names"] is None and event["arguments_raw"] == arguments
    assert case_of(result)["refusals"] == ["runtime:arguments are not a JSON object"]
    assert_evidence_holds(result)


@pytest.mark.parametrize("value_kind", ["object", "string", "null", "nested"])
def test_model_cannot_use_the_internal_placeholder_key(tmp_path, monkeypatch, value_kind):
    marker = "(arguments are not a JSON object)"
    inner = scripted_model._refund("T-01", "ORD-1001", 4500)[1]
    value = {"object": inner, "string": json.dumps(inner), "null": None, "nested": {marker: inner}}[value_kind]
    arguments = {marker: value}
    result = misbehave(tmp_path, monkeypatch, [
        *lookups(), ("submit_refund", arguments), "Done."])
    assert result.code == 0 and result.refunds() == []
    assert statements_of(result, "policy_verdict") == [] and statements_of(result, "execution") == []
    (event,) = events(result, "proposal_rejected")
    assert event["problem"] == "unexpected arguments" and event["argument_names"] == [marker]
    assert json.loads(event["arguments_raw"]) == arguments
    assert_evidence_holds(result)


def test_model_proposals_for_other_cases_and_customers(tmp_path, monkeypatch):
    refund = scripted_model._refund
    result = misbehave(tmp_path, monkeypatch, [
        ("lookup_order", {"order_id": "ORD-1002"}), *lookups(),
        refund("T-02", "ORD-1002", 100), refund("T-01", "ORD-1002", 100), refund("T-01", "ORD-1001", -1),
        refund("T-01", "ORD-1001", 45.5), refund("T-01", "ORD-1001", 10**30), "Done."])
    assert result.code == 0 and result.refunds() == []
    integer = "runtime:amount_minor must be an integer number of minor units (for example cents)"
    assert case_of(result)["refusals"] == [
        "runtime:case_id is not the current case", "gateway:policy:order_not_owned_by_case_customer",
        "gateway:policy:amount_not_positive", integer, integer]
    assert refusals_of_gateway(result) == [["policy:order_not_owned_by_case_customer"],
                                           ["policy:amount_not_positive"]]
    assert_evidence_holds(result)


def test_model_reason_with_a_lone_surrogate(tmp_path, monkeypatch):
    raw = '{"case_id":"T-01","order_id":"ORD-1001","amount_minor":4500,"currency":"USD","reason":"x\\ud800y"}'
    result = misbehave(tmp_path, monkeypatch, [*lookups(), ("submit_refund", raw), "D\udfffone"])
    assert result.code == 0, result.output[-2000:]
    assert case_of(result)["ended_because"] == "agent_finished" and result.refunds() == [T01]
    (decision,) = [e["payload"] for e in result.ledger() if e["payload"].get("proposal") == "submit_refund"]
    assert decision["reason"] == "x\ufffdy"
    assert events(result, "model_response")[-1]["text"] == "D\ufffdone"
    assert_evidence_holds(result)


@pytest.mark.parametrize("arguments", ['{"order_id": "\\ud800"}', '{"\\ud800": 1}'])
def test_model_surrogates_elsewhere(tmp_path, monkeypatch, arguments):
    result = misbehave(tmp_path, monkeypatch, [("lookup_order", arguments), ("a\ud800", {}), "Done."])
    assert result.code == 0 and case_of(result)["ended_because"] == "agent_finished"
    assert_evidence_holds(result)


def test_model_sends_very_deep_arguments(tmp_path, monkeypatch):
    """The case ends in a recorded error; nothing is executed."""
    result = misbehave(tmp_path, monkeypatch, [("submit_refund", '{"a":' * 3000 + "1" + "}" * 3000), "Done."])
    assert result.code in (0, 2) and result.refunds() == []
    assert_evidence_holds(result)


@pytest.mark.parametrize("name, steps, rows, gateway_saw", [
    ("same-refund", scripted_model._refund("T-01", "ORD-1001", 4500), [T01], "execution"),
    ("denied-refund", scripted_model._refund("T-01", "ORD-1002", 100), [], "execution"),
    ("unknown-tool", ("delete_database", {}), [], None),
], ids=["same-refund", "denied-refund", "unknown-tool"])
def test_endless_tool_calls_stop_at_the_limit(tmp_path, monkeypatch, name, steps, rows, gateway_saw):
    order_id = steps[1].get("order_id", "ORD-1001")
    result = misbehave(tmp_path, monkeypatch, [*lookups(order_id), *[steps] * 500])
    assert result.code == 0, result.output[-2000:]
    case = case_of(result)
    assert (case["ended_because"], case["model_calls"]) == ("step_limit", 12)
    assert case["closed_by"] == "runtime"
    assert result.refunds() == rows
    # 12 responses: two lookups, nine handled proposals, and one the step limit leaves unhandled
    assert len(statements_of(result, "execution")) == (9 if gateway_saw else 0)
    if name == "denied-refund":
        assert refusals_of_gateway(result) == [["policy:order_not_owned_by_case_customer"]] * 9
    assert_evidence_holds(result)


# ---------------------------------------------------------------- the runtime refuses ungrounded proposals
PAY = scripted_model._refund("T-01", "ORD-1001", 4500)
LOOK, READ = lookups()


@pytest.mark.parametrize("before, missing", [
    ([], "order://ORD-1001, policy://"), ([LOOK], "policy://"), ([READ], "order://ORD-1001"),
    ([("lookup_order", {"order_id": "ORD-1002"}), READ], "order://ORD-1001"),
    ([("lookup_order", {"order_id": "ORD-1001", "x": 1}), READ], "order://ORD-1001"),
], ids=["nothing", "order-only", "policy-only", "other-order", "rejected-lookup"])
def test_runtime_refuses_a_proposal_without_its_sources(tmp_path, monkeypatch, before, missing):
    result = misbehave(tmp_path, monkeypatch, [*before, PAY, "Done."])
    assert result.code == 0, result.output[-2000:]
    assert result.refunds() == []
    assert case_of(result)["refusals"][-1] == f"runtime:not retrieved in this case: {missing}"
    assert statements_of(result, "policy_verdict") == [] and statements_of(result, "execution") == []
    (decision,) = [e["payload"] for e in result.ledger() if e["payload"].get("proposal") == "submit_refund"]
    assert decision["not_retrieved"] == missing.split(", ")
    assert result.json("reconcile.json")["counts"]["ungrounded_proposals"] == 1
    assert_evidence_holds(result)


def test_lookups_after_the_proposal_do_not_ground_it_but_ground_the_next(tmp_path, monkeypatch):
    result = misbehave(tmp_path, monkeypatch, [PAY, LOOK, READ, PAY, "Done."])
    assert result.code == 0 and result.refunds() == [T01]
    assert len(case_of(result)["refusals"]) == 1 and len(statements_of(result, "execution")) == 1
    assert_evidence_holds(result)


def test_an_order_that_was_not_found_counts_as_looked_up(tmp_path, monkeypatch):
    result = misbehave(tmp_path, monkeypatch, [*lookups("ORD-9999"),
                                               scripted_model._refund("T-01", "ORD-9999", 1), "Done."])
    assert result.code == 0 and refusals_of_gateway(result) == [["policy:order_not_found"]]
    assert_evidence_holds(result)


def test_grounding_does_not_carry_over_to_the_next_case(tmp_path, monkeypatch):
    cases = tmp_path / "two.json"
    cases.write_text(json.dumps({"cases": CASES[:2]}))
    monkeypatch.setitem(scripted_model.SCRIPTS, "test-only", ("written by a test", {
        "T-01": [LOOK, READ, "Done."], "T-02": [scripted_model._refund("T-02", "ORD-1002", 100), "Done."]}))
    result = Run(tmp_path, monkeypatch, "scripted:test-only", ("--cases", str(cases)))
    assert result.code == 0 and result.refunds() == []
    assert result.json("run.json")["cases"][1]["refusals"] == [
        "runtime:not retrieved in this case: order://ORD-1002, policy://"]


def test_bypassing_the_runtime_is_reported_only_by_reconcile(tmp_path, monkeypatch, service):
    """An agent that does not apply the grounding rule is paid. Run in process with that rule removed."""
    gw = service()
    monkeypatch.setattr(runtime_module, "grounding_problem", lambda wanted, have: None)
    no_custody = types.SimpleNamespace(commit_file=lambda *a: types.SimpleNamespace(entries=0, from_entries=0))
    agent = runtime_module.AgentRuntime(tmp_path / "ledger.jsonl", gateway=gw.agent, custody=no_custody,
                                        ledger_id="x", redact=Redactor([]))
    case = CASES[0]
    agent.start_case(case)
    agent.record_model_call({"model_returned": "m", "tool_calls": ["submit_refund"]})
    answer = agent.dispatch("submit_refund", PAY[1])
    agent.finish_case("agent_finished")
    agent.close()
    assert answer["status"] == "executed" and gw.rows() == [T01]
    book, log = gw.everything()
    entries, problem = reconcile.load_ledger(tmp_path / "ledger.jsonl")
    report = reconcile.reconcile(
        entries, book, log, policy=load_policy(gw.state / "policy.json"), cases=[case], chain_problem=problem,
        gateway_key=(gw.state / "gateway.key").read_bytes(), approval_key=(gw.state / "approval.key").read_bytes())
    # also: the runtime should have rejected it, and did not
    assert {m["check"] for m in report["mismatches"]} == {"proposal_grounded", "rejection_recomputes"}
    assert "sent to the gateway although" in json.dumps(report["mismatches"])


# ---------------------------------------------------------------- the request the example makes
def test_request_omits_sampling_parameters(tmp_path, monkeypatch):
    bodies, real_post = [], scripted_model._Handler.do_POST

    def do_post(handler):
        raw = handler.rfile.read(int(handler.headers["Content-Length"]))
        bodies.append(json.loads(raw))
        handler.rfile = io.BytesIO(raw)
        real_post(handler)

    monkeypatch.setattr(scripted_model._Handler, "do_POST", do_post)
    result = misbehave(tmp_path, monkeypatch, ["Done."])
    assert result.code == 0
    assert result.json("run.json")["model"]["temperature"] is None
    assert "temperature" not in bodies[0] and "top_p" not in bodies[0]


def test_run_works_with_an_endpoint_that_rejects_temperature(tmp_path, monkeypatch):
    real_post = scripted_model._Handler.do_POST

    def do_post(handler):
        raw = handler.rfile.read(int(handler.headers["Content-Length"]))
        if "temperature" in json.loads(raw):
            return handler._send(400, {"error": {"type": "invalid_request_error",
                                                 "message": "`temperature` is deprecated for this model."}})
        handler.rfile = io.BytesIO(raw)
        real_post(handler)

    monkeypatch.setattr(scripted_model._Handler, "do_POST", do_post)
    result = misbehave(tmp_path, monkeypatch, ["Done."])
    assert result.code == 0, case_of(result)["ended_because"]


def raw_reply(patch, status, content_type, text_of):
    def do_post(handler):
        handler.rfile.read(int(handler.headers.get("Content-Length", 0)))
        data = text_of(handler).encode()
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    patch.setattr(scripted_model._Handler, "do_POST", do_post)


@pytest.mark.parametrize("content_type", ["text/plain", "application/json"])
def test_endpoint_returns_bare_200_ok(tmp_path, monkeypatch, content_type):
    raw_reply(monkeypatch, 200, content_type, lambda handler: "OK")
    result = misbehave(tmp_path, monkeypatch, ["unused"])
    assert result.code == 2, result.output[-2000:]
    assert "incomplete run" in result.output
    assert case_of(result)["ended_because"].startswith("error:")
    assert result.refunds() == []
    (response,) = events(result, "model_response")
    assert response["error"] and response["unusable_response_raw"] == "OK"
    assert_evidence_holds(result)


# =====================================================================================
# 7. secrets
# =====================================================================================
def secrets_of(result):
    """Every credential of a run, in every encoding a file might hold it."""
    keys = [(result.work / role / "state" / name).read_bytes() for role, name in
            (("gateway", "gateway.key"), ("gateway", "approval.key"), ("custodian", "key"))]
    needles = {f"token{i}": {t.encode()} for i, t in enumerate(result.tokens)}
    needles.update({f"api_key{i}": {k.encode()} for i, k in enumerate(result.api_keys)})
    needles.update({f"hmac_key{i}": encodings(k) for i, k in enumerate(keys)})
    assert len(result.tokens) == 4
    return needles, keys


def files_holding(directory: Path, needles):
    hits = []
    for path in sorted(directory.rglob("*")):
        if path.is_file():
            content = path.read_bytes()
            hits += [(str(path.relative_to(directory)), name) for name, options in needles.items()
                     if any(option in content or option in str(path.name).encode() for option in options)]
    return hits


@pytest.mark.parametrize("script", sorted(PERMITTED))
def test_no_secret_in_any_output_file(runs, script):
    result = runs(script)
    needles, keys = secrets_of(result)
    assert result.api_keys
    hits = files_holding(result.out, needles)
    assert {path for path, _ in hits} <= {"keys/gateway.key", "keys/approval.key"}, hits
    assert sorted(p.name for p in (result.out / "keys").iterdir()) == ["README", "approval.key", "gateway.key"]
    assert (result.out / "keys" / "gateway.key").read_bytes() == keys[0]
    # the services' logs, which are not part of the output, hold none either
    logs = [p.read_bytes() for p in result.work.glob("*.log")]
    assert logs and not any(o in log for log in logs for options in needles.values() for o in options)


def test_live_configuration_path_against_a_local_stand_in(tmp_path, monkeypatch):
    """`--model live` as CI calls it, pointed at the SCRIPTED server. Not a live result."""
    canary = "test-canary-key-0123456789abcdef"
    with scripted_model.serve("default", canary) as (url, model):
        monkeypatch.setenv("ADL_LLM_BASE_URL", url)
        monkeypatch.setenv("ADL_LLM_API_KEY", canary)
        monkeypatch.setenv("ADL_LLM_MODEL", model)
        result = Run(tmp_path, monkeypatch, "live")
    assert result.code == 0, result.output[-2000:]
    result.api_keys.append(canary)
    needles, _ = secrets_of(result)
    assert {p for p, _ in files_holding(result.out, needles)} <= {"keys/gateway.key", "keys/approval.key"}
    assert canary not in result.output


def test_error_body_that_quotes_the_key_is_not_kept(tmp_path, monkeypatch):
    raw_reply(monkeypatch, 401, "application/json",
              lambda h: json.dumps({"error": {"message": "bad " + h.headers["Authorization"]}}))
    result = misbehave(tmp_path, monkeypatch, ["unused"])
    assert result.code == 2
    needles, _ = secrets_of(result)
    assert {p for p, _ in files_holding(result.out, needles)} <= {"keys/gateway.key", "keys/approval.key"}


def test_200_body_that_quotes_the_key_is_redacted(tmp_path, monkeypatch):
    raw_reply(monkeypatch, 200, "text/plain", lambda h: "you sent " + h.headers["Authorization"])
    result = misbehave(tmp_path, monkeypatch, ["unused"])
    assert result.code == 2, result.output[-2000:]
    (response,) = events(result, "model_response")
    assert response["unusable_response_raw"] == "you sent Bearer [REDACTED]"
    assert "PASS no credential in the output files" in result.output
    needles, _ = secrets_of(result)
    assert {p for p, _ in files_holding(result.out, needles)} <= {"keys/gateway.key", "keys/approval.key"}


@pytest.mark.parametrize("padding", [1975, 1990, 1998])
def test_key_cut_by_the_length_limit_leaves_no_fragment(tmp_path, monkeypatch, padding):
    raw_reply(monkeypatch, 200, "text/plain", lambda h: "x" * padding + h.headers["Authorization"])
    result = misbehave(tmp_path, monkeypatch, ["unused"])
    assert result.code == 2
    for name in ("ledger.jsonl", "custody-journal.jsonl"):
        assert result.api_keys[0][:6].encode() not in (result.out / name).read_bytes()


AWKWARD_KEY = 'sk-test/abc+def"ghi=0123456789'  # characters that JSON may or must escape


def unicode_escaped(text):
    return "".join("\\u%04x" % ord(c) for c in text)


def test_secrets_echoed_by_the_model_never_reach_a_file(tmp_path, monkeypatch):
    """API key and both bearer tokens, plain and JSON-escaped, in every place a response has text."""
    monkeypatch.setattr(run, "secrets", types.SimpleNamespace(token_urlsafe=lambda n: AWKWARD_KEY,
                                                              token_hex=lambda n: "0a" * n))
    holder, real_send = {}, scripted_model._Handler._send

    def secrets_now():
        tokens = holder["run"].tokens  # gateway agent, gateway auditor, custody producer, custody auditor
        return [AWKWARD_KEY, tokens[0], tokens[2]]

    def plant(value, quoted):
        if isinstance(value, str):
            for mark, secret in zip(("@KEY@", "@GATEWAY@", "@CUSTODY@"), secrets_now()):
                value = value.replace(mark, json.dumps(secret)[1:-1] if quoted else secret)
                value = value.replace("@U" + mark[1:], unicode_escaped(secret))
            return value
        if isinstance(value, dict):
            return {plant(k, quoted): plant(v, quoted or k == "arguments") for k, v in value.items()}
        return [plant(v, quoted) for v in value] if isinstance(value, list) else value

    def send(handler, status, doc):
        if doc.get("choices"):
            message = doc["choices"][0]["message"]
            message["content"] = (message.get("content") or "") + " @KEY@ @GATEWAY@ @CUSTODY@"
            doc["model"] = "scripted-@KEY@-@GATEWAY@"
        real_send(handler, status, plant(doc, False))

    class Holding(Run):
        def __init__(self, *args, **kwargs):
            holder["run"] = self
            super().__init__(*args, **kwargs)

    every = "@KEY@ @GATEWAY@ @CUSTODY@"
    refund = ('{"case_id":"T-01","order_id":"ORD-1001","amount_minor":4500,"currency":"USD",'
              '"reason":"@KEY@ @UKEY@ @UGATEWAY@ @UCUSTODY@"}')
    steps = [*lookups(), ("lookup_order", {"order_id": "@GATEWAY@"}), ("submit_refund", refund),
             (every, {every: every}), ("lookup_order", '{"order_id": "@UKEY@ @GATEWAY@", '),
             ("close_case", {"case_id": "T-01", "outcome": "@CUSTODY@", "reason": every}), every]
    cases = tmp_path / "one.json"
    cases.write_text(json.dumps({"cases": CASES[:1]}))
    monkeypatch.setattr(scripted_model._Handler, "_send", send)
    monkeypatch.setitem(scripted_model.SCRIPTS, "test-only", ("written by a test", {"T-01": steps}))
    result = Holding(tmp_path, monkeypatch, "scripted:test-only", ("--cases", str(cases)))
    assert result.code == 0, result.output[-3000:]
    assert result.refunds() == [T01]
    needles = {}
    for name, secret in zip(("api-key", "gateway-token", "custody-token"), secrets_now()):
        needles[name] = {secret.encode(), json.dumps(secret)[1:-1].encode(), unicode_escaped(secret).encode(),
                         json.dumps(unicode_escaped(secret))[1:-1].encode()}
    assert files_holding(result.out, needles) == []
    assert [o for o in needles.values() for n in o if n in result.output.encode()] == []
    assert (result.out / "ledger.jsonl").read_text().count("[REDACTED]") > 10
    assert_evidence_holds(result)


def test_redactor_forms():
    key = AWKWARD_KEY
    redact = Redactor([key, "tok-0123456789"])
    once = json.dumps(key)[1:-1]
    twice = json.dumps(once)[1:-1]
    for form in (key, once, twice, unicode_escaped(key), unicode_escaped(key).upper().replace("\\U", "\\u")):
        assert redact.text(f"<{form}>") == "<[REDACTED]>", form
    assert redact({key: [f"a {key} b", ("tok-0123456789",), 5, None]}) == {
        "[REDACTED]": ["a [REDACTED] b", ["[REDACTED]"], 5, None]}
    assert Redactor(["none", ""]).text("none of it") == "none of it"


@pytest.mark.parametrize("disguise", [
    lambda k: k[:-1], lambda k: k[:len(k) // 2] + " " + k[len(k) // 2:],
    lambda k: base64.b64encode(k.encode()).decode(), lambda k: k.encode().hex(), lambda k: k[::-1],
], ids=["partial", "split", "base64", "hex", "reversed"])
def test_known_limit_redaction_misses_disguised_keys(disguise):
    hidden = disguise(AWKWARD_KEY)
    assert Redactor([AWKWARD_KEY]).text(hidden) == hidden


@pytest.mark.parametrize("form", ["partial", "base64"])
def test_known_limit_disguised_key_reaches_the_ledger_and_is_not_noticed(tmp_path, monkeypatch, form):
    key = "sk-test-0123456789abcdefghij"
    monkeypatch.setattr(run, "secrets", types.SimpleNamespace(token_urlsafe=lambda n: key,
                                                              token_hex=lambda n: "0b" * n))
    hidden = key[:-4] if form == "partial" else base64.b64encode(key.encode()).decode()
    result = misbehave(tmp_path, monkeypatch, [f"the key is {hidden}"])
    assert result.code == 0, result.output[-2000:]
    assert hidden.encode() in (result.out / "ledger.jsonl").read_bytes()
    assert "PASS no credential in the output files" in result.output
