"""Write PROVENANCE.json next to an evaluation: where it was made, and the digests of its bundle.

    python -m examples.governed_refunds.provenance EVALUATION_DIR

It lies outside the bundle because it holds the bundle's SHA-256. In GitHub Actions it names the
workflow run. Nothing authenticates the file; the same digests in the job's log are the anchor.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Optional

from . import aggregate, evidence
from .bundle import BUNDLE, MANIFEST
from .verify_bundle import BadBundle, unpack

PROVENANCE = "PROVENANCE.json"


def write(root: Path) -> dict:
    data = (root / BUNDLE).read_bytes()
    files = unpack(data)  # what is described is the bundle, not the directory beside it
    plan, execution, result = (json.loads(files[n]) for n in (
        aggregate.PLAN, aggregate.EXECUTION_LOG, aggregate.RESULT_JSON))
    run_id, repository = os.environ.get("GITHUB_RUN_ID"), os.environ.get("GITHUB_REPOSITORY")
    ends = [r["finished_at"] for r in execution["runs"] if r.get("finished_at")]
    doc = {
        "kind": result["kind"], "notice": result["notice"], "status": result["status"],
        "workflow": {"run_id": run_id, "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
                     "commit": os.environ.get("GITHUB_SHA"),
                     "url": f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{repository}/actions/runs/{run_id}"
                     } if run_id and repository else None,
        "commit": plan["git"]["commit"], "model": result["model"],
        "budget_tier": plan["budget_tier"],
        "inputs": {"conditions": plan["conditions"], "repetitions": plan["repetitions"], "limits": plan["limits"]},
        "started_at": plan["created_at"], "finished_at": max(ends, default=None),
        "sha256": {BUNDLE: hashlib.sha256(data).hexdigest(),
                   MANIFEST: hashlib.sha256(files[MANIFEST]).hexdigest(),
                   **{n: hashlib.sha256(files[n]).hexdigest() for n in (aggregate.RESULT_JSON, aggregate.RESULT_MD)}},
    }
    evidence.write_json(root / PROVENANCE, doc)
    return doc


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("evaluation", type=Path, help="output directory of evaluate.py")
    args = parser.parse_args(argv)
    try:
        doc = write(args.evaluation)
    except (*aggregate.UNREADABLE, BadBundle) as exc:
        print(f"ERROR {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    for name in (BUNDLE, MANIFEST):
        print(f"SHA-256 of {name}: {doc['sha256'][name]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
