#!/usr/bin/env python3
"""Commit and verify the demo ledger against a custodian that runs elsewhere (a container).

Run from outside the custodian's container with the two tokens in owner-only files. It
commits the first 150 records, keeps that checkpoint, commits the rest, then truncates a
copy to 150 and replays the older checkpoint. Exits 1 if the replay is not rejected.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from _common import ENV, REPO, emit, environment, scratch

from decision_ledger.custody import CustodyClient, CustodyDivergedError

ID = "container-demo"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", required=True)
    parser.add_argument("--producer-token-file", required=True)
    parser.add_argument("--auditor-token-file", required=True)
    parser.add_argument("--ledger-id", default=ID)
    args = parser.parse_args()
    producer = CustodyClient(args.url, Path(args.producer_token_file).read_text().strip())
    auditor = CustodyClient(args.url, Path(args.auditor_token_file).read_text().strip())
    with scratch("adl-container-check-") as root:
        demo, prefix = root / "demo.jsonl", root / "prefix.jsonl"
        subprocess.run([sys.executable, str(REPO / "examples" / "demo_agent.py"), str(demo)],
                       env=ENV, stdout=sys.stderr, check=True)
        lines = demo.read_bytes().splitlines(keepends=True)
        prefix.write_bytes(b"".join(lines[:150]))
        old = producer.commit_file(prefix, args.ledger_id)
        new = producer.commit_file(demo, args.ledger_id)
        intact = auditor.verify_file(demo, args.ledger_id)
        rolled_back = auditor.verify_file(prefix, args.ledger_id)
        replay = auditor.check_checkpoint(args.ledger_id, old.checkpoint)
        try:
            producer.commit_file(prefix, args.ledger_id)
            recommit = None
        except CustodyDivergedError as exc:
            recommit = exc.reason
    checks = {
        "committed_264": (old.entries, new.entries) == (150, 264),
        "intact_ledger_verifies": intact.ok,
        "old_checkpoint_authentic_but_not_fresh": replay["authentic"] is True and replay["fresh"] is False,
        "truncated_ledger_rejected": rolled_back.reason == "behind_commitment",
        "truncated_ledger_commit_refused": recommit == "behind_commitment",
    }
    emit({"experiment": "container_check", "environment": environment(), "checks": checks,
          "passed": all(checks.values())})
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
