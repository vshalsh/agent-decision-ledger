#!/usr/bin/env python3
"""The 13 checkpoint scenarios in five verification modes, on the 264-record demo ledger.

Modes 1-4 copy the logic of the four-mode experiment run on revision 35a8262 and must
reproduce its results (bench/custody/reference/) exactly; the script exits 1 otherwise.
Mode 5, custodian-enforced, uses a real custodian subprocess holding commitments at 150
and then 200:

* ledger-alteration rows: ``CustodyClient.verify_file`` on the altered ledger;
* checkpoint rows: the supplied checkpoint must be authentic AND fresh according to
  ``check-checkpoint``, AND the ledger must hold the checkpoint's head at its count.

So that the custodian can judge the reference checkpoints, its state directory is given
the experiment's fixed, public fixture key after ``init``. Never do that outside a test.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from _common import ENV, REPO, custodian, emit, environment, init, scratch

from decision_ledger import verify_file
from decision_ledger.chain import canonical_json, compute_hash
from decision_ledger.checkpoint import create_checkpoint, write_checkpoint
from decision_ledger.custody import CustodyClient, CustodyRequestError

KEY = bytes(range(32))  # deterministic fixture only; NOT a production key
WRONG_KEY = bytes(reversed(KEY))
ID = "synthetic-refund-001"
MODES = ("chain_only", "fixed_head", "protected_unsigned_prefix", "hmac_prefix", "custodian_enforced")
REFERENCE = Path(__file__).with_name("reference") / "four_modes_35a8262.json"
# Rows whose subject is the checkpoint offered to the verifier, not only the ledger bytes.
CHECKPOINT_ROWS = {"alter_checkpoint_count", "wrong_key", "wrong_expected_id",
                   "rewritten_history_forged_head", "truncate_150_replay_old_checkpoint",
                   "truncate_150_latest_checkpoint"}
# Expected accept (1) / reject (0) for mode 5, written down before the observation.
EXPECTED_CUSTODIAN = {
    "original_200": 1, "valid_extension_264": 1, "truncate_199": 0, "truncate_250": 1,
    "corrupt_entry_100": 0, "rewrite_from_100": 0, "rewrite_from_220": 1,
    "alter_checkpoint_count": 0, "wrong_key": 0, "wrong_expected_id": 0,
    "rewritten_history_forged_head": 0, "truncate_150_replay_old_checkpoint": 0,
    "truncate_150_latest_checkpoint": 0,
}


def cli(path: Path, *options) -> dict:
    done = subprocess.run(
        [sys.executable, "-m", "decision_ledger", "verify", str(path), "--format", "json",
         *map(str, options)], cwd=str(path.parent), env=ENV, capture_output=True, text=True)
    if done.returncode not in (0, 1):
        raise RuntimeError(f"adl verify failed: {done.returncode} {done.stderr}")
    return {"accept": done.returncode == 0, "status": json.loads(done.stdout)["status"]}


def rewrite(lines: list[bytes], seq: int) -> bytes:
    entries = [json.loads(line) for line in lines]
    previous = entries[seq - 2]["hash"]
    for entry in entries[seq - 1:]:
        if entry["seq"] == seq:
            entry["payload"]["experiment_change"] = True
        entry["prev_hash"] = previous
        entry["hash"] = compute_hash(previous, entry)
        previous = entry["hash"]
    return b"".join((canonical_json(entry) + "\n").encode("ascii") for entry in entries)


def custodian_decision(client: CustodyClient, path: Path, ledger_id: str, checkpoint: dict | None) -> dict:
    """Mode 5. With ``checkpoint`` None this is a ledger-alteration row."""
    ledger = client.verify_file(path, ledger_id)
    detail = {"verify_file_ok": ledger.ok, "verify_file_reason": ledger.reason,
              "uncommitted_entries": ledger.uncommitted_entries}
    if checkpoint is None:
        return {"accept": ledger.ok, "rule": "verify_file", **detail}
    try:
        answer = client.check_checkpoint(ledger_id, checkpoint)
    except CustodyRequestError as exc:
        return {"accept": False, "rule": "check_checkpoint+prefix", "refused": exc.code, **detail}
    count = checkpoint.get("entries")
    prefix = False
    if answer["authentic"]:
        chain = verify_file(path, at_sequence=count)
        prefix = chain.ok and chain.entries >= count and chain.prefix_head == checkpoint["head"]
    return {"accept": answer["authentic"] and answer["fresh"] and prefix,
            "rule": "check_checkpoint+prefix", "authentic": answer["authentic"],
            "fresh": answer["fresh"], "prefix_ok": prefix, **detail}


def main() -> int:
    with scratch("adl-five-modes-") as root:
        demo = root / "demo.jsonl"
        subprocess.run([sys.executable, str(REPO / "examples" / "demo_agent.py"), str(demo)],
                       env=ENV, stdout=sys.stderr, check=True)
        lines = demo.read_bytes().splitlines(keepends=True)
        assert len(lines) == 264, len(lines)

        def put(name: str, data: bytes) -> Path:
            (root / name).write_bytes(data)
            return root / name

        def checkpoint_file(name: str, document: dict) -> Path:
            return put(name, (canonical_json(document) + "\n").encode("ascii"))

        cp = create_checkpoint(put("prefix.jsonl", b"".join(lines[:200])), ledger_id=ID, key=KEY)
        cp_path = root / "checkpoint.json"
        write_checkpoint(cp_path, cp)
        old_cp = create_checkpoint(put("earlier.jsonl", b"".join(lines[:150])), ledger_id=ID, key=KEY)
        old_path = root / "old_checkpoint.json"
        write_checkpoint(old_path, old_cp)
        wrong_key_cp = create_checkpoint(root / "prefix.jsonl", ledger_id=ID, key=WRONG_KEY)
        key = put("test.key", KEY)
        key.chmod(0o600)
        wrong = put("wrong.key", WRONG_KEY)
        wrong.chmod(0o600)
        altered = checkpoint_file("altered.json", {**cp.to_dict(), "entries": 199})
        rewritten = rewrite(lines, 100)
        new_head = verify_file(put("rewritten.jsonl", rewritten), at_sequence=200).prefix_head
        assert new_head != cp.head
        forged = checkpoint_file("forged.json", {**cp.to_dict(), "head": new_head})

        # name, ledger bytes, checkpoint file, key file, ledger id, reference expectation (modes 1-4)
        cases = [
            ("original_200", b"".join(lines[:200]), cp_path, key, ID, (1, 1, 1, 1)),
            ("valid_extension_264", b"".join(lines), cp_path, key, ID, (1, 0, 1, 1)),
            ("truncate_199", b"".join(lines[:199]), cp_path, key, ID, (1, 0, 0, 0)),
            ("truncate_250", b"".join(lines[:250]), cp_path, key, ID, (1, 0, 1, 1)),
            ("corrupt_entry_100", b"".join(lines[:99] + [lines[99].replace(b'"seq":100', b'"seq":101')]
                                           + lines[100:]), cp_path, key, ID, (0, 0, 0, 0)),
            ("rewrite_from_100", rewritten, cp_path, key, ID, (1, 0, 0, 0)),
            ("rewrite_from_220", rewrite(lines, 220), cp_path, key, ID, (1, 0, 1, 1)),
            ("alter_checkpoint_count", b"".join(lines), altered, key, ID, (1, 0, 1, 0)),
            ("wrong_key", b"".join(lines), cp_path, wrong, ID, (1, 0, 1, 0)),
            ("wrong_expected_id", b"".join(lines), cp_path, key, "other-run", (1, 0, 0, 0)),
            ("rewritten_history_forged_head", rewritten, forged, key, ID, (1, 0, 0, 0)),
            ("truncate_150_replay_old_checkpoint", b"".join(lines[:150]), old_path, key, ID, (1, 0, 0, 1)),
            ("truncate_150_latest_checkpoint", b"".join(lines[:150]), cp_path, key, ID, (1, 0, 0, 0)),
        ]

        state = root / "state"
        tokens = init(state)
        (state / "key").write_bytes(KEY)  # fixture key, see module docstring; mode stays 0600
        results = []
        with custodian(state, root / "custodian.log") as url:
            producer = CustodyClient(url, tokens["producer"])
            auditor = CustodyClient(url, tokens["auditor"])
            first = producer.commit_file(root / "earlier.jsonl", ID)
            second = producer.commit_file(root / "prefix.jsonl", ID)
            assert first.checkpoint == old_cp.to_dict(), "custodian checkpoint at 150 differs"
            assert second.checkpoint == cp.to_dict(), "custodian checkpoint at 200 differs"
            latest = auditor.latest(ID)

            for number, (name, data, checkpoint, key_path, identity, reference) in enumerate(cases):
                path = put(f"case-{number}.jsonl", data)
                chain = cli(path)
                fixed = cli(path, "--expect-head", cp.head, "--min-entries", 200)
                check = verify_file(path, at_sequence=200)
                unsigned = bool(identity == ID and check.ok and check.entries >= 200
                                and check.prefix_head == cp.head)
                mac = cli(path, "--checkpoint", checkpoint, "--ledger-id", identity, "--key-file", key_path)

                offered = None
                if name in CHECKPOINT_ROWS:
                    offered = json.loads(checkpoint.read_bytes())
                    if name == "wrong_key":
                        # The custodian-mode verifier holds no key, so the key mismatch is
                        # expressed from the other side: a checkpoint MACed under the wrong key.
                        offered = wrong_key_cp.to_dict()
                fifth = custodian_decision(auditor, path, identity, offered)
                if name == "wrong_key":
                    literal = custodian_decision(auditor, path, identity, json.loads(checkpoint.read_bytes()))
                    fifth["note"] = ("verifier has no key; row evaluated with a checkpoint MACed under the "
                                     "wrong key. With the genuine checkpoint instead, accept="
                                     f"{literal['accept']}")
                    fifth["accept_with_genuine_checkpoint"] = literal["accept"]

                outcomes = {"chain_only": chain, "fixed_head": fixed,
                            "protected_unsigned_prefix": {"accept": unsigned}, "hmac_prefix": mac,
                            "custodian_enforced": fifth}
                expected = dict(zip(MODES, map(bool, reference + (EXPECTED_CUSTODIAN[name],))))
                results.append({
                    "scenario": name, "records": len(data.splitlines()),
                    "expected": expected,
                    "observed": {mode: outcomes[mode]["accept"] for mode in MODES},
                    "match": all(outcomes[mode]["accept"] == expected[mode] for mode in MODES),
                    **outcomes,
                })
            unchanged = auditor.latest(ID) == latest

        original_head = verify_file(demo).head

    reference = json.loads(REFERENCE.read_text(encoding="utf-8"))
    differences = []
    for field, value in (("checkpoint_head", cp.head), ("original_head", original_head)):
        if reference[field] != value:
            differences.append(field)
    for mine, theirs in zip(results, reference["results"], strict=True):
        for field in ("scenario", "records", *MODES[:4]):
            if mine[field] != theirs[field]:
                differences.append(f"{theirs['scenario']}.{field}")
    mismatches = [row["scenario"] for row in results if not row["match"]]
    emit({
        "experiment": "five_modes", "environment": environment(),
        "checkpoint_entries": 200, "older_checkpoint_entries": 150, "original_entries": 264,
        "checkpoint_head": cp.head, "original_head": original_head,
        "custodian_committed_entries": [150, 200], "latest_unchanged_by_verification": unchanged,
        "modes": list(MODES), "scenarios": len(results),
        "reference_four_modes_differences": differences,
        "rows_not_matching_expectation": mismatches,
        "results": results,
    })
    return 1 if differences or mismatches or not unchanged else 0


if __name__ == "__main__":
    sys.exit(main())
