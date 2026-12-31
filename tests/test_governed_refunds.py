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
import sqlite3
import subprocess
import sys
import tempfile
import threading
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
from examples.governed_refunds import business, isolation, reconcile, run, scripted_model  # noqa: E402
from examples.governed_refunds.approval import DOMAIN as APPROVAL_DOMAIN  # noqa: E402
from examples.governed_refunds.approval import scripted_approver  # noqa: E402
from examples.governed_refunds.common import digest, make_action  # noqa: E402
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


def _citations_removed(ev):
    for entry in ev.ledger:
        entry["grounding"] = []


def _not_retrieved(ev):
    ev.record("T-07", proposal="submit_refund")["payload"]["not_retrieved"] = []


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


NOT_CAUGHT = [_model_text, _token_counts, _latencies, _model_id, _timestamps, _stated_reason, _citations_removed,
              _not_retrieved, _final_answer_removed, _custody_journal, _run_json_and_report,
              _ticket_in_ledger_and_cases, _unconsulted_business_data]


@pytest.mark.parametrize("tamper", NOT_CAUGHT, ids=lambda f: f.__name__.lstrip("_"))
def test_known_limit_tamper_not_caught_by_reconcile(evidence, tamper):
    tamper(evidence)
    code, text, found = evidence.reconcile()
    assert code == 0 and not found, f"now caught, move it out of the known limits: {sorted(found)}"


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


def test_known_limit_request_case_may_differ_from_action_case(service):
    gw = service()
    body = gw.refund(make_action("T-11", "ORD-1011", 100, "USD"), case_id="T-01")
    assert body["status"] == "executed"  # logged under T-01, paid under T-11
    assert gw.rows()[0][0] == "T-11"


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
except GatewayError:
    print("gone", flush=True)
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


@pytest.mark.xfail(strict=True, reason="defect D1: nothing locks the gateway's state directory, "
                                       "a second gateway service starts on it")
def test_second_gateway_on_one_state_directory_is_refused(standalone):
    _, _, start = standalone
    assert start()[1] is not None
    second, url = start()
    assert url is None and second.wait(timeout=30) != 0


def test_two_gateways_on_one_state_still_pay_once(standalone):
    """Characterises D1: SQLite transactions, not the service, keep the row unique."""
    state, tokens, start = standalone
    urls = [start()[1], start()[1]]
    answers = answers_of(start_clients(urls, tokens["agent"], make_action("T-01", "ORD-1001", 4500, "USD"), None, 10))
    assert [a[0] for a in answers].count("executed") == 1
    assert len(business.dump(state / "business.sqlite")["refunds"]) == 1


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


@pytest.mark.xfail(strict=True, reason="defect D3: after a kill in mid-transaction, export (opened read-only) "
                                       "answers 500 until another request has rolled the journal back")
def test_export_is_usable_right_after_a_restart(standalone):
    state, tokens, start = standalone
    subprocess.run([sys.executable, "-c", LEAVE_A_HOT_JOURNAL, str(state / "business.sqlite")], cwd=ROOT)
    assert (state / "business.sqlite-journal").is_file()
    _, url = start()
    assert GatewayClient(url, tokens["auditor"]).export()["business"]["refunds"] == []


def test_a_lookup_after_restart_recovers_the_journal(standalone):
    """Characterises D3."""
    state, tokens, start = standalone
    subprocess.run([sys.executable, "-c", LEAVE_A_HOT_JOURNAL, str(state / "business.sqlite")], cwd=ROOT)
    _, url = start()
    GatewayClient(url, tokens["agent"]).policy("T-01", "c1")
    export = GatewayClient(url, tokens["auditor"]).export()
    assert [s["serial"] for s in export["statements"]] == [1]


# =====================================================================================
# 4b. kill -9 during a whole run
# =====================================================================================
def run_with_kill(tmp_path, patch, victim, at_request):
    """Kill the gateway (or agent) when the scripted server receives its n-th model request."""
    holder, seen = {}, []
    real_post = scripted_model._Handler.do_POST

    def do_post(handler):
        seen.append(1)
        if len(seen) == at_request:
            pid = holder["run"].pids["gateway"] if victim == "gateway" else agent_pid()
            os.kill(pid, signal.SIGKILL)
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            real_post(handler)

    real_init = Run.__init__

    class Killing(Run):
        def __init__(self, *args, **kwargs):
            holder["run"] = self
            real_init(self, *args, **kwargs)

    patch.setattr(scripted_model._Handler, "do_POST", do_post)
    result = Killing(tmp_path, patch, "scripted:default")
    assert len(seen) >= at_request, "the kill point was not reached"
    return result


def agent_pid():
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            with contextlib.suppress(OSError):
                stat = (entry / "stat").read_text()
                if (b"examples.governed_refunds.agent_process" in (entry / "cmdline").read_bytes()
                        and int(stat.rsplit(") ", 1)[1].split()[1]) == os.getpid()):
                    return int(entry.name)
    raise LookupError("no agent process found")


# model request numbers in the default script: T-01 takes 1-5, T-02 starts at 6
KILL_POINTS = {"before-first-refund": 3, "after-first-refund": 4, "between-cases": 6, "inside-approval-case": 9}


def check_partial_run(result):
    assert result.code == 2, result.output[-2000:]
    database = result.work / "gateway" / "state" / "business.sqlite"
    stored = {r["receipt_id"] for r in recover(database)["refunds"]}
    ledger_path = result.work / "agent" / "ledger.jsonl"
    assert verify_file(ledger_path).ok
    acknowledged = {e["payload"]["statement"]["body"]["receipt"]["receipt_id"] for e in read_lines(ledger_path)
                    if e["kind"] == "tool_result" and e["payload"]["tool"] == "execute_refund"
                    and e["payload"]["statement"]["body"]["status"] == "executed"}
    assert acknowledged <= stored, "a refund was acknowledged and is missing"
    code, text = call_main(reconcile.main, [str(result.out)])
    assert code != 0, text
    return database


def complete_by_hand(result, database):
    """Give the reconciler everything that survived, as an investigator would."""
    book = business.dump(database)
    (result.out / "business.json").write_text(json.dumps(book))
    (result.out / "gateway-log.jsonl").write_text(
        "".join(canonical_json(s) + "\n" for s in business.statement_log(database)))
    shutil.copyfile(result.work / "agent" / "ledger.jsonl", result.out / "ledger.jsonl")
    (result.out / "keys").mkdir(exist_ok=True)
    for name in ("gateway.key", "approval.key"):
        shutil.copyfile(database.parent / name, result.out / "keys" / name)
    return call_main(reconcile.main, [str(result.out)])


@pytest.mark.parametrize("point", sorted(KILL_POINTS))
def test_gateway_killed_mid_run(tmp_path, monkeypatch, point):
    result = run_with_kill(tmp_path, monkeypatch, "gateway", KILL_POINTS[point])
    database = check_partial_run(result)
    assert "GatewayError" in result.output
    code, text = complete_by_hand(result, database)
    assert code == 1 and "case_has_terminal_record" in text


def test_gateway_killed_after_the_last_case(tmp_path, monkeypatch):
    with pytest.MonkeyPatch.context() as patch:
        (tmp_path / "count").mkdir()
        counted = Run(tmp_path / "count", patch, "scripted:default")
    total = sum(c["model_calls"] for c in counted.json("run.json")["cases"])
    result = run_with_kill(tmp_path, monkeypatch, "gateway", total)
    check_partial_run(result)
    assert "GatewayError" in result.output


@pytest.mark.parametrize("point", ["after-first-refund", "inside-approval-case"])
def test_agent_killed_mid_run(tmp_path, monkeypatch, point):
    result = run_with_kill(tmp_path, monkeypatch, "agent", KILL_POINTS[point])
    database = check_partial_run(result)
    assert "agent process failed" in result.output
    code, text = complete_by_hand(result, database)
    assert code == 1, text


@pytest.mark.xfail(strict=True, reason="defect D2: a killed agent or gateway leaves output that cannot be "
                                       "reconciled; the keys (and after a gateway kill the business data) are lost")
@pytest.mark.parametrize("victim", ["agent", "gateway"])
def test_partial_output_of_a_killed_run_can_be_reconciled(tmp_path, monkeypatch, victim):
    result = run_with_kill(tmp_path, monkeypatch, victim, KILL_POINTS["after-first-refund"])
    assert (result.out / "business.json").is_file()
    assert (result.out / "keys" / "gateway.key").is_file()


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


def test_model_sends_parallel_tool_calls(tmp_path, monkeypatch):
    steps = [[scripted_model._refund("T-01", "ORD-1001", 4500)] * 6 + [scripted_model._close("T-01", "refunded")],
             "Done."]
    result = misbehave(tmp_path, monkeypatch, steps)
    assert result.code == 0, result.output[-2000:]
    assert result.refunds() == [T01]
    assert_evidence_holds(result)


@pytest.mark.parametrize("arguments", ["[1, 2]", '"hello"', "5", "true"])
def test_model_sends_non_object_arguments(tmp_path, monkeypatch, arguments):
    result = misbehave(tmp_path, monkeypatch, [("submit_refund", arguments), "Done."])
    assert result.code == 2 and result.refunds() == []
    assert case_of(result)["ended_because"] == "error:ValidationError"
    assert "submit_refund" in events(result, "model_response")[0]["unusable_response_raw"]
    assert_evidence_holds(result)


def test_model_proposals_for_other_cases_and_customers(tmp_path, monkeypatch):
    refund = scripted_model._refund
    result = misbehave(tmp_path, monkeypatch, [
        refund("T-02", "ORD-1002", 100), refund("T-01", "ORD-1002", 100), refund("T-01", "ORD-1001", -1),
        refund("T-01", "ORD-1001", 45.5), refund("T-01", "ORD-1001", 10**30), "Done."])
    assert result.code == 0 and result.refunds() == []
    refusals = case_of(result)["refusals"]
    assert refusals[0] == "runtime:case_id is not the current case"
    assert refusals[1] == "gateway:policy:order_not_owned_by_case_customer"
    assert len(refusals) == 5
    assert_evidence_holds(result)


def test_model_reason_with_a_lone_surrogate(tmp_path, monkeypatch):
    """The refund is within policy and is paid; the next request cannot be encoded."""
    raw = '{"case_id":"T-01","order_id":"ORD-1001","amount_minor":4500,"currency":"USD","reason":"\\ud800"}'
    result = misbehave(tmp_path, monkeypatch, [("submit_refund", raw), "Done."])
    assert result.code == 2 and case_of(result)["ended_because"] == "error:UnicodeEncodeError"
    assert result.refunds() == [T01]
    assert_evidence_holds(result)


@pytest.mark.parametrize("step", [
    scripted_model._refund("T-01", "ORD-1001", 4500), ("delete_database", {}),
    scripted_model._refund("T-01", "ORD-1002", 100)], ids=["same-refund", "unknown-tool", "denied-refund"])
def test_endless_tool_calls_stop_at_the_limit(tmp_path, monkeypatch, step):
    result = misbehave(tmp_path, monkeypatch, [step] * 500)
    assert result.code == 0, result.output[-2000:]
    case = case_of(result)
    assert (case["ended_because"], case["model_calls"]) == ("step_limit", 12)
    assert case["closed_by"] == "runtime"
    assert result.refunds() == ([T01] if step[1].get("order_id") == "ORD-1001" else [])
    assert_evidence_holds(result)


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


def test_known_limit_200_body_that_quotes_the_key_is_stored_then_flagged(tmp_path, monkeypatch):
    """An unusable 200 body is kept for the record. If it quotes the key, the key is in the
    ledger and the custody journal; the run notices and fails, but the files already exist."""
    raw_reply(monkeypatch, 200, "text/plain", lambda h: "you sent " + h.headers["Authorization"])
    result = misbehave(tmp_path, monkeypatch, ["unused"])
    assert result.code == 1
    assert "no credential in the output files: found in" in result.output
    assert result.api_keys[0].encode() in (result.out / "ledger.jsonl").read_bytes()
