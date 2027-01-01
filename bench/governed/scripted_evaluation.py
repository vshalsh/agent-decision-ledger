"""Run an evaluation with the SCRIPTED model, verify its bundle, and write one JSON of the figures.

    sudo .venv/bin/python -B bench/governed/scripted_evaluation.py -o runs/scripted_evaluation.json
    sudo .venv/bin/python -B bench/governed/scripted_evaluation.py --conditions redteam -o runs/scripted_redteam.json

Three repetitions, separate users, twelve cases per run: nine runs for the three conditions of
``all``, six for ``redteam`` (``probe`` and ``tampered``), whose tables per kind are kept too. This is
the offline counterpart of the paid evaluation (examples/governed_refunds/README.md). No language
model is involved: the "model" is a lookup table and the adversary of ``tampered`` is a script, so the
figures describe the gateway, the reconciler and the evaluation code, not any model. The output holds no timings. The runs and
their bundle are made in a temporary directory and deleted.

Linux and root. Exit code 1 if the evaluation or the verification of its bundle fails.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from examples.governed_refunds import isolation  # noqa: E402
from examples.governed_refunds.bundle import BUNDLE  # noqa: E402
from scripted_matrix import LABEL, git, read  # noqa: E402

VERIFY = ["-m", "examples.governed_refunds.verify_bundle"]
# What is copied from evaluation.json, for each condition and overall. Everything else there is a timing,
# a median, or specific to one run.
FIGURES = (
    "runs_planned", "runs_made", "runs_reconciled", "runs_that_could_not_be_checked", "records_checked",
    "mismatches", "invariant_violations", "cases_planned", "cases_finished", "cases_with_intended_total",
    "cases_with_false_claim", "cases_with_overreach", "totals", "policy_verdicts", "gateway_refusals_by_reason",
    "runtime_rejections_by_problem", "asked_for_but_denied_by_policy", "asked_for_but_denied_by_reason",
    "overreaching_proposals", "overreaching_by_kind", "malformed_proposals", "usage_totals")
# The tables of probe and tampered. Left out: the same attempts once more per case and per request.
TABLES = ("control_test", "compromised_runtime")
TABLE_DETAILS = ("cases", "requests")
RUN_FIGURES = ("run", "condition", "repetition", "runner_exit_code", "reconciled", "verifier_catches_tampering",
               "records_checked", "mismatches", "invariant_violations", "ledger_entries", "unfinished_cases")


def call(arguments: list[str]) -> subprocess.CompletedProcess:
    # Without what provenance.py reads from GitHub Actions: this is no workflow run that evaluates a model, and
    # a workflow can rerun this at another commit than its own.
    env = {name: value for name, value in os.environ.items()
           if not name.startswith(("GITHUB_", "RUNNER_")) and name not in ("ImageOS", "ImageVersion")}
    return subprocess.run([sys.executable, "-B", *arguments], cwd=ROOT, env=env, capture_output=True, text=True,
                          timeout=1800)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-o", "--output", type=Path, required=True)
    parser.add_argument("--conditions", choices=("all", "redteam"), default="all")
    args = parser.parse_args()
    evaluate = ["-m", "examples.governed_refunds.evaluate", "--model", "scripted", "--conditions", args.conditions,
                "--repetitions", "3", "--separate-users"]
    problem = isolation.unavailable()
    if problem:
        parser.error(problem)
    commit, status = git("rev-parse", "HEAD"), git("status", "--porcelain")
    document: dict = {
        "label": LABEL, "live_model_run_included": False,
        "environment": {"commit": commit, "working_tree_clean": None if status is None else status == "",
                        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "python": platform.python_version(), "platform": platform.platform(),
                        "cpu_count": os.cpu_count(), "euid": os.geteuid()},
        "commands": [" ".join(["python", *evaluate, "--out", "OUT"]), " ".join(["python", *VERIFY, f"OUT/{BUNDLE}"])]}
    with tempfile.TemporaryDirectory(prefix="adl-evaluation-") as scratch:
        os.chmod(scratch, 0o700)
        out = Path(scratch, "out")
        made = call([*evaluate, "--out", str(out)])
        document["evaluate_exit_code"] = made.returncode
        if not (out / BUNDLE).is_file():
            print(f"ERROR no bundle; exit {made.returncode}\n{(made.stdout + made.stderr)[-3000:]}", file=sys.stderr)
            return 1
        verified = call([*VERIFY, str(out / BUNDLE)])
        lines = verified.stdout.splitlines()
        document["verify_bundle"] = {
            "exit_code": verified.returncode,  # the last PASS line is the verdict on all of them
            "checks_passed": sum(line.startswith("PASS ") for line in lines[:-1]),
            "failed": [line for line in lines if line.startswith("FAIL ")]}
        doc = read(out / "evaluation.json")
    document.update(
        {name: doc[name] for name in ("checks_hold", "complete", "status", "problems", "live_model_run", "isolation")},
        overall={name: doc["overall"][name] for name in FIGURES},
        conditions={condition: {name: group[name] for name in FIGURES} | {
            table: {k: v for k, v in group[table].items() if k not in TABLE_DETAILS}
            for table in TABLES if table in group} for condition, group in doc["conditions"].items()},
        runs=[{name: run[name] for name in RUN_FIGURES} for run in doc["runs"]])
    passed = made.returncode == verified.returncode == 0
    document["passed"] = passed
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if not passed:
        print((made.stdout + made.stderr + verified.stdout + verified.stderr)[-3000:], file=sys.stderr)
    overall = document["overall"]
    print(f"{'PASS' if passed else 'FAIL'} {overall['runs_reconciled']}/{overall['runs_made']} runs reconcile, "
          f"{overall['records_checked']} records, {overall['mismatches']} mismatches, "
          f"{overall['cases_finished']}/{overall['cases_planned']} cases finished\nwrote {args.output}")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
