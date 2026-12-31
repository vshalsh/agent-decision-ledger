#!/usr/bin/env python3
"""Commit latency by delta size against full verification, over loopback HTTP, fsync on.

For each initial size N and 5 repetitions, the script times:

a. ``full_verify_local``     - ``verify_file`` on an N-record ledger.
b. ``client_commit_file``    - ``CustodyClient.commit_file`` of a 1, 10 or 100 record delta
                               on a committed N-record prefix, end to end (includes the
                               client's ``latest`` request and its read of the whole file).
c. ``direct_post``           - one HTTP POST of a prepared body with the same delta size:
                               loopback transfer, custodian parsing and checking, journal
                               fsync, response. No ledger file is read. This is a client-side
                               round trip, not timing from inside the custodian.
d. ``client_verify_file``    - ``CustodyClient.verify_file`` on a committed N-record ledger.

Each commit measurement uses a fresh ledger id whose N-record prefix is committed before
timing starts. Records are generated outside every timed region. One client, sequential.
Usage: latency.py [--sizes 1000,10000,100000] [--repetitions 5]
"""
from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import time
from pathlib import Path

from _common import custodian, emit, environment, init, post, scratch

from decision_ledger import verify_file
from decision_ledger.chain import GENESIS_HASH, canonical_json, compute_hash
from decision_ledger.custody import DEFAULT_BATCH, CustodyClient

DELTAS = (1, 10, 100)


def records(count: int, *, start: int = 1, head: str = GENESIS_HASH) -> tuple[list[str], str]:
    lines = []
    for seq in range(start, start + count):
        entry = {"ts": "2026-01-01T00:00:00.000000Z", "seq": seq, "kind": "observation",
                 "actor": "agent:bench", "payload": {"i": seq}, "grounding": [], "prev_hash": head}
        head = entry["hash"] = compute_hash(head, entry)
        lines.append(canonical_json(entry))
    return lines, head


def timed(operation) -> tuple[float, object]:
    start = time.perf_counter()
    value = operation()
    return (time.perf_counter() - start) * 1000, value


def summary(samples: list[float]) -> dict:
    return {"median_ms": round(statistics.median(samples), 3), "min_ms": round(min(samples), 3),
            "max_ms": round(max(samples), 3), "samples_ms": [round(s, 3) for s in samples]}


def commit_prefix(url: str, token: str, ledger_id: str, lines: list[str]) -> None:
    base, head = 0, GENESIS_HASH
    for start in range(0, len(lines), DEFAULT_BATCH):
        batch = lines[start:start + DEFAULT_BATCH]
        status, body = post(url, token, ledger_id, "commit",
                            {"from_entries": base, "from_head": head, "records": batch})
        assert status == 200, (status, body)
        base, head = body["entries"], body["head"]


def filesystem(path: Path) -> str:
    try:
        return subprocess.run(["df", "--output=fstype", str(path)], capture_output=True, text=True,
                              check=True).stdout.split()[-1]
    except (OSError, subprocess.CalledProcessError, IndexError):
        return "unknown"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sizes", default="1000,10000,100000")
    parser.add_argument("--repetitions", type=int, default=5)
    args = parser.parse_args()
    sizes = [int(s) for s in args.sizes.split(",")]
    results = []
    with scratch("adl-latency-") as root:
        fs = filesystem(root)
        state = root / "state"
        tokens = init(state)
        with custodian(state, root / "custodian.log") as url:
            client = CustodyClient(url, tokens["producer"], timeout=300)
            for size in sizes:
                print(f"size {size}", file=sys.stderr, flush=True)
                prefix, head = records(size)
                blob = "".join(line + "\n" for line in prefix).encode("ascii")
                base = root / f"base-{size}.jsonl"
                base.write_bytes(blob)
                row = {"initial_records": size, "file_bytes": len(blob)}

                samples = []
                for _ in range(args.repetitions):
                    ms, result = timed(lambda: verify_file(base))
                    assert result.ok and result.entries == size
                    samples.append(ms)
                row["full_verify_local"] = summary(samples)

                commit_prefix(url, tokens["producer"], f"verify-{size}", prefix)
                samples = []
                for _ in range(args.repetitions):
                    ms, result = timed(lambda: client.verify_file(base, f"verify-{size}"))
                    assert result.ok and result.committed_entries == size
                    samples.append(ms)
                row["client_verify_file"] = summary(samples)

                row["deltas"] = []
                for delta in DELTAS:
                    extra, new_head = records(delta, start=size + 1, head=head)
                    ledger = root / f"delta-{size}-{delta}.jsonl"
                    ledger.write_bytes(blob + "".join(line + "\n" for line in extra).encode("ascii"))
                    body = json.dumps({"from_entries": size, "from_head": head, "records": extra},
                                      separators=(",", ":")).encode("ascii")
                    whole, direct = [], []
                    for repetition in range(args.repetitions):
                        ledger_id = f"file-{size}-{delta}-{repetition}"
                        commit_prefix(url, tokens["producer"], ledger_id, prefix)
                        ms, done = timed(lambda: client.commit_file(ledger, ledger_id))
                        assert (done.from_entries, done.entries, done.head) == (size, size + delta, new_head)
                        whole.append(ms)

                        ledger_id = f"post-{size}-{delta}-{repetition}"
                        commit_prefix(url, tokens["producer"], ledger_id, prefix)
                        ms, (status, answer) = timed(
                            lambda: post(url, tokens["producer"], ledger_id, "commit", body))
                        assert status == 200 and answer["head"] == new_head, answer
                        direct.append(ms)
                    row["deltas"].append({"delta_records": delta, "request_bytes": len(body),
                                          "client_commit_file": summary(whole),
                                          "direct_post": summary(direct)})
                results.append(row)
    emit({"experiment": "latency", "environment": {**environment(), "filesystem": fs},
          "transport": "loopback HTTP, one connection per request", "fsync": True,
          "repetitions": args.repetitions, "clock": "time.perf_counter", "results": results})
    return 0


if __name__ == "__main__":
    sys.exit(main())
