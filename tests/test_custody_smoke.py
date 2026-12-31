"""Developer smoke test for the checkpoint custodian; the full suite is separate."""
import os
import socket
import threading

import pytest

from decision_ledger import Ledger
from decision_ledger.checkpoint import _decode, read_key
from decision_ledger.custody import (Custodian, CustodyClient, CustodyDivergedError, CustodyRequestError,
                                     CustodyStateError,
                                     create_server, init_state)


def test_commit_extend_verify_and_refuse(tmp_path):
    state, path = tmp_path / "state", tmp_path / "ledger.jsonl"
    ledger_id = "team/run 1 \u00e9"
    tokens = init_state(state)

    def record(n):
        with Ledger.open(path, fsync=False) as ledger:
            for i in range(n):
                ledger.record("observation", "agent:test", {"i": i})

    with Custodian(state) as custodian:
        server = create_server(custodian, quiet=True)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            producer = CustodyClient(server.url, tokens["producer"])
            auditor = CustodyClient(server.url, tokens["auditor"])
            record(5)
            assert auditor.verify_file(path, ledger_id).reason == "unknown_ledger"
            old = producer.commit_file(path, ledger_id, batch=2)
            assert old.entries == 5
            five_lines = path.read_bytes()

            record(3)
            result = auditor.verify_file(path, ledger_id)
            assert result.ok and result.uncommitted_entries == 3
            new = producer.commit_file(path, ledger_id)
            assert (new.from_entries, new.entries) == (5, 8)
            assert _decode(new.checkpoint, ledger_id=ledger_id, key=read_key(state / "key")).entries == 8

            # Rolled back to an authentic but superseded checkpoint.
            check = auditor.check_checkpoint(ledger_id, old.checkpoint)
            assert check == {"authentic": True, "fresh": False, "latest_entries": 8}
            path.write_bytes(five_lines)
            assert auditor.verify_file(path, ledger_id).reason == "behind_commitment"
            with pytest.raises(CustodyDivergedError):
                producer.commit_file(path, ledger_id)

            before = (state / "journal.jsonl").read_bytes()
            with pytest.raises(CustodyRequestError) as refused:
                producer._request(ledger_id, "commit", {
                    "from_entries": 5, "from_head": old.head, "records": ["x"]})
            assert (refused.value.status, refused.value.code) == (409, "stale_base")
            assert refused.value.body["latest"] == {"entries": 8, "head": new.head}
            assert (state / "journal.jsonl").read_bytes() == before
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    with Custodian(state) as reopened:
        assert reopened.latest(ledger_id)["head"] == new.head
        assert reopened.latest(ledger_id)["checkpoint"] == new.checkpoint


def test_access_log_escapes_client_bytes(tmp_path, capfd):
    init_state(tmp_path / "state")
    with Custodian(tmp_path / "state") as custodian:
        server = create_server(custodian)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            for request in (b"\x1b[31mFORGED\x1b[0m / HTTP/1.1\r\n\r\n",
                            b"GET /\x1b[31m\x9b HTTP/1.1\r\n\r\n",
                            b"GET / \x1b[31mHTTP/9\r\n\r\n"):
                with socket.create_connection(server.server_address[:2], timeout=5) as conn:
                    conn.sendall(request)
                    answer = b"".join(iter(lambda: conn.recv(4096), b""))
                assert b"\x1b" not in answer and b"FORGED" not in answer
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
    log = capfd.readouterr().err
    assert "\\x1b[31mFORGED" in log
    assert all(" " <= c <= "~" or c == "\n" for c in log)


@pytest.mark.skipif(os.geteuid() != 0, reason="changing a file's owner needs root")
def test_key_owned_by_another_user_is_refused(tmp_path):
    init_state(tmp_path / "state")
    os.chown(tmp_path / "state" / "key", 61009, -1)
    with pytest.raises(CustodyStateError, match="not owned"):
        Custodian(tmp_path / "state")
