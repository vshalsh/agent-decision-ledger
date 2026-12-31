#!/usr/bin/env python3
"""Commit attempts that must be refused, against a real custodian subprocess.

Each attempt records the HTTP status and error code (for raw requests) or the client
exception (when the client refuses before sending), and whether the journal bytes and the
latest commitment are unchanged. Exits 1 if any attempt is not refused as stated.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from _common import custodian, emit, environment, init, post, scratch

from decision_ledger.chain import GENESIS_HASH, canonical_json, compute_hash
from decision_ledger.custody import CustodyClient, CustodyDivergedError, CustodyRequestError

ID = "refusal-run"


def chain(count: int, *, head: str = GENESIS_HASH, start: int = 1, tag: str = "a") -> list[str]:
    lines = []
    for seq in range(start, start + count):
        entry = {"ts": "2026-01-01T00:00:00.000000Z", "seq": seq, "kind": "observation",
                 "actor": "agent:test", "payload": {"i": seq, "tag": tag}, "grounding": [],
                 "prev_hash": head}
        head = entry["hash"] = compute_hash(head, entry)
        lines.append(canonical_json(entry))
    return lines


def head_of(lines: list[str], entries: int) -> str:
    return json.loads(lines[entries - 1])["hash"] if entries else GENESIS_HASH


def write(path: Path, lines: list[str]) -> Path:
    path.write_bytes("".join(line + "\n" for line in lines).encode("ascii"))
    return path


def main() -> int:
    with scratch("adl-refusals-") as root:
        state = root / "state"
        tokens = init(state)
        journal = state / "journal.jsonl"
        good = chain(200)
        results = []
        with custodian(state, root / "custodian.log") as url:
            producer = CustodyClient(url, tokens["producer"])
            auditor = CustodyClient(url, tokens["auditor"])
            producer.commit_file(write(root / "good.jsonl", good[:150]), ID)
            producer.commit_file(write(root / "good.jsonl", good), ID)
            latest = auditor.latest(ID)

            def snapshot():
                return journal.read_bytes(), auditor.latest(ID)

            def record(attempt, via, expected, observed, before):
                after = snapshot()
                results.append({
                    "attempt": attempt, "via": via, "expected": expected, "observed": observed,
                    "journal_unchanged": after[0] == before[0], "latest_unchanged": after[1] == before[1],
                    "refused_as_expected": observed == expected and after == before,
                })

            def raw(attempt, from_entries, from_head, records, status, code, reason=None):
                before = snapshot()
                got, body = post(url, tokens["producer"], ID, "commit",
                                 {"from_entries": from_entries, "from_head": from_head, "records": records})
                expected = {"status": status, "code": code}
                observed = {"status": got, "code": body.get("code")}
                if reason:
                    expected["reason"], observed["reason"] = reason, body.get("reason")
                record(attempt, "raw POST", expected, observed, before)

            def client(attempt, lines, reason):
                before = snapshot()
                try:
                    producer.commit_file(write(root / "attack.jsonl", lines), ID)
                    observed = {"client_error": None}
                except CustodyDivergedError as exc:
                    observed = {"client_error": "CustodyDivergedError", "reason": exc.reason}
                except CustodyRequestError as exc:
                    observed = {"client_error": "CustodyRequestError", "reason": exc.code}
                record(attempt, "CustodyClient.commit_file",
                       {"client_error": "CustodyDivergedError", "reason": reason}, observed, before)

            regrown = good[:150] + chain(70, head=head_of(good, 150), start=151, tag="regrown")
            client("rollback_then_regrow", regrown, "prefix_mismatch")
            raw("rollback_then_regrow_from_old_base", 150, head_of(good, 150), regrown[150:],
                409, "stale_base")
            raw("rollback_then_regrow_claiming_latest_base", 200, head_of(good, 200), regrown[200:],
                422, "continuity", "hash_mismatch")

            fork = good[:199] + chain(5, head=head_of(good, 199), start=200, tag="fork")
            client("fork", fork, "prefix_mismatch")
            raw("fork_from_shared_ancestor", 199, head_of(good, 199), fork[199:], 409, "stale_base")
            raw("fork_claiming_latest_base", 200, head_of(good, 200), fork[200:],
                422, "continuity", "hash_mismatch")

            extension = chain(5, head=head_of(good, 200), start=201)
            raw("gap_first_record_missing", 200, head_of(good, 200), extension[1:],
                422, "continuity", "sequence_gap")
            raw("gap_middle_record_missing", 200, head_of(good, 200), extension[:2] + extension[3:],
                422, "continuity", "sequence_gap")

            raw("stale_base_earlier_commitment", 150, head_of(good, 150), good[150:], 409, "stale_base")
            raw("stale_base_genesis", 0, GENESIS_HASH, good, 409, "stale_base")
            raw("stale_base_right_count_wrong_head", 200, "0" * 64, extension, 409, "stale_base")
            raw("stale_base_ahead_of_commitment", 205, head_of(extension, 5), [], 409, "stale_base")

            changed = json.loads(good[99])
            changed["payload"]["tag"] = "rewritten"
            previous = changed["hash"] = compute_hash(changed["prev_hash"], changed)
            rewritten = good[:99] + [canonical_json(changed)] + chain(100, head=previous, start=101)
            client("rewrite_entry_100_and_rehash", rewritten, "prefix_mismatch")
            raw("rewrite_resubmitted_over_latest_base", 200, head_of(good, 200), rewritten[99:],
                422, "continuity", "sequence_gap")
            raw("rewrite_resubmitted_from_99", 99, head_of(good, 99), rewritten[99:], 409, "stale_base")

            final_unchanged = auditor.latest(ID) == latest
            history = [commit["entries"] for commit in auditor.history(ID)]

    failed = [row["attempt"] for row in results if not row["refused_as_expected"]]
    emit({"experiment": "refusals", "environment": environment(), "committed_entries": history,
          "attempts": len(results), "refused_with_state_unchanged": len(results) - len(failed),
          "not_refused_as_expected": failed, "latest_unchanged_at_end": final_unchanged,
          "results": results})
    return 1 if failed or not final_unchanged or history != [150, 200] else 0


if __name__ == "__main__":
    sys.exit(main())
