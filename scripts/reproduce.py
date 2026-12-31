#!/usr/bin/env python3
"""Rerun the evidence scripts and compare what they produce with the committed results.

    python scripts/reproduce.py --tier core         # no root, no optional extra; needs pytest
    python scripts/reproduce.py --tier governed     # core + scripted refunds (the `live` extra)
    sudo ... python scripts/reproduce.py --tier privileged   # core + two-user run (Linux, root)
    sudo ... python scripts/reproduce.py --tier all          # everything, and the latency run

Each step writes into a fresh output directory; committed files are only read. Every field of
a regenerated result must equal the committed one, unless SPECS below names the field as
machine-dependent. Those are listed in the report with both values and never compared.

Output: reproduction-report.json and, next to it, the raw regenerated files and logs.

Exit code
  0  every step of the tier ran and every compared field matched
  1  a compared field differed, a check failed, or a step crashed
  2  usage error
  3  nothing differed, but at least one step of the tier was skipped
Single tests that pytest skips are listed with their reason and do not change the code.

Standard library only. REPRODUCING.md maps the claims to the steps.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import time
from hashlib import sha256
from pathlib import Path
from typing import Any, Callable, Optional

ROOT = Path(__file__).resolve().parent.parent
CUSTODY = "bench/custody/results"
MATRIX = "bench/governed/results/scripted_matrix.json"
INTEGRITY = "bench/results/integrity.jsonl"
SEPARATE_RUN = "default-separate-users"
ABSENT = "<absent>"
SUMMARY_ROWS = 20  # differences printed per step; the report has all
KILL9_TRIALS = 50  # in the committed result
# The committed custody test log is from a root run. Without root only this test may skip.
ROOT_ONLY_CUSTODY_TEST = "test_privilege_separation_between_custodian_and_agent_users"

# ---------------------------------------------------------------------------------------
# Comparison specification: committed file -> (path pattern, why it is NOT compared).
# Every path that no pattern matches is compared and must be equal, including paths that
# exist on one side only. `*` is one key or list index, a final `**` is everything below.
# ---------------------------------------------------------------------------------------
ENVIRONMENT = ("environment.**", "machine, interpreter and commit of the run")
TIMING = "timing"
RACE = "depends on when SIGKILL lands relative to the commits in flight"

SPECS: dict[str, tuple[tuple[str, str], ...]] = {
    INTEGRITY: (),
    f"{CUSTODY}/five_modes.json": (ENVIRONMENT,),
    f"{CUSTODY}/refusals.json": (ENVIRONMENT,),
    f"{CUSTODY}/kill9.json": (
        ENVIRONMENT,
        ("trials_killed_while_producer_sending", RACE),
        ("restart_outcomes.started", RACE),
        ("restart_outcomes.refused_incomplete_final_line", RACE),
        ("acknowledged_commits_total", RACE),
        ("results.*.producer_still_sending_at_kill", RACE),
        ("results.*.acknowledged", RACE),
        ("results.*.final_journal_line_complete", RACE),
        ("results.*.restart", RACE),
        ("results.*.exit_code", RACE),
        ("results.*.recovered_commits", RACE),
        ("results.*.recovered_heads_match_ledger", "present only if the custodian restarted; see the checks"),
    ),
    f"{CUSTODY}/privsep.json": (
        ENVIRONMENT,
        ("custodian_and_agent_python", "interpreter of the run"),
        ("custodian_uid", "first unused uid on the machine; see the checks"),
        ("agent_uid", "first unused uid on the machine; see the checks"),
        ("agent_gid", "first unused uid on the machine; see the checks"),
    ),
    f"{CUSTODY}/latency.json": (
        ENVIRONMENT,
        ("results.*.full_verify_local.**", TIMING),
        ("results.*.client_verify_file.**", TIMING),
        ("results.*.deltas.*.client_commit_file.**", TIMING),
        ("results.*.deltas.*.direct_post.**", TIMING),
    ),
    MATRIX: (
        ENVIRONMENT,
        ("runs.*.wall_seconds", TIMING),
        ("runs.*.timings.totals.seconds.**", TIMING),
        ("runs.*.timings.totals.gateway_round_trips.*.max_ms", TIMING),
        ("runs.*.timings.totals.gateway_round_trips.*.mean_ms", TIMING),
        ("runs.*.timings.totals.gateway_round_trips.*.median_ms", TIMING),
        ("runs.*.model.base_url", "random loopback port of the scripted server"),
        ("runs.*.isolation.uid", "uid of the caller"),
        ("runs.*.isolation.uids.**", "unused uids on the machine; see the checks"),
        ("runs.*.isolation.check.tested_as.uid", "unused uid on the machine; see the checks"),
        ("runs.*.isolation.check.tested_as.gid", "unused uid on the machine; see the checks"),
    ),
}


def flatten(value: Any, path: tuple[str, ...] = ()) -> dict[tuple[str, ...], Any]:
    """Leaves by path. An empty object or list is a leaf, so that losing its content shows."""
    items = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
    leaves: dict[tuple[str, ...], Any] = {}
    for key, child in items:
        leaves.update(flatten(child, (*path, str(key))))
    return leaves or {path: value}


def matches(pattern: str, path: tuple[str, ...]) -> bool:
    parts = pattern.split(".")
    if parts[-1] == "**":
        parts = parts[:-1]
        if len(path) <= len(parts):
            return False
        path = path[:len(parts)]
    return len(parts) == len(path) and all(p in ("*", q) for p, q in zip(parts, path))


def same(a: Any, b: Any) -> bool:
    """Equal in value and JSON type: True is not 1, 0 is not 0.0, null is not 0."""
    return type(a) is type(b) and a == b


def compare(committed: Any, regenerated: Any, spec: tuple[tuple[str, str], ...]) -> dict:
    left, right = flatten(committed), flatten(regenerated)
    result: dict = {"deterministic_fields": 0, "mismatches": [], "machine_dependent": []}
    for path in [*left, *(p for p in right if p not in left)]:
        row = {"path": ".".join(path), "committed": left.get(path, ABSENT), "regenerated": right.get(path, ABSENT)}
        reason = next((why for pattern, why in spec if matches(pattern, path)), None)
        if reason is not None:
            result["machine_dependent"].append({**row, "reason": reason})
            continue
        result["deterministic_fields"] += 1
        if path not in left or path not in right or not same(left[path], right[path]):
            result["mismatches"].append(row)
    return result


# ---------------------------------------------------------------------------------------
# Running things
# ---------------------------------------------------------------------------------------
class Skip(Exception):
    """The step cannot run here."""


class Failed(Exception):
    """The step ran and did not produce a comparable result."""


class Context:
    def __init__(self, out: Path, kill9_trials: int) -> None:
        self.out, self.kill9_trials = out, kill9_trials
        self.root = hasattr(os, "geteuid") and os.geteuid() == 0
        self.env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", NO_COLOR="1", PYTHONPATH=os.pathsep.join(
            filter(None, [str(ROOT), os.environ.get("PYTHONPATH")])))
        self.matrix: Optional[tuple[int, dict]] = None

    def run(self, step: dict, name: str, *args: str, timeout: int, ok: tuple[int, ...] = (0,),
            **env: str) -> tuple[int, str]:
        """Run Python with ``args``; keep stdout as NAME and stderr as NAME.stderr in the output directory."""
        step["command"] = " ".join(["python", *args])
        output = self.out / name
        with output.open("wb") as stdout, (self.out / f"{name}.stderr").open("wb") as stderr:
            try:
                code = subprocess.run([sys.executable, *args], cwd=ROOT, env={**self.env, **env}, stdout=stdout,
                                      stderr=stderr, stdin=subprocess.DEVNULL, timeout=timeout).returncode
            except subprocess.TimeoutExpired:
                raise Failed(f"no result after {timeout} s") from None
        step["exit_code"] = code
        step["regenerated"] = name
        if code not in ok:
            tail = (self.out / f"{name}.stderr").read_text(errors="replace")[-600:].strip()
            step["failure"] = f"the script exited {code}" + (f": {tail}" if tail else "")
        return code, output.read_text(encoding="utf-8", errors="replace")


def load(text: str, name: str) -> Any:
    try:
        return json.loads(text)
    except ValueError as exc:
        raise Failed(f"{name} is not JSON: {exc}") from None


def committed(step: dict, relative: str) -> str:
    raw = (ROOT / relative).read_bytes()
    step["committed"], step["committed_sha256"] = relative, sha256(raw).hexdigest()
    return raw.decode("utf-8")


def check(step: dict, name: str, passed: bool, detail: Any = None) -> None:
    step.setdefault("checks", []).append({"check": name, "passed": bool(passed), "detail": detail})


def need_root() -> None:
    if platform.system() != "Linux" or os.geteuid() != 0:
        raise Skip("needs Linux and root: it starts processes under other user ids")


def need_module(*names: str, hint: str) -> None:
    missing = [n for n in names if importlib.util.find_spec(n) is None]
    if missing:
        raise Skip(f"{', '.join(missing)} not installed ({hint})")


# ---------------------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------------------
def integrity(ctx: Context, step: dict) -> None:
    _, text = ctx.run(step, "integrity.jsonl", "bench/reproduce_integrity.py", ".", timeout=600)
    rows = [load(line, "integrity.jsonl") for line in text.splitlines()]
    reference = [json.loads(line) for line in committed(step, INTEGRITY).splitlines()]
    step.update(compare(reference, rows, SPECS[INTEGRITY]))
    if not rows:
        raise Failed("no output")
    # bench/README.md published these numbers before a result file was committed.
    prose = " ".join((ROOT / "bench" / "README.md").read_text(encoding="utf-8").split())
    first, last = rows[0], rows[-1]
    for name, pattern, value in (
            ("original events", r"produced (\d+) original events", str(first.get("original_entries"))),
            ("mutations detected", r"(\d+)/\d+ detected and localized", str(first.get("detected"))),
            ("mutations localized", r"(\d+)/\d+ detected and localized", str(first.get("localized"))),
            ("mutations made", r"\d+/(\d+) detected and localized", str(first.get("mutations"))),
            ("head", r"a head of `([0-9a-f]{64})`", first.get("head")),
            ("report rows", r"(\d+) matching HTML timeline rows", str(last.get("rows")))):
        found = re.search(pattern, prose)
        published = found.group(1) if found else ABSENT
        check(step, f"bench/README.md: {name}", published == value, {"published": published, "regenerated": value})


def custody_json(script: str, timeout: int) -> Callable[[Context, dict], dict]:
    def run(ctx: Context, step: dict) -> dict:
        _, text = ctx.run(step, f"{script}.json", f"bench/custody/{script}.py", timeout=timeout)
        relative = f"{CUSTODY}/{script}.json"
        document = load(text, f"{script}.json")
        step.update(compare(json.loads(committed(step, relative)), document, SPECS[relative]))
        return document
    return run


def privsep(ctx: Context, step: dict) -> None:
    need_root()
    document = custody_json("privsep", 300)(ctx, step)
    uids = [document.get("custodian_uid"), document.get("agent_uid")]
    check(step, "custodian and agent ran under two different non-root uids", len(set(uids)) == 2 and all(uids), uids)


def kill9(ctx: Context, step: dict) -> None:
    trials = ctx.kill9_trials
    _, text = ctx.run(step, "kill9.json", "bench/custody/kill9.py", "--trials", str(trials), timeout=1800)
    document = load(text, "kill9.json")
    relative = f"{CUSTODY}/kill9.json"
    reference = json.loads(committed(step, relative))
    spec = SPECS[relative]
    if trials != KILL9_TRIALS:
        # The seed fixes each trial's kill point in order, so the first N trials correspond.
        reference["results"] = reference["results"][:trials]
        spec += (("trials", f"reduced with --kill9-trials; first {trials} of {KILL9_TRIALS} trials compared"),)
    step["parameters"] = {"trials": trials, "committed_trials": KILL9_TRIALS}
    step.update(compare(reference, document, spec))
    rows = document["results"]
    check(step, "the requested number of trials ran", len(rows) == document["trials"] == trials, len(rows))
    check(step, "each trial restarted, or refused an incomplete final line as documented",
          all(r["restart"] in ("started", "refused_incomplete_final_line") for r in rows))
    check(step, "after each restart every recovered head was one of the ledger's",
          all(r.get("recovered_heads_match_ledger") is True for r in rows if r["restart"] == "started"))
    check(step, "each trial acknowledged at least as many commits as its kill point",
          all(r["acknowledged"] >= r["killed_after_ack"] for r in rows))


OUTCOME = re.compile(r"^(tests/\S+?\.py::.+) (PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)(?: \(.*\))?\s*(?:\[ *\d+%\])?$")


def outcomes(log: str) -> dict[str, str]:
    return {m.group(1): m.group(2) for m in map(OUTCOME.match, log.splitlines()) if m}


def pytest(ctx: Context, step: dict, name: str, *args: str) -> dict[str, str]:
    need_module("pytest", hint="requirements/test.lock or the `test` extra")
    # As root the root-only tests must run: with this set they fail instead of skipping.
    required = {"ADL_REQUIRE_PRIVSEP": "1"} if ctx.root and platform.system() == "Linux" else {}
    # Its own temporary root: /tmp/pytest-of-USER may be left over from, and owned by, another user.
    with tempfile.TemporaryDirectory(prefix="adl-reproduce-") as temporary:
        _, log = ctx.run(step, name, "-m", "pytest", "-v", "-rs", "-p", "no:cacheprovider", *args,
                         timeout=2400, COLUMNS="200", PYTEST_DEBUG_TEMPROOT=temporary, **required)
    found = outcomes(log)
    lines = log.strip().splitlines()
    step["summary_line"] = lines[-1].strip("= ") if lines else ""
    step["tests"] = found
    step["skipped_tests"] = [line for line in lines if line.startswith("SKIPPED [")]
    check(step, "tests were collected", bool(found), len(found))
    return found


GOVERNED_TESTS = ("tests/test_governed_refunds.py", "tests/test_governed_refunds_smoke.py")


def tests(ctx: Context, step: dict) -> None:
    found = pytest(ctx, step, "pytest_suite.txt", "tests", *(f"--ignore={f}" for f in GOVERNED_TESTS))
    reference = outcomes(committed(step, f"{CUSTODY}/pytest_test_custody.txt"))
    current = {k: v for k, v in found.items() if k.startswith("tests/test_custody.py::")}
    skipped = f"tests/test_custody.py::{ROOT_ONLY_CUSTODY_TEST}"
    if not ctx.root and current.get(skipped) == "SKIPPED":
        reference.pop(skipped, None)
        current.pop(skipped)
        step["not_compared"] = [f"{skipped}: skipped without root; the committed log is from root"]
    step.update(compare({k: {"outcome": v} for k, v in reference.items()},
                        {k: {"outcome": v} for k, v in current.items()}, ()))


def governed_tests(ctx: Context, step: dict) -> None:
    need_live()
    pytest(ctx, step, "pytest_governed.txt", *GOVERNED_TESTS)


def need_live() -> None:
    need_module("langgraph", "langchain_core", "langchain_openai", "openai",
                hint="requirements/live.lock or the `live` extra, Python 3.11+")


def matrix_run(ctx: Context, step: dict) -> tuple[int, dict]:
    """The script makes all eight runs at once, so both matrix steps share one execution."""
    if ctx.matrix is None:
        target = ctx.out / "scripted_matrix.json"
        code, _ = ctx.run(step, "scripted_matrix.log", "bench/governed/scripted_matrix.py", "-o", str(target),
                          timeout=2400, ok=(0, 1))
        if not target.is_file():
            raise Failed(f"the script exited {code} and wrote no result")
        ctx.matrix = code, load(target.read_text(encoding="utf-8"), target.name)
    step["command"] = "python bench/governed/scripted_matrix.py -o OUT/scripted_matrix.json"
    step["exit_code"], step["regenerated"] = ctx.matrix[0], "scripted_matrix.json"
    return ctx.matrix


def without_runs(document: dict, keep: Callable[[str], bool]) -> dict:
    # Keyed by name, so that a missing or reordered run cannot shift the comparison.
    return {**document, "runs": {r["name"]: r for r in document["runs"] if keep(r["name"])}}


def matrix(ctx: Context, step: dict) -> None:
    need_live()
    code, document = matrix_run(ctx, step)
    reference = json.loads(committed(step, MATRIX))
    spec = (*SPECS[MATRIX], ("all_passed", "covers the separate-users run too; compared in that step"))
    step.update(compare(without_runs(reference, lambda n: n != SEPARATE_RUN),
                        without_runs(document, lambda n: n != SEPARATE_RUN), spec))
    not_passed = [r["name"] for r in document["runs"] if not r["passed"]]
    # Without root the script itself records the separate-users run as not run and exits 1.
    allowed = [] if ctx.root else [SEPARATE_RUN]
    check(step, "no run failed" + ("" if ctx.root else " (the separate-users run needs root)"),
          not_passed == allowed and code == (1 if allowed else 0), {"exit_code": code, "not_passed": not_passed})


def matrix_separate_users(ctx: Context, step: dict) -> None:
    need_root()
    need_live()
    _, document = matrix_run(ctx, step)
    reference = json.loads(committed(step, MATRIX))
    step.update(compare(without_runs(reference, lambda n: n == SEPARATE_RUN),
                        without_runs(document, lambda n: n == SEPARATE_RUN), SPECS[MATRIX]))
    row = next((r for r in document["runs"] if r["name"] == SEPARATE_RUN), {})
    uids = row.get("isolation", {}).get("uids", {})
    tested = row.get("isolation", {}).get("check", {}).get("tested_as", {})
    check(step, "three different non-root uids, and the denials were tested under the agent's",
          len(set(uids.values())) == 3 and all(uids.values()) and tested.get("uid") == uids.get("agent"), uids)


CORE, PRIVILEGED, GOVERNED, ALL = "core", "privileged", "governed", "all"
STEPS: tuple[tuple[str, str, tuple[str, ...], Callable[[Context, dict], Any]], ...] = (
    ("integrity", "Integrity scenarios and mutations", (CORE, PRIVILEGED, GOVERNED, ALL), integrity),
    ("five_modes", "13 checkpoint scenarios in five modes", (CORE, PRIVILEGED, GOVERNED, ALL),
     custody_json("five_modes", 600)),
    ("refusals", "Commits the custodian must refuse", (CORE, PRIVILEGED, GOVERNED, ALL),
     custody_json("refusals", 300)),
    ("kill9", "kill -9 during a burst of commits", (CORE, PRIVILEGED, GOVERNED, ALL), kill9),
    ("tests", "Test suite without the governed-refunds tests", (CORE, PRIVILEGED, GOVERNED, ALL), tests),
    ("privsep", "Custodian and agent as two users", (PRIVILEGED, ALL), privsep),
    ("governed_matrix", "Scripted governed-refunds matrix, seven same-user runs", (GOVERNED, ALL), matrix),
    ("governed_tests", "Governed-refunds tests", (GOVERNED, ALL), governed_tests),
    ("governed_separate_users", "Scripted governed-refunds run under three users", (ALL,), matrix_separate_users),
    ("latency", "Custody latency", (ALL,), custody_json("latency", 1800)),
)


def execute(ctx: Context, name: str, title: str, function: Callable[[Context, dict], Any]) -> dict:
    step: dict = {"step": name, "title": title}
    start = time.perf_counter()
    try:
        function(ctx, step)
        bad = step.get("mismatches") or [c for c in step.get("checks", ()) if not c["passed"]]
        step["status"] = "mismatch" if bad else "failed" if "failure" in step else "matched"
    except Skip as exc:
        step.update(status="skipped", reason=str(exc))
    except Failed as exc:
        step.update(status="failed", failure="; ".join(filter(None, [str(exc), step.get("failure")])))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        step.update(status="failed", failure=f"unexpected result: {type(exc).__name__}: {exc}")
    step["seconds"] = round(time.perf_counter() - start, 1)
    return step


# ---------------------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------------------
def git(*args: str) -> Optional[str]:
    try:  # safe.directory: under sudo the checkout belongs to another user
        done = subprocess.run(["git", "-c", f"safe.directory={ROOT}", "-C", str(ROOT), *args],
                              capture_output=True, text=True)
    except OSError:
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def source() -> dict:
    status = git("status", "--porcelain")
    commit = git("rev-parse", "HEAD")
    return {"commit": commit or os.environ.get("ADL_SOURCE_COMMIT") or None,
            "commit_from": "git" if commit else "ADL_SOURCE_COMMIT, not checked" if
            os.environ.get("ADL_SOURCE_COMMIT") else None,
            "working_tree_clean": None if status is None else status == "",
            "decision_ledger_tree": git("rev-parse", "HEAD:decision_ledger")}


def cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 3] + "..."


def short(value: Any) -> str:
    return cut(value if value is ABSENT else json.dumps(value), 90)


def summary(report: dict) -> str:
    lines = [f"Reproduction, tier {report['tier']}: {report['result']} (exit {report['exit_code']})",
             f"commit {report['source']['commit'] or 'unknown'}, Python {report['environment']['python']}, "
             f"{report['environment']['platform']}, euid {report['environment']['euid']}", ""]
    for step in report["steps"]:
        counts = []
        if "deterministic_fields" in step:
            good = step["deterministic_fields"] - len(step["mismatches"])
            counts.append(f"{good}/{step['deterministic_fields']} compared fields equal")
            if step["machine_dependent"]:
                counts.append(f"{len(step['machine_dependent'])} machine-dependent, not compared")
        if step.get("checks"):
            counts.append(f"{sum(c['passed'] for c in step['checks'])}/{len(step['checks'])} checks")
        if step.get("summary_line"):
            counts.append(step["summary_line"])
        if step["status"] == "skipped":
            counts = [step["reason"]]
        lines.append(f"{step['status'].upper():9} {step['step']}: {'; '.join(counts)} [{step['seconds']} s]")
        rows = step.get("mismatches", [])
        for row in rows[:SUMMARY_ROWS]:
            lines.append(f"            {step['committed']} {cut(row['path'], 160)}: "
                         f"committed {short(row['committed'])}, regenerated {short(row['regenerated'])}")
        if len(rows) > SUMMARY_ROWS:
            lines.append(f"            ... and {len(rows) - SUMMARY_ROWS} more, all in reproduction-report.json")
        lines += [f"            check failed: {c['check']}: {short(c['detail'])}"
                  for c in step.get("checks", ()) if not c["passed"]]
        if "failure" in step:
            lines.append("            " + step["failure"].replace("\n", "\n            "))
        lines += [f"            not compared: {text}" for text in step.get("not_compared", ())]
        lines += [f"            {text}" for text in step.get("skipped_tests", ())]
    if report["not_in_tier"]:
        lines += ["", "Not part of this tier, so not run: " + ", ".join(report["not_in_tier"])]
    return "\n".join(lines) + "\n"


def verdict(steps: list[dict]) -> tuple[str, int]:
    states = {s["status"] for s in steps}
    if states & {"mismatch", "failed"}:
        return "NOT REPRODUCED", 1
    if "skipped" in states:
        return "INCOMPLETE", 3
    return "REPRODUCED", 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tier", choices=(CORE, PRIVILEGED, GOVERNED, ALL), default=CORE)
    parser.add_argument("--out", type=Path, help="new or empty directory (default: runs/reproduce-TIME)")
    parser.add_argument("--kill9-trials", type=int, default=KILL9_TRIALS, metavar="N",
                        help=f"1 to {KILL9_TRIALS} (default); fewer is faster and compares only the first N trials")
    args = parser.parse_args(argv)
    if not 1 <= args.kill9_trials <= KILL9_TRIALS:
        parser.error(f"--kill9-trials must be between 1 and {KILL9_TRIALS}")
    out = (args.out or ROOT / "runs" / time.strftime("reproduce-%Y%m%dT%H%M%S")).resolve()
    try:
        out.mkdir(parents=True, exist_ok=True)
        if any(out.iterdir()):
            parser.error(f"{out} is not empty")
    except OSError as exc:
        parser.error(f"cannot use {out}: {exc}")

    ctx = Context(out, args.kill9_trials)
    report: dict = {
        "format": "adl-reproduction-report/1", "tier": args.tier, "result": None, "exit_code": None,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "source": source(),
        "environment": {"python": platform.python_version(), "platform": platform.platform(),
                        "cpu_count": os.cpu_count(), "euid": os.geteuid() if hasattr(os, "geteuid") else None},
        "not_in_tier": [name for name, _, tiers, _ in STEPS if args.tier not in tiers], "steps": []}
    for name, title, tiers, function in STEPS:
        if args.tier in tiers:
            print(f"running {name}: {title}", file=sys.stderr, flush=True)
            report["steps"].append(execute(ctx, name, title, function))
            print(f"  {report['steps'][-1]['status']}", file=sys.stderr, flush=True)
    report["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    report["result"], report["exit_code"] = verdict(report["steps"])
    (out / "reproduction-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    text = summary(report)
    (out / "summary.txt").write_text(text, encoding="utf-8")
    print(text + f"\nReport: {out / 'reproduction-report.json'}")
    return report["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
