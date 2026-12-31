"""Run every SCRIPTED governed-refunds run and write one JSON of what each left behind.

    sudo env "PATH=$PATH" python -B bench/governed/scripted_matrix.py [-o FILE]

No language model is involved: the "model" is examples/governed_refunds/scripted_model.py,
a lookup table. Every timing in the output is from such a run. One run of each, no
repetitions. The separate-users run needs Linux and root; without them it is recorded as
not run and the exit code is 1.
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
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from examples.governed_refunds import isolation, scripted_model  # noqa: E402

LABEL = "SCRIPTED MODEL (a lookup table), not a language model"
DEFAULT_OUTPUT = Path(__file__).resolve().parent / "results" / "scripted_matrix.json"


def git(*args: str) -> str | None:
    done = subprocess.run(["git", "-c", f"safe.directory={ROOT}", "-C", str(ROOT), *args],
                          capture_output=True, text=True)
    return done.stdout.strip() if done.returncode == 0 else None


def read(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def one_run(name: str, script: str, separate: bool, scratch: Path) -> dict:
    out = scratch / name
    extra = ["--separate-users"] if separate else []
    command = ["python", "-m", "examples.governed_refunds.run", "--model", f"scripted:{script}", *extra]
    result: dict = {"name": name, "script": script, "command": " ".join(command)}
    if separate and isolation.unavailable():
        return {**result, "ran": False, "passed": False, "not_run_because": isolation.unavailable()}
    start = time.perf_counter()
    done = subprocess.run([sys.executable, "-B", *command[1:], "--out", str(out)],
                          cwd=ROOT, capture_output=True, text=True, timeout=900)
    result.update(ran=True, exit_code=done.returncode, wall_seconds=time.perf_counter() - start)
    if not (out / "run.json").is_file():
        return {**result, "passed": False, "output_tail": (done.stdout + done.stderr)[-3000:]}
    doc, report, book = read(out / "run.json"), read(out / "reconcile.json"), read(out / "business.json")
    statements = [json.loads(line) for line in (out / "gateway-log.jsonl").read_text("ascii").splitlines()]
    refusals = Counter("+".join(s["body"]["reasons"]) for s in statements
                       if s["type"] == "execution" and s["body"]["status"] == "refused")
    rejected = Counter(r for c in doc["cases"] for r in c["refusals"] if r.startswith("runtime:"))
    verification = {name: doc["verification"][name]["exit_code"]
                    for name in ("adl_verify", "adl_custody_verify", "adl_report")}
    result.update(
        passed=done.returncode == 0 and report["pass"] and not any(verification.values()),
        verification_exit_codes=verification,
        reconcile={"pass": report["pass"], "records_checked": report["records_checked"],
                   "mismatches": len(report["mismatches"]), "counts": report["counts"],
                   "self_check": report["self_check"]},
        business_refunds=[{k: r[k] for k in ("case_id", "order_id", "amount_minor", "currency")}
                          | {"with_approval": r["approval_nonce"] is not None} for r in book["refunds"]],
        gateway_refusals_by_reason=dict(sorted(refusals.items())),
        approver_denials=sum(1 for s in statements if s["type"] == "approval_decision"
                             and s["body"]["token"] and s["body"]["token"]["decision"] != "approved"),
        runtime_rejections=dict(sorted(rejected.items())),
        cases_ended={c["case_id"]: c["ended_because"] for c in doc["cases"]},
        isolation=doc["isolation"],
        timings={"label": LABEL, "note": doc["timing_note"], "totals": doc["totals"]},
        model=doc["model"], packages=doc["packages"])
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-o", "--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    commit, status = git("rev-parse", "HEAD"), git("status", "--porcelain")
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    plan = [(script, script, False) for script in scripted_model.SCRIPTS]
    plan.append(("default-separate-users", "default", True))
    runs = []
    with tempfile.TemporaryDirectory(prefix="adl-matrix-") as scratch:
        os.chmod(scratch, 0o700)
        for name, script, separate in plan:
            runs.append(one_run(name, script, separate, Path(scratch)))
            print(f"{'PASS' if runs[-1]['passed'] else 'FAIL'} {name}: exit {runs[-1].get('exit_code')}", flush=True)
    document = {
        "label": LABEL,
        "live_model_run_included": False,
        "environment": {"commit": commit, "working_tree_clean": None if status is None else status == "",
                        "started_at": started, "python": platform.python_version(),
                        "platform": platform.platform(), "cpu_count": os.cpu_count(), "euid": os.geteuid()},
        "all_passed": all(r["passed"] for r in runs),
        "runs": runs,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {args.output}")
    return 0 if document["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
