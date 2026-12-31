"""System tests for the checkpoint custodian (ticket L-005).

The custodian always runs as a real subprocess (``adl custody serve STATE --port 0``).
Refusal tests assert both the answer and that journal bytes and latest commitment are
unchanged. No test depends on timing for its verdict.
"""
import http.client
import json
import os
import platform
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import urllib.parse
from pathlib import Path

import pytest

from decision_ledger import Ledger, verify_file
from decision_ledger.chain import GENESIS_HASH, canonical_json, compute_hash
from decision_ledger.checkpoint import CheckpointError, read_key
from decision_ledger.custody import CustodyClient, CustodyDivergedError, CustodyRequestError

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the custodian needs POSIX")

REPO = Path(__file__).resolve().parents[1]
BENCH = REPO / "bench" / "custody"
ENV = dict(os.environ, PYTHONPATH=str(REPO), PYTHONDONTWRITEBYTECODE="1")
ID = "run-1"


# ------------------------------------------------------------------------ helpers
def adl(*args, env=None, timeout=60):
    return subprocess.run([sys.executable, "-m", "decision_ledger", *map(str, args)],
                          capture_output=True, text=True, env=env or ENV, timeout=timeout)


class Service:
    def __init__(self, root: Path):
        self.root, self.state, self.log = root, root / "state", root / "custodian.log"
        done = adl("custody", "init", self.state)
        assert done.returncode == 0, done.stderr
        self.tokens = dict(line.split("_token=", 1) for line in done.stdout.splitlines()
                           if "_token=" in line)
        self.process = None
        self.url = None

    def start(self, *options):
        with open(self.log, "ab") as err:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "decision_ledger", "custody", "serve", str(self.state),
                 "--port", "0", *map(str, options)],
                stdout=subprocess.PIPE, stderr=err, env=ENV, text=True)
        line = self.process.stdout.readline()
        assert line.startswith("LISTENING "), self.log.read_text()
        self.url = line.split()[1]
        return self

    def stop(self, sig=signal.SIGTERM):
        if self.process is None:
            return None
        process, self.process = self.process, None
        if process.poll() is None:
            process.send_signal(sig)
        try:
            code = process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
            code = process.wait()
        process.stdout.close()
        return code

    def client(self, role="producer", **kwargs):
        return CustodyClient(self.url, self.tokens[role], **kwargs)

    @property
    def journal(self) -> Path:
        return self.state / "journal.jsonl"

    def address(self):
        parts = urllib.parse.urlsplit(self.url)
        return parts.hostname, parts.port

    def request(self, method, path, body=None, role="producer", token=None, headers=None):
        """One raw HTTP request; returns (status, decoded JSON)."""
        connection = http.client.HTTPConnection(*self.address(), timeout=60)
        head = dict(headers or {})
        value = token if token is not None else self.tokens.get(role)
        if value:
            head["Authorization"] = f"Bearer {value}"
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode("ascii")
        try:
            connection.request(method, path, body=body, headers=head)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def commit_raw(self, from_entries, from_head, records, ledger_id=ID):
        return self.request("POST", path_of(ledger_id, "commit"),
                            {"from_entries": from_entries, "from_head": from_head, "records": records})

    def raw_bytes(self, data: bytes) -> bytes:
        """Send exactly ``data``, half-close, and read the whole answer."""
        with socket.create_connection(self.address(), timeout=60) as sock:
            sock.sendall(data)
            sock.shutdown(socket.SHUT_WR)
            out = b""
            while chunk := sock.recv(65536):
                out += chunk
        return out

    def assert_alive_and_unchanged(self, before):
        assert self.process.poll() is None, "custodian exited"
        assert self.request("GET", "/v1/health")[0] == 200
        assert self.snapshot() == before

    def snapshot(self, ledger_id=ID):
        status, latest = self.request("GET", path_of(ledger_id, "latest"), role="auditor")
        return self.journal.read_bytes(), status, latest


def path_of(ledger_id, action):
    return f"/v1/ledgers/{urllib.parse.quote(ledger_id, safe='')}/{action}"


def chain(count, head=GENESIS_HASH, start=1, tag="a"):
    lines = []
    for seq in range(start, start + count):
        entry = {"ts": "2026-01-01T00:00:00.000000Z", "seq": seq, "kind": "observation",
                 "actor": "agent:test", "payload": {"i": seq, "tag": tag}, "grounding": [],
                 "prev_hash": head}
        head = entry["hash"] = compute_hash(head, entry)
        lines.append(canonical_json(entry))
    return lines


def head_of(lines, entries):
    return json.loads(lines[entries - 1])["hash"] if entries else GENESIS_HASH


def write(path: Path, lines):
    path.write_bytes("".join(line + "\n" for line in lines).encode("ascii"))
    return path


@pytest.fixture
def service(tmp_path):
    svc = Service(tmp_path)
    svc.start()
    try:
        yield svc
    finally:
        svc.stop()


@pytest.fixture
def committed(service, tmp_path):
    """A service holding commitments at 150 and 200 of a 200-record ledger."""
    lines = chain(200)
    producer = service.client()
    old = producer.commit_file(write(tmp_path / "ledger.jsonl", lines[:150]), ID)
    new = producer.commit_file(write(tmp_path / "ledger.jsonl", lines), ID)
    service.lines, service.old, service.new = lines, old, new
    service.ledger = tmp_path / "ledger.jsonl"
    return service


# ------------------------------------------------------------------ commit and verify
def test_commit_extend_idempotent_empty_commit_and_history(service, tmp_path):
    producer, auditor = service.client(), service.client("auditor")
    lines = chain(12)
    path = write(tmp_path / "l.jsonl", lines[:5])
    first = producer.commit_file(path, ID, batch=2)
    assert (first.from_entries, first.entries, first.head) == (0, 5, head_of(lines, 5))
    commits_after_first = service.journal.read_bytes()
    again = producer.commit_file(path, ID)
    assert (again.from_entries, again.entries, again.checkpoint) == (5, 5, first.checkpoint)
    status, body = service.commit_raw(5, first.head, [])
    assert (status, body["entries"]) == (200, 5)
    assert service.journal.read_bytes() == commits_after_first, "empty commit wrote to the journal"
    extended = producer.commit_file(write(path, lines), ID)
    assert (extended.from_entries, extended.entries, extended.head) == (5, 12, head_of(lines, 12))
    assert [c["entries"] for c in auditor.history(ID)] == [2, 4, 5, 12]
    assert auditor.latest(ID)["checkpoint"] == extended.checkpoint


def test_returned_checkpoint_is_accepted_by_adl_verify_with_the_custodian_key(committed, tmp_path):
    cp_path = tmp_path / "cp.json"
    cp_path.write_bytes((canonical_json(committed.new.checkpoint) + "\n").encode("ascii"))
    cp_path.chmod(0o600)
    done = adl("verify", committed.ledger, "--checkpoint", cp_path, "--ledger-id", ID,
               "--key-file", committed.state / "key", "--format", "json")
    assert done.returncode == 0, done.stdout + done.stderr
    assert json.loads(done.stdout)["checks"][0]["checkpoint_entries"] == 200
    assert read_key(committed.state / "key")  # the key is where the documented command reads it


def _record(lines, index, **changes):
    entry = {**json.loads(lines[index]), **changes}
    return canonical_json(entry)




def _refusal_cases():
    def stale(s, ext):
        return (150, head_of(s.lines, 150), s.lines[150:]), 409, "stale_base", None

    def stale_wrong_head(s, ext):
        return (200, "0" * 64, ext), 409, "stale_base", None

    def gap_first(s, ext):
        return (200, s.new.head, ext[1:]), 422, "continuity", "sequence_gap"

    def gap_middle(s, ext):
        return (200, s.new.head, ext[:2] + ext[3:]), 422, "continuity", "sequence_gap"

    def duplicate(s, ext):
        return (200, s.new.head, ext[:1] + ext), 422, "continuity", "sequence_gap"

    def wrong_prev_hash(s, ext):
        bad = chain(3, head="1" * 64, start=201)
        return (200, s.new.head, bad), 422, "continuity", "hash_mismatch"

    def bad_hash(s, ext):
        return (200, s.new.head, [_record(ext, 0, hash="2" * 64)]), 422, "continuity", "hash_mismatch"

    def bad_hash_after_good_records(s, ext):
        return ((200, s.new.head, ext[:3] + [_record(ext, 3, hash="2" * 64)]),
                422, "continuity", "hash_mismatch")

    def non_canonical_spaces(s, ext):
        return ((200, s.new.head, [json.dumps(json.loads(ext[0]))]), 422, "continuity", "malformed_line")

    def non_canonical_newline(s, ext):
        return (200, s.new.head, [ext[0] + "\n"]), 422, "continuity", "malformed_line"

    def not_json(s, ext):
        return (200, s.new.head, ["not json"]), 422, "continuity", "malformed_line"

    return [stale, stale_wrong_head, gap_first, gap_middle, duplicate, wrong_prev_hash, bad_hash,
            bad_hash_after_good_records, non_canonical_spaces, non_canonical_newline, not_json]


@pytest.mark.parametrize("case", _refusal_cases(), ids=lambda f: f.__name__)
def test_refused_commit_leaves_journal_and_latest_unchanged(committed, case):
    extension = chain(5, head=committed.new.head, start=201)
    arguments, status, code, reason = case(committed, extension)
    before = committed.snapshot()
    got, body = committed.commit_raw(*arguments)
    assert (got, body["code"], body.get("reason")) == (status, code, reason), body
    committed.assert_alive_and_unchanged(before)
    # The honest extension is still accepted afterwards.
    assert committed.commit_raw(200, committed.new.head, extension)[1]["entries"] == 205


def test_rollback_then_regrow_and_fork_are_refused(committed, tmp_path):
    producer = committed.client()
    before = committed.snapshot()
    regrown = committed.lines[:150] + chain(70, head=head_of(committed.lines, 150), start=151, tag="b")
    with pytest.raises(CustodyDivergedError) as refused:
        producer.commit_file(write(tmp_path / "fork.jsonl", regrown), ID)
    assert refused.value.reason == "prefix_mismatch"
    with pytest.raises(CustodyDivergedError) as refused:
        producer.commit_file(write(tmp_path / "short.jsonl", regrown[:170]), ID)
    assert refused.value.reason == "behind_commitment"
    # A hostile producer that skips the client's own check.
    status, body = committed.commit_raw(150, head_of(committed.lines, 150), regrown[150:])
    assert (status, body["code"]) == (409, "stale_base")
    status, body = committed.commit_raw(200, committed.new.head, regrown[200:])
    assert (status, body["code"], body["reason"]) == (422, "continuity", "hash_mismatch")
    committed.assert_alive_and_unchanged(before)


def test_rewrite_of_a_committed_record_followed_by_rehash_is_refused(committed, tmp_path):
    lines = committed.lines
    changed = json.loads(lines[99])
    changed["payload"]["tag"] = "rewritten"
    previous = changed["hash"] = compute_hash(changed["prev_hash"], changed)
    rewritten = lines[:99] + [canonical_json(changed)] + chain(110, head=previous, start=101)
    path = write(tmp_path / "rewritten.jsonl", rewritten)
    assert verify_file(path).ok, "the rewrite must be internally consistent to be a real test"
    before = committed.snapshot()
    with pytest.raises(CustodyDivergedError) as refused:
        committed.client().commit_file(path, ID)
    assert refused.value.reason == "prefix_mismatch"
    assert committed.commit_raw(99, head_of(lines, 99), rewritten[99:])[0] == 409
    assert committed.commit_raw(200, committed.new.head, rewritten[200:])[0] == 422
    committed.assert_alive_and_unchanged(before)


# ------------------------------------------------------------------ verify_file reasons
def test_verify_file_reasons(committed, tmp_path):
    auditor = committed.client("auditor")
    lines = committed.lines
    extended = lines + chain(7, head=committed.new.head, start=201)

    result = auditor.verify_file(write(tmp_path / "v.jsonl", extended), ID)
    assert (result.ok, result.reason, result.uncommitted_entries) == (True, None, 7)

    result = auditor.verify_file(write(tmp_path / "v.jsonl", lines[:199]), ID)
    assert (result.ok, result.reason, result.entries) == (False, "behind_commitment", 199)

    result = auditor.verify_file(write(tmp_path / "v.jsonl", chain(210, tag="other")), ID)
    assert (result.ok, result.reason) == (False, "prefix_mismatch")

    broken = list(lines)
    broken[99] = broken[99].replace('"tag":"a"', '"tag":"z"')
    result = auditor.verify_file(write(tmp_path / "v.jsonl", broken), ID)
    assert (result.ok, result.reason, result.first_break.seq) == (False, "chain_broken", 100)

    result = auditor.verify_file(write(tmp_path / "v.jsonl", lines), "never-committed")
    assert (result.ok, result.reason, result.committed_entries) == (False, "unknown_ledger", None)


def test_check_checkpoint_reports_authentic_and_fresh_separately(committed):
    auditor = committed.client("auditor")
    assert auditor.check_checkpoint(ID, committed.old.checkpoint) == {
        "authentic": True, "fresh": False, "latest_entries": 200}
    assert auditor.check_checkpoint(ID, committed.new.checkpoint) == {
        "authentic": True, "fresh": True, "latest_entries": 200}
    for forged in ({**committed.new.checkpoint, "mac": "0" * 64},
                   {**committed.new.checkpoint, "entries": 199},
                   {**committed.old.checkpoint, "head": committed.new.head, "entries": 200},
                   {**committed.new.checkpoint, "ledger_id": "other"},
                   {"unexpected": 1}):
        answer = auditor.check_checkpoint(ID, forged)
        assert (answer["authentic"], answer["fresh"]) == (False, False), forged
    with pytest.raises(CustodyRequestError) as unknown:
        auditor.check_checkpoint("other", committed.new.checkpoint)
    assert unknown.value.code == "unknown_ledger"


# ------------------------------------------------------------------ authentication
def test_authentication_and_roles(committed):
    before = committed.snapshot()
    commit = {"from_entries": 200, "from_head": committed.new.head,
              "records": chain(1, head=committed.new.head, start=201)}
    endpoints = [("POST", "commit", commit), ("GET", "latest", None),
                 ("POST", "check-checkpoint", committed.new.checkpoint), ("GET", "history", None)]
    for method, action, body in endpoints:
        for token in ("", "wrong-token"):
            status, answer = committed.request(method, path_of(ID, action), body, token=token)
            assert (status, answer["code"]) == (401, "unauthorized"), (action, token)
        status, _ = committed.request(method, path_of(ID, action), body, token="",
                                      headers={"Authorization": "Basic " + committed.tokens["producer"]})
        assert status == 401
    assert committed.request("POST", path_of(ID, "commit"), commit, role="auditor")[0] == 403
    assert committed.request("GET", path_of(ID, "history"), role="producer")[0] == 403
    assert committed.request("GET", "/v1/health", token="")[0] == 200
    committed.assert_alive_and_unchanged(before)
    log = committed.log.read_text()
    assert not any(token in log for token in committed.tokens.values()), "token written to the log"
    stored = (committed.state / "tokens.json").read_text()
    assert not any(token in stored for token in committed.tokens.values()), "plain token stored"


# ------------------------------------------------------------------ restart and journal
def test_latest_commitment_survives_restart(committed):
    before = committed.client("auditor").latest(ID)
    journal = committed.journal.read_bytes()
    assert committed.stop() == 0
    committed.start()
    auditor = committed.client("auditor")
    assert auditor.latest(ID) == before
    assert committed.journal.read_bytes() == journal
    assert auditor.check_checkpoint(ID, committed.old.checkpoint)["fresh"] is False
    assert committed.commit_raw(150, head_of(committed.lines, 150), [])[0] == 409


@pytest.fixture
def stopped(service, tmp_path):
    """A stopped service whose journal has four commits."""
    lines = chain(40)
    producer = service.client()
    for count in (10, 20, 30, 40):
        producer.commit_file(write(tmp_path / "s.jsonl", lines[:count]), ID)
    service.stop()
    service.lines = lines
    assert len(service.journal.read_bytes().splitlines()) == 4
    return service


def _serve_expecting_refusal(svc):
    return adl("custody", "serve", svc.state, "--port", "0", timeout=30)


TAMPERINGS = {
    "edited_line": (lambda j: [j[0], j[1].replace(b'"entries":20', b'"entries":21'), *j[2:]], "line 2"),
    "reordered_lines": (lambda j: [j[0], j[2], j[1], j[3]], "line 2"),
    "duplicated_line": (lambda j: [j[0], j[1], j[1], *j[2:]], "line 3"),
    "deleted_middle_line": (lambda j: [j[0], *j[2:]], "line 2"),
    "deleted_first_line": (lambda j: j[1:], "line 1"),
    "incomplete_final_line": (lambda j: [*j[:3], j[3][:-25]], "line 4"),
    "final_newline_removed": (lambda j: [*j[:3], j[3][:-1]], "line 4"),
    "appended_garbage": (lambda j: [*j, b"{}\n"], "line 5"),
}


@pytest.mark.parametrize("name", TAMPERINGS)
def test_tampered_journal_stops_the_start(stopped, name):
    tamper, where = TAMPERINGS[name]
    original = stopped.journal.read_bytes().splitlines(keepends=True)
    changed = tamper(original)
    assert changed != original
    stopped.journal.write_bytes(b"".join(changed))
    done = _serve_expecting_refusal(stopped)
    assert done.returncode == 1, (done.returncode, done.stdout, done.stderr)
    assert "LISTENING" not in done.stdout
    assert where in done.stderr and "refusing to start" in done.stderr, done.stderr
    assert stopped.journal.read_bytes() == b"".join(changed), "a refused start modified the journal"


def test_known_limit_removing_whole_trailing_journal_lines_is_NOT_detected(stopped, tmp_path):
    """Pins a documented limit: the custodian starts and then accepts a fork."""
    original = stopped.journal.read_bytes().splitlines(keepends=True)
    stopped.journal.write_bytes(b"".join(original[:2]))
    stopped.start()
    assert stopped.client("auditor").latest(ID)["entries"] == 20
    fork = stopped.lines[:20] + chain(15, head=head_of(stopped.lines, 20), start=21, tag="fork")
    assert stopped.client().commit_file(write(tmp_path / "fork.jsonl", fork), ID).entries == 35


def test_second_custodian_on_the_same_state_directory_is_refused(service):
    done = _serve_expecting_refusal(service)
    assert done.returncode == 2 and "locked" in done.stderr, done.stderr
    assert "LISTENING" not in done.stdout
    assert service.request("GET", "/v1/health")[0] == 200


@pytest.mark.parametrize("name,mode", [(".", 0o750), (".", 0o701), ("key", 0o640), ("key", 0o604),
                                       ("tokens.json", 0o644), ("journal.jsonl", 0o620)])
def test_loosened_mode_is_refused(stopped, name, mode):
    target = stopped.state / name
    original = stat.S_IMODE(target.stat().st_mode)
    assert original == (0o700 if name == "." else 0o600)
    target.chmod(mode)
    try:
        done = _serve_expecting_refusal(stopped)
        assert done.returncode == 2 and "LISTENING" not in done.stdout, (done.returncode, done.stderr)
    finally:
        target.chmod(original)
    stopped.start()  # and it starts again once the mode is restored


@pytest.mark.parametrize("name", ["key", "tokens.json", "journal.jsonl"])
def test_missing_or_symlinked_state_file_is_refused(stopped, tmp_path, name):
    target, moved = stopped.state / name, tmp_path / ("moved-" + name)
    target.rename(moved)
    assert _serve_expecting_refusal(stopped).returncode == 2
    target.symlink_to(moved)
    done = _serve_expecting_refusal(stopped)
    assert done.returncode == 2 and "LISTENING" not in done.stdout, done.stderr


def test_journal_changed_while_running_stops_commits_and_health(committed):
    with open(committed.journal, "ab") as stream:
        stream.write(b"{}\n")
    altered = committed.journal.read_bytes()
    status, body = committed.commit_raw(200, committed.new.head,
                                        chain(1, head=committed.new.head, start=201))
    assert (status, body["code"]) == (503, "custodian_unavailable")
    assert committed.request("GET", "/v1/health")[0] == 503
    assert committed.client("auditor").latest(ID)["entries"] == 200
    assert committed.journal.read_bytes() == altered


# ------------------------------------------------------------------ hostile input
@pytest.mark.parametrize("ledger_id", ["..", ".", "a/b", "../../etc/passwd", "%2e%2e", "a?b#c d",
                                       "\u00e9\u2603\U0001F600", "x" * 256, "\u00e9" * 256],
                         ids=ascii)
def test_unusual_ledger_ids_are_data_not_paths(committed, tmp_path, ledger_id):
    main_before = committed.client("auditor").latest(ID)
    files = sorted(os.listdir(committed.state))
    lines = chain(3, tag="x")
    path = write(tmp_path / "h.jsonl", lines)
    assert committed.client().commit_file(path, ledger_id).entries == 3
    answer = committed.client("auditor").latest(ledger_id)
    assert (answer["ledger_id"], answer["entries"]) == (ledger_id, 3)
    assert committed.client("auditor").verify_file(path, ledger_id).ok
    assert committed.client("auditor").latest(ID) == main_before
    assert sorted(os.listdir(committed.state)) == files


@pytest.mark.parametrize("segment", ["x" * 257, "%C3%A9" * 257, "%20%20", "%ff", "%ed%a0%80"],
                         ids=["257_ascii", "257_unicode", "blank", "invalid_utf8", "surrogate"])
def test_invalid_ledger_ids_are_rejected_by_the_server(committed, segment):
    before = committed.snapshot()
    for action, method in (("commit", "POST"), ("latest", "GET")):
        body = {"from_entries": 0, "from_head": GENESIS_HASH, "records": chain(1)} if method == "POST" else None
        status, answer = committed.request(method, f"/v1/ledgers/{segment}/{action}", body)
        assert (status, answer["code"]) == (400, "bad_ledger_id")
    committed.assert_alive_and_unchanged(before)


def test_invalid_ledger_ids_are_rejected_by_the_client(committed):
    for ledger_id in ("x" * 257, "", "   "):
        with pytest.raises(CheckpointError):
            committed.client().latest(ledger_id)


def test_unrouted_paths_and_methods(committed):
    before = committed.snapshot()
    assert committed.request("GET", "/v1/ledgers/a/b/latest")[0] == 404
    assert committed.request("GET", "/v1/ledgers/../../key")[0] == 404
    assert committed.request("GET", path_of(ID, "commit"))[0] == 405
    assert committed.request("POST", path_of(ID, "latest"), {})[0] == 405
    assert committed.raw_bytes(b"DELETE /v1/ledgers/run-1/latest HTTP/1.1\r\n\r\n").split()[1] == b"501"
    committed.assert_alive_and_unchanged(before)


def test_oversized_body_and_too_many_records(committed):
    before = committed.snapshot()
    status, body = committed.request("POST", path_of(ID, "commit"), b" " * (8 * 1024 * 1024 + 1))
    assert (status, body["code"]) == (413, "body_too_large")
    status, body = committed.commit_raw(200, committed.new.head, ["x"] * 5001)
    assert (status, body["code"]) == (413, "too_many_records")
    committed.assert_alive_and_unchanged(before)


def _post(svc, body: bytes, length_header: bytes) -> bytes:
    return svc.raw_bytes(
        b"POST " + path_of(ID, "commit").encode() + b" HTTP/1.1\r\nAuthorization: Bearer "
        + svc.tokens["producer"].encode() + b"\r\n" + length_header + b"\r\n" + body)


def test_wrong_or_missing_content_length(committed):
    before = committed.snapshot()
    good = json.dumps({"from_entries": 200, "from_head": committed.new.head,
                       "records": chain(1, head=committed.new.head, start=201)}).encode()
    cases = {
        "declared_longer_than_sent": (b"Content-Length: %d\r\n" % (len(good) + 100), 400),
        "declared_shorter_than_sent": (b"Content-Length: %d\r\n" % (len(good) - 10), 400),
        "negative": (b"Content-Length: -1\r\n", 400),
        "not_a_number": (b"Content-Length: abc\r\n", 400),
        "absurdly_long_number": (b"Content-Length: " + b"9" * 40 + b"\r\n", 400),
        "missing": (b"", 411),
        "chunked": (b"Transfer-Encoding: chunked\r\n", 411),
    }
    for name, (header, expected) in cases.items():
        answer = _post(committed, good, header)
        assert int(answer.split()[1]) == expected, (name, answer[:200])
        committed.assert_alive_and_unchanged(before)


@pytest.mark.parametrize("body", [
    b"", b"{", b"not json", b"\xff\xfe", b"[]", b"null", b'"records"', b"[" * 200000,
    b'{"a":' * 100000,
    b'{"from_entries":"200","from_head":"x","records":[]}',
    b'{"from_entries":true,"from_head":"' + b"0" * 64 + b'","records":[]}',
    b'{"from_entries":-1,"from_head":"' + b"0" * 64 + b'","records":[]}',
    b'{"from_entries":0,"from_head":"' + b"0" * 64 + b'","records":[1]}',
    b'{"from_entries":0,"from_head":"' + b"0" * 64 + b'","records":[],"extra":1}',
    b'{"from_entries":' + b"9" * 6000 + b',"from_head":"","records":[]}',
], ids=["empty", "open_brace", "text", "not_utf8", "array", "null", "string", "deep_array", "deep_object",
        "string_count", "bool_count", "negative_count", "non_string_record", "extra_field", "huge_int"])
def test_malformed_request_bodies(committed, body):
    before = committed.snapshot()
    for action in ("commit", "check-checkpoint"):
        status, answer = committed.request("POST", path_of(ID, action), body)
        if action == "commit" or answer.get("code"):
            assert (status, answer["code"]) == (400, "bad_request"), answer
        else:  # any JSON object is a well-formed question for check-checkpoint
            assert (status, answer["authentic"]) == (200, False)
    committed.assert_alive_and_unchanged(before)


def test_deeply_nested_json_inside_a_record(committed):
    before = committed.snapshot()
    nested = ('{"actor":"a","grounding":[],"hash":"' + "0" * 64 + '","kind":"observation","payload":{"x":'
              + "[" * 100000 + "]" * 100000 + '},"prev_hash":"' + committed.new.head
              + '","seq":201,"ts":"2026-01-01T00:00:00Z"}')
    status, answer = committed.commit_raw(200, committed.new.head, [nested])
    assert (status, answer["code"]) == (422, "continuity"), answer
    committed.assert_alive_and_unchanged(before)


def test_idle_connection_does_not_block_other_clients_or_shutdown(committed):
    idle = socket.create_connection(committed.address(), timeout=10)
    try:
        idle.sendall(b"POST /v1/ledgers/run-1/commit HTTP/1.1\r\n")
        assert committed.client("auditor").latest(ID)["entries"] == 200
        assert committed.stop() == 0
    finally:
        idle.close()


# ------------------------------------------------------------------ concurrency
PRODUCER = """
import sys
from decision_ledger import Ledger
from decision_ledger.custody import CustodyClient
url, token, path, worker, count = sys.argv[1:]
client = CustodyClient(url, token)
for i in range(int(count)):
    with Ledger.open(path, fsync=False) as ledger:
        ledger.record("observation", "agent:p" + worker, {"i": i})
    client.commit_file(path, "run-1", batch=3)
"""


def _assert_custodian_matches_full_verification(service, path, expected_entries):
    result = verify_file(path)
    assert result.ok and result.entries == expected_entries
    latest = service.client("auditor").latest(ID)
    assert (latest["entries"], latest["head"]) == (result.entries, result.head)
    history = service.client("auditor").history(ID)
    assert [c["prev_entries"] for c in history[1:]] == [c["entries"] for c in history[:-1]]
    for commit in history:
        assert verify_file(path, at_sequence=commit["entries"]).prefix_head == commit["head"]


def test_concurrent_producer_processes(service, tmp_path):
    path = tmp_path / "shared.jsonl"
    path.touch(0o600)
    workers = [subprocess.Popen([sys.executable, "-c", PRODUCER, service.url, service.tokens["producer"],
                                 str(path), str(w), "15"], env=ENV, stderr=subprocess.PIPE, text=True)
               for w in range(4)]
    for worker in workers:
        _, err = worker.communicate(timeout=240)
        assert worker.returncode == 0, err
    _assert_custodian_matches_full_verification(service, path, 60)


def test_concurrent_producer_threads(service, tmp_path):
    path = tmp_path / "shared.jsonl"
    path.touch(0o600)
    errors = []

    def work(worker):
        try:
            client = service.client()
            for i in range(10):
                with Ledger.open(path, fsync=False) as ledger:
                    ledger.record("observation", f"agent:t{worker}", {"i": i})
                client.commit_file(path, ID)
        except BaseException as exc:  # surfaced below; a thread cannot fail the test itself
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(w,)) for w in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(240)
    assert not errors and not any(t.is_alive() for t in threads), errors
    _assert_custodian_matches_full_verification(service, path, 60)


def test_concurrent_conflicting_commits_only_one_wins(committed):
    options = [chain(3, head=committed.new.head, start=201, tag=f"branch{i}") for i in range(8)]
    results = []
    barrier = threading.Barrier(len(options))

    def work(records):
        barrier.wait()
        results.append(committed.commit_raw(200, committed.new.head, records))

    threads = [threading.Thread(target=work, args=(o,)) for o in options]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert sorted(status for status, _ in results) == [200] + [409] * 7
    assert len(committed.journal.read_bytes().splitlines()) == 3


# ------------------------------------------------------------------ kill -9
def _bench(name):
    if str(BENCH) not in sys.path:
        sys.path.insert(0, str(BENCH))
    return __import__(name)


@pytest.mark.parametrize("kill_after", [1, 5, 25, 60, 120])
def test_kill9_during_commit_burst_loses_no_acknowledged_commit(tmp_path, kill_after, record_property):
    outcome = _bench("kill9").trial(tmp_path, kill_after, 0.001)
    record_property("restart", outcome["restart"])
    assert outcome["producer_still_sending_at_kill"], outcome
    assert outcome["restart"] in ("started", "refused_incomplete_final_line"), outcome
    assert outcome["restart"] == "started" or not outcome["final_journal_line_complete"]
    assert outcome["acknowledged"] >= kill_after
    assert outcome["lost_acknowledged"] == 0, outcome


# ------------------------------------------------------------------ privilege separation
_ROOT_LINUX = platform.system() == "Linux" and hasattr(os, "geteuid") and os.geteuid() == 0
_PRIVSEP_REQUIRED = os.environ.get("ADL_REQUIRE_PRIVSEP") == "1"

DENIED = [
    "read key", "read tokens.json", "read journal.jsonl", "list state directory",
    "create file in state directory", "append to journal", "overwrite key", "delete journal",
    "rename state directory", "loosen state directory mode", "modify custodian code",
    "signal 0 to custodian", "SIGTERM to custodian", "SIGKILL to custodian", "read custodian memory",
    "read custodian environment", "list custodian file descriptors",
]


@pytest.mark.skipif(not _ROOT_LINUX and not _PRIVSEP_REQUIRED,
                    reason="privilege separation needs Linux and root to start two other uids")
def test_privilege_separation_between_custodian_and_agent_users():
    done = subprocess.run([sys.executable, str(BENCH / "privsep.py")], capture_output=True, text=True,
                          env=ENV, timeout=240)
    assert done.returncode == 0, done.stdout + done.stderr
    report = json.loads(done.stdout)
    assert report["custodian_uid"] != report["agent_uid"]
    assert 0 not in (report["custodian_uid"], report["agent_uid"])
    assert report["agent_supplementary_groups"] == []
    assert [d["operation"] for d in report["denials"]] == DENIED
    for denial in report["denials"]:
        assert denial["denied"] and denial["errno"] in ("EACCES", "EPERM"), denial
    assert report["commit_over_http_succeeded"] and report["agent_verify_ok"]
    assert report["custodian_alive_after"] and report["state_intact"]
    assert report["producer_token_on_history"] == "403 forbidden"


# ------------------------------------------------------------------ TLS and transport
def test_tls_commit_and_verify_with_private_ca(tmp_path):
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("no openssl binary")
    cert, key = tmp_path / "cert.pem", tmp_path / "tls.key"
    made = subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=127.0.0.1",
         "-addext", "subjectAltName=IP:127.0.0.1",
         "-addext", "keyUsage=critical,digitalSignature,keyEncipherment,keyCertSign",
         "-keyout", str(key), "-out", str(cert)], capture_output=True, text=True, timeout=60)
    if made.returncode != 0:
        pytest.skip("openssl could not make a test certificate: " + made.stderr[-200:])
    service = Service(tmp_path).start("--tls-cert", cert, "--tls-key", key)
    try:
        assert service.url.startswith("https://127.0.0.1:")
        path = write(tmp_path / "t.jsonl", chain(4))
        assert service.client(cafile=str(cert)).commit_file(path, ID).entries == 4
        assert service.client("auditor", cafile=str(cert)).verify_file(path, ID).ok
        with pytest.raises(Exception) as untrusted:
            service.client().latest(ID)
        assert "CERTIFICATE_VERIFY_FAILED" in str(untrusted.value)
        plain = CustodyClient(service.url.replace("https", "http"), service.tokens["auditor"], timeout=10)
        with pytest.raises(Exception):
            plain.latest(ID)
        assert service.client("auditor", cafile=str(cert)).latest(ID)["entries"] == 4
    finally:
        service.stop()


def test_plain_http_on_a_non_loopback_address_is_refused(tmp_path):
    service = Service(tmp_path)
    done = adl("custody", "serve", service.state, "--host", "0.0.0.0", "--port", "0", timeout=30)
    assert done.returncode == 2 and "refusing plain HTTP" in done.stderr, done.stderr
    assert "LISTENING" not in done.stdout


# ------------------------------------------------------------------ CLI
def test_cli_round_trip_and_exit_codes(service, tmp_path):
    lines = chain(20)
    path = write(tmp_path / "c.jsonl", lines)
    producer, auditor = tmp_path / "producer.token", tmp_path / "auditor.token"
    for file, role in ((producer, "producer"), (auditor, "auditor")):
        file.write_text(service.tokens[role] + "\n")
        file.chmod(0o600)
    env = {k: v for k, v in ENV.items() if k != "ADL_CUSTODY_TOKEN"}
    common = ["--ledger-id", ID, "--url", service.url]

    def custody(command, *extra, token_file=auditor, environment=env):
        token = ["--token-file", token_file] if token_file else []
        return adl("custody", command, *extra, *common, *token, env=environment)

    done = custody("status")
    assert done.returncode == 1 and done.stderr.startswith("FAIL"), done.stderr
    done = custody("verify", path)
    assert done.returncode == 1 and "FAIL unknown_ledger" in done.stdout
    done = custody("commit", path, token_file=producer)
    assert done.returncode == 0 and "committed 20 new entries" in done.stdout, done.stderr
    done = custody("verify", path)
    assert done.returncode == 0 and done.stdout.startswith("PASS"), done.stdout
    done = custody("status")
    assert done.returncode == 0 and "entries=20" in done.stdout

    write(path, lines[:12])
    done = custody("verify", path, "--format", "json")
    assert done.returncode == 1 and json.loads(done.stdout)["reason"] == "behind_commitment"
    done = custody("commit", path, token_file=producer)
    assert done.returncode == 1 and done.stderr.startswith("FAIL"), done.stderr
    assert "nothing was sent" in done.stderr

    write(path, lines)
    done = custody("verify", path, token_file=None, environment={**env, "ADL_CUSTODY_TOKEN": service.tokens["auditor"]})
    assert done.returncode == 0, done.stderr
    assert custody("verify", path, token_file=None).returncode == 2
    assert custody("commit", path, token_file=auditor).returncode == 2
    assert custody("commit", path, "--batch", "0", token_file=producer).returncode == 2
    assert custody("verify", tmp_path / "absent.jsonl").returncode == 2
    auditor.chmod(0o644)
    assert custody("verify", path).returncode == 2
    auditor.chmod(0o600)
    done = adl("custody", "verify", path, "--ledger-id", ID, "--url", service.url, "--token",
               service.tokens["auditor"], env=env)
    assert done.returncode == 2, "a token must not be accepted as a command-line argument"

    assert service.stop(signal.SIGINT) == 0
    done = custody("verify", path)
    assert done.returncode == 2 and "cannot reach" in done.stderr, done.stderr
    assert adl("custody", "init", service.state).returncode == 2, "init overwrote existing state"


# ------------------------------------------------------------------ evidence scripts
def _run_script(name, *args, timeout=600):
    done = subprocess.run([sys.executable, str(BENCH / name), *map(str, args)], capture_output=True,
                          text=True, env=ENV, timeout=timeout)
    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-3000:]
    return json.loads(done.stdout)


def test_five_modes_replay_of_older_checkpoint_is_rejected_only_by_the_custodian():
    report = _run_script("five_modes.py")
    assert report["scenarios"] == 13
    assert report["reference_four_modes_differences"] == []
    assert report["rows_not_matching_expectation"] == []
    rows = {row["scenario"]: row for row in report["results"]}
    replay = rows["truncate_150_replay_old_checkpoint"]
    assert replay["observed"]["hmac_prefix"] is True
    assert replay["observed"]["custodian_enforced"] is False
    assert replay["custodian_enforced"]["authentic"] is True
    assert replay["custodian_enforced"]["fresh"] is False
    assert [r for r, row in rows.items() if row["observed"]["custodian_enforced"]] == [
        "original_200", "valid_extension_264", "truncate_250", "rewrite_from_220"]


def test_refusals_script_reports_every_attempt_refused():
    report = _run_script("refusals.py")
    assert report["attempts"] == report["refused_with_state_unchanged"] == 15
    assert all(r["journal_unchanged"] and r["latest_unchanged"] for r in report["results"])


def test_container_check_script_against_a_local_custodian(service, tmp_path):
    files = []
    for role in ("producer", "auditor"):
        file = tmp_path / f"{role}.token"
        file.write_text(service.tokens[role] + "\n")
        file.chmod(0o600)
        files.append(file)
    report = _run_script("container_check.py", "--url", service.url, "--producer-token-file", files[0],
                         "--auditor-token-file", files[1])
    assert report["passed"] and all(report["checks"].values())


def test_latency_script_runs_and_reports_every_measurement():
    """Structure only. No timing threshold is asserted."""
    report = _run_script("latency.py", "--sizes", "200", "--repetitions", "2")
    (row,) = report["results"]
    assert report["fsync"] is True and row["initial_records"] == 200
    assert [d["delta_records"] for d in row["deltas"]] == [1, 10, 100]
    measures = [row["full_verify_local"], row["client_verify_file"]]
    measures += [d[k] for d in row["deltas"] for k in ("client_commit_file", "direct_post")]
    assert all(len(m["samples_ms"]) == 2 and m["min_ms"] <= m["median_ms"] <= m["max_ms"] for m in measures)
