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
from typing import Any, Optional

from . import aggregate, evidence
from .bundle import BUNDLE, MANIFEST

PROVENANCE = "PROVENANCE.json"


def describe(data: bytes, files: dict[str, bytes]) -> dict:
    """What PROVENANCE.json must say about a bundle, except where it was made."""
    plan, execution, result = (json.loads(files[n]) for n in (
        aggregate.PLAN, aggregate.EXECUTION_LOG, aggregate.RESULT_JSON))
    ends = [r["finished_at"] for r in execution["runs"] if r.get("finished_at")]
    return {
        "kind": result["kind"], "notice": result["notice"], "status": result["status"],
        "live_model_run": result["live_model_run"], "evaluation_id": plan["evaluation_id"],
        "commit": plan["git"]["commit"], "model": result["model"], "budget_tier": plan["budget_tier"],
        "inputs": {"conditions": plan["conditions"], "repetitions": plan["repetitions"], "limits": plan["limits"]},
        "started_at": plan["created_at"], "finished_at": max(ends, default=None),
        "sha256": {BUNDLE: hashlib.sha256(data).hexdigest(),
                   MANIFEST: hashlib.sha256(files[MANIFEST]).hexdigest(),
                   **{n: hashlib.sha256(files[n]).hexdigest() for n in (aggregate.RESULT_JSON, aggregate.RESULT_MD)}},
    }


def problems(doc: Any, data: bytes, files: dict[str, bytes]) -> list[str]:
    """Where a PROVENANCE.json does not fit the bundle beside it."""
    if not isinstance(doc, dict):
        return ["it is not a JSON object"]
    expected, workflow = describe(data, files), doc.get("workflow")
    found = [f"{name} differs" for name in expected if doc.get(name) != expected[name]]
    found += [f"unknown field {name}" for name in sorted(set(doc) - set(expected) - {"workflow"})]
    if workflow is not None and (not isinstance(workflow, dict) or workflow.get("commit") != expected["commit"]):
        found.append("the workflow run was at another commit")
    return found


def write(root: Path) -> dict:
    from .verify_bundle import unpack  # it imports this module
    data = (root / BUNDLE).read_bytes()
    run_id, repository = os.environ.get("GITHUB_RUN_ID"), os.environ.get("GITHUB_REPOSITORY")
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    doc = {
        **describe(data, unpack(data)),  # the bundle is described, not the directory beside it
        "workflow": {"run_id": run_id, "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
                     "commit": os.environ.get("GITHUB_SHA"), "url": f"{server}/{repository}/actions/runs/{run_id}"}
        if run_id and repository else None,
    }
    evidence.write_json(root / PROVENANCE, doc)
    return doc


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("evaluation", type=Path, help="output directory of evaluate.py")
    args = parser.parse_args(argv)
    from .verify_bundle import BadBundle
    try:
        doc = write(args.evaluation)
    except (*aggregate.UNREADABLE, BadBundle) as exc:
        print(f"ERROR {aggregate.failure(exc)}", file=sys.stderr)
        return 2
    for name in (BUNDLE, MANIFEST):
        print(f"SHA-256 of {name}: {doc['sha256'][name]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
