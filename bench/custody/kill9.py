#!/usr/bin/env python3
"""SIGKILL the custodian during a burst of commits, restart, and compare.

A producer sends one-record commits back to back. After a seeded number of
acknowledgements the custodian process is killed with SIGKILL while the producer is still
sending, then restarted on the same state. Recorded per trial: whether it started or
refused the journal, and whether every acknowledged commit is still in the history.

This covers process death only. It says nothing about power loss or a kernel crash.
Usage: kill9.py [--trials 50] [--seed 1]
"""
from __future__ import annotations

import argparse
import json
import random
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from _common import ENV, emit, environment, init, scratch

from decision_ledger.chain import GENESIS_HASH, canonical_json, compute_hash
from decision_ledger.custody import CustodyClient, CustodyError

ID = "kill9-run"


def serve(state: Path, log: Path):
    with open(log, "wb") as err:
        process = subprocess.Popen(
            [sys.executable, "-m", "decision_ledger", "custody", "serve", str(state), "--port", "0"],
            stdout=subprocess.PIPE, stderr=err, env=ENV, cwd=str(state.parent), text=True)
    return process, process.stdout.readline()


def trial(root: Path, kill_after: int, delay: float) -> dict:
    state = root / "state"
    tokens = init(state)
    lines, heads = [], [GENESIS_HASH]
    for seq in range(1, 2001):
        entry = {"ts": "2026-01-01T00:00:00.000000Z", "seq": seq, "kind": "observation",
                 "actor": "agent:test", "payload": {"i": seq}, "grounding": [], "prev_hash": heads[-1]}
        entry["hash"] = compute_hash(heads[-1], entry)
        heads.append(entry["hash"])
        lines.append(canonical_json(entry))
    process, line = serve(state, root / "first.log")
    assert line.startswith("LISTENING "), line
    client = CustodyClient(line.split()[1], tokens["producer"], timeout=10)
    acknowledged = []
    enough = threading.Event()

    def produce():
        try:
            for index, record in enumerate(lines):
                body = {"from_entries": index, "from_head": heads[index], "records": [record]}
                answer = client._commitment(ID, "commit", body)
                acknowledged.append((answer["entries"], answer["head"]))
                if len(acknowledged) >= kill_after:
                    enough.set()
        except CustodyError:
            pass
        finally:
            enough.set()

    producer = threading.Thread(target=produce)
    producer.start()
    assert enough.wait(60)
    time.sleep(delay)
    still_sending = producer.is_alive()
    process.send_signal(signal.SIGKILL)
    process.wait()
    process.stdout.close()
    producer.join(60)

    journal = (state / "journal.jsonl").read_bytes()
    process, line = serve(state, root / "second.log")
    outcome = {"killed_after_ack": kill_after, "producer_still_sending_at_kill": still_sending,
               "acknowledged": len(acknowledged), "final_journal_line_complete": journal.endswith(b"\n")}
    try:
        if line.startswith("LISTENING "):
            auditor = CustodyClient(line.split()[1], tokens["auditor"], timeout=30)
            history = {(c["entries"], c["head"]) for c in auditor.history(ID)}
            outcome.update(restart="started", recovered_commits=len(history),
                           lost_acknowledged=len(set(acknowledged) - history),
                           recovered_heads_match_ledger=all(heads[n] == h for n, h in history))
        else:
            process.wait(timeout=20)
            log = (root / "second.log").read_text()
            complete = [json.loads(x) for x in journal.split(b"\n")[:-1]]
            durable = {(c["entries"], c["head"]) for c in complete}
            outcome.update(restart="refused_incomplete_final_line" if "incomplete final line" in log
                           else "refused_other", exit_code=process.returncode,
                           recovered_commits=len(durable), lost_acknowledged=len(set(acknowledged) - durable))
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=20)
        process.stdout.close()
    return outcome


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--trials", type=int, default=50)
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args()
    rng = random.Random(args.seed)
    results = []
    for _ in range(args.trials):
        with scratch("adl-kill9-") as root:
            results.append(trial(root, rng.randint(1, 200), rng.random() * 0.01))
    outcomes = {name: sum(r["restart"] == name for r in results)
                for name in ("started", "refused_incomplete_final_line", "refused_other")}
    lost = sum(r["lost_acknowledged"] for r in results)
    emit({"experiment": "kill9", "environment": environment(), "trials": len(results), "seed": args.seed,
          "trials_killed_while_producer_sending": sum(r["producer_still_sending_at_kill"] for r in results),
          "restart_outcomes": outcomes, "acknowledged_commits_total": sum(r["acknowledged"] for r in results),
          "lost_acknowledged_commits_total": lost, "results": results})
    return 1 if lost or outcomes["refused_other"] else 0


if __name__ == "__main__":
    sys.exit(main())
