#!/usr/bin/env python3
"""Rerun the evidence scripts and compare what they produce with the committed results.

    python3 scripts/reproduce.py --tier core         # no root, no optional extra; needs pytest
    python3 scripts/reproduce.py --tier governed     # core + scripted refunds (the `live` extra)
    sudo ... python3 scripts/reproduce.py --tier privileged   # core + two-user run (Linux, root)
    sudo ... python3 scripts/reproduce.py --tier all          # everything, and the latency run
    sudo ... python3 scripts/reproduce.py --write-expected    # maintainers: bench/expected/
    sudo ... python3 scripts/reproduce.py --write-expected --pass NAME --out DIR   # the same in pieces:
    sudo ... python3 scripts/reproduce.py --write-expected --merge --out DIR       # each pass, then merge

Each step writes into a fresh output directory; committed files are only read. Every field of
a regenerated result must equal the committed one, unless SPECS below names the field as
machine-dependent. Of those the value is not compared, but the field must be there, in the
same structure. Every test must have the outcome that bench/expected/ records for it.

Output: reproduction-report.json and, next to it, the raw regenerated files and logs.

Exit code (the first that applies)
  1  NOT REPRODUCED: something differed or was missing, a check failed, or a step crashed
  2  usage error, nothing was run
  3  INCOMPLETE: nothing differed, but at least one step of the tier was skipped
  4  REPRODUCED (REDUCED: ...): nothing differed in a run made smaller with --kill9-trials
  5  REPRODUCED WITH LOCAL CHANGES, or AT AN UNKNOWN COMMIT: nothing differed, but the files
     are not, or are not known to be, those of a commit
  0  REPRODUCED at COMMIT: every step ran on a clean tree and nothing differed
The status also names what makes a result weaker without changing the code: a commit that was only stated, tests
that were skipped, and a Python version other than the tested one. Only without such a note is it unqualified.

Standard library only. REPRODUCING.md maps the claims to the steps.
"""
from __future__ import annotations

import argparse
import ast
import importlib.metadata
import importlib.util
import json
import math
import os
import platform
import re
import stat
import subprocess
import sys
import tempfile
import time
from hashlib import sha1, sha256
from pathlib import Path
from typing import Any, Callable, Optional

ROOT = Path(__file__).resolve().parent.parent
CUSTODY = "bench/custody/results"
MATRIX = "bench/governed/results/scripted_matrix.json"
EVALUATION = "bench/governed/results/scripted_evaluation.json"
REDTEAM = "bench/governed/results/scripted_redteam.json"
INTEGRITY = "bench/results/integrity.jsonl"
EXPECTED = "bench/expected"
SEPARATE_RUN = "default-separate-users"
ABSENT = "<absent>"
SUMMARY_ROWS = 20  # differences printed per step; the report has all
KILL9_TRIALS = 50  # in the committed result
TESTED_PYTHON = "3.12"  # of the governed results, of bench/expected/, and of the runs of this script in CI
# The committed custody test log is from a root run. Without root only this test may skip.
ROOT_ONLY_CUSTODY_TEST = "test_privilege_separation_between_custodian_and_agent_users"

# ---------------------------------------------------------------------------------------
# Comparison specification: committed file -> (path pattern, why it is NOT compared).
# Every path that no pattern matches is compared and must be equal. A pattern excludes the
# VALUE only: the path must exist on both sides, inside the same objects and lists, and hold
# the same JSON type (a number may be written with or without a fraction).
# `*` is one key or list index (or a part of one), a final `**` is everything below.
# ---------------------------------------------------------------------------------------
ENVIRONMENT = ("environment.**", "machine, interpreter and commit of the run")
CUSTODY_ENVIRONMENT = (
    ("environment.decision_ledger_tree", "both compared with the library files present; see the checks"),
    ("environment.*_modified", "reported; see the checks and `reported`"),
    ENVIRONMENT,
)
TIMING = "timing"
RACE = "depends on when SIGKILL lands relative to the commits in flight"

SPECS: dict[str, tuple[tuple[str, str], ...]] = {
    INTEGRITY: (),
    f"{CUSTODY}/five_modes.json": CUSTODY_ENVIRONMENT,
    f"{CUSTODY}/refusals.json": CUSTODY_ENVIRONMENT,
    f"{CUSTODY}/kill9.json": (
        *CUSTODY_ENVIRONMENT,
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
        *CUSTODY_ENVIRONMENT,
        ("custodian_and_agent_python", "interpreter of the run"),
        ("custodian_uid", "first unused uid on the machine; see the checks"),
        ("agent_uid", "first unused uid on the machine; see the checks"),
        ("agent_gid", "first unused uid on the machine; see the checks"),
    ),
    f"{CUSTODY}/latency.json": (
        *CUSTODY_ENVIRONMENT,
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
    EVALUATION: (ENVIRONMENT,),
    REDTEAM: (ENVIRONMENT,),
}


# Fields that are written only for one of the possible results, so may exist on one side only.
# The kill9 step checks that each is there exactly when it belongs there.
OPTIONAL = {f"{CUSTODY}/kill9.json": ("results.*.exit_code", "results.*.recovered_heads_match_ledger")}
# Excluded fields that the governed scripts write as null where Git cannot answer, as in the container.
NULL_WITHOUT_GIT = ("environment.commit", "environment.working_tree_clean")


def flatten(value: Any, path: tuple[str, ...] = ()) -> dict[tuple[str, ...], Any]:
    """Leaves by path. An empty object or list is a leaf, so that losing its content shows."""
    items = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
    leaves: dict[tuple[str, ...], Any] = {}
    for key, child in items:
        leaves.update(flatten(child, (*path, str(key))))
    return leaves or {path: value}


def containers(value: Any, path: tuple[str, ...] = ()) -> dict[tuple[str, ...], str]:
    """Path -> kind of every object and list, because flatten() writes {"0": x} and [x] alike."""
    if not isinstance(value, (dict, list)):
        return {}
    found = {path: "<object>" if isinstance(value, dict) else "<list>"}
    for key, child in value.items() if isinstance(value, dict) else enumerate(value):
        found.update(containers(child, (*path, str(key))))
    return found


def matches(pattern: str, path: tuple[str, ...]) -> bool:
    parts = pattern.split(".")
    if parts[-1] == "**":
        parts = parts[:-1]
        if len(path) <= len(parts):
            return False
        path = path[:len(parts)]
    return len(parts) == len(path) and all(
        q.endswith(p[1:]) if p.startswith("*") else p == q for p, q in zip(parts, path))


def same(a: Any, b: Any) -> bool:
    """Equal in value and JSON type: True is not 1, 0 is not 0.0, null is not 0."""
    return type(a) is type(b) and a == b


def json_type(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return "null" if value is None else "boolean"
    return ("number" if isinstance(value, (int, float)) else "string" if isinstance(value, str) else
            "object" if isinstance(value, dict) else "list")


def compare(committed: Any, regenerated: Any, spec: tuple[tuple[str, str], ...],
            optional: tuple[str, ...] = (), nullable: tuple[str, ...] = ()) -> dict:
    left, right = flatten(committed), flatten(regenerated)
    result: dict = {"deterministic_fields": 0, "mismatches": [], "machine_dependent": []}
    for path in [*left, *(p for p in right if p not in left)]:
        row = {"path": ".".join(path), "committed": left.get(path, ABSENT), "regenerated": right.get(path, ABSENT)}
        reason = next((why for pattern, why in spec if matches(pattern, path)), None)
        there = path in left and path in right
        kept = json_type(left[path]) == json_type(right[path]) or (
            right[path] is None and any(matches(p, path) for p in nullable)) if there else \
            any(matches(p, path) for p in optional)
        if reason is not None and kept:
            result["machine_dependent"].append({**row, "reason": reason})
            continue
        result["deterministic_fields"] += 1
        if not there or not same(left[path], right[path]):
            result["mismatches"].append(row)
    kinds, other = containers(committed), containers(regenerated)
    listed = {row["path"] for row in result["mismatches"]}
    for path in kinds:
        if other.get(path, kinds[path]) != kinds[path] and ".".join(path) not in listed:
            result["deterministic_fields"] += 1
            result["mismatches"].append(
                {"path": ".".join(path), "committed": kinds[path], "regenerated": other[path]})
    return result


# ---------------------------------------------------------------------------------------
# Running things
# ---------------------------------------------------------------------------------------
class Skip(Exception):
    """The step cannot run here."""


class Failed(Exception):
    """The step ran and did not produce a comparable result."""


LIVE_MODULES = ("langgraph", "langchain_core", "langchain_openai", "openai")


def missing(*names: str) -> list[str]:
    return [n for n in names if importlib.util.find_spec(n) is None]


class Context:
    def __init__(self, out: Path, kill9_trials: int) -> None:
        self.out, self.kill9_trials = out, kill9_trials
        self.root = hasattr(os, "geteuid") and os.geteuid() == 0
        self.live = not missing(*LIVE_MODULES)
        self.user: Optional[int] = None  # set by --write-expected: run as this uid instead
        self.env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", NO_COLOR="1", PYTHONPATH=os.pathsep.join(
            filter(None, [str(ROOT), os.environ.get("PYTHONPATH")])))
        # These could deselect tests or drop every assert statement.
        for name in ("PYTEST_ADDOPTS", "PYTHONOPTIMIZE"):
            self.env.pop(name, None)
        # provenance.py would record the workflow run around this, which can be at another commit.
        for name in [n for n in self.env if n.startswith(("GITHUB_", "RUNNER_")) or n in ("ImageOS", "ImageVersion")]:
            del self.env[name]
        self.matrix: Optional[tuple[int, dict]] = None

    def run(self, step: dict, name: str, *args: str, timeout: int, ok: tuple[int, ...] = (0,),
            **env: str) -> tuple[int, str]:
        """Run Python with ``args``; keep stdout as NAME and stderr as NAME.stderr in the output directory."""
        step["command"] = " ".join(["python", *args])
        output = self.out / name
        identity: dict = {} if self.user is None else {"user": self.user, "group": self.user, "extra_groups": []}
        with output.open("wb") as stdout, (self.out / f"{name}.stderr").open("wb") as stderr:
            try:
                code = subprocess.run([sys.executable, *args], cwd=ROOT, env={**self.env, **env}, stdout=stdout,
                                      stderr=stderr, stdin=subprocess.DEVNULL, timeout=timeout, **identity).returncode
            except subprocess.TimeoutExpired:
                raise Failed(f"no result after {timeout} s") from None
        step["exit_code"] = code
        step["regenerated"] = name
        if code not in ok:
            tail = (self.out / f"{name}.stderr").read_text(errors="replace")[-600:].strip()
            step["failure"] = f"the script exited {code}" + (f": {tail}" if tail else "")
        return code, output.read_text(encoding="utf-8", errors="replace")


def unique(pairs: list[tuple[str, Any]]) -> dict:
    """An object with a repeated key has no single meaning; json.loads would keep the last."""
    document = dict(pairs)
    if len(document) != len(pairs):
        keys = [k for k, _ in pairs]
        raise ValueError(f"repeated key {next(k for k in keys if keys.count(k) > 1)!r}")
    return document


def load(text: str, name: str) -> Any:
    try:
        return json.loads(text, object_pairs_hook=unique)
    except ValueError as exc:
        raise Failed(f"{name} is not usable JSON: {exc}") from None


def committed(step: dict, relative: str) -> str:
    raw = (ROOT / relative).read_bytes()
    step["committed"], step["committed_sha256"] = relative, sha256(raw).hexdigest()
    return raw.decode("utf-8")


def check(step: dict, name: str, passed: bool, detail: Any = None) -> None:
    step.setdefault("checks", []).append({"check": name, "passed": bool(passed), "detail": detail})


def tree_hash(directory: Path) -> str:
    """The id Git gives this directory, computed from the files, so it also works without Git."""
    rows = []
    for path in directory.iterdir():
        if path.name == "__pycache__" or path.suffix in (".pyc", ".pyo", ".pyd"):
            continue  # ignored by .gitignore
        name = path.name.encode()
        if path.is_dir() and not path.is_symlink():
            rows.append((name + b"/", b"40000 " + name, tree_hash(path)))
            continue
        data = os.readlink(path).encode() if path.is_symlink() else path.read_bytes()
        mode = (b"120000 " if path.is_symlink() else
                b"100755 " if path.stat().st_mode & stat.S_IXUSR else b"100644 ")
        rows.append((name, mode + name, sha1(b"blob %d\0" % len(data) + data).hexdigest()))
    body = b"".join(entry + b"\0" + bytes.fromhex(digest) for _, entry, digest in sorted(rows))
    return sha1(b"tree %d\0" % len(body) + body).hexdigest()


def check_library(step: dict, reference: dict, document: dict) -> None:
    """The committed result must come from the library that is here, and so must the new one."""
    present = tree_hash(ROOT / "decision_ledger")
    old, new = reference["environment"], document["environment"]
    check(step, "the committed result was measured on the decision_ledger/ that is present",
          old["decision_ledger_tree"] == present and old["decision_ledger_modified"] is False,
          {"committed": old["decision_ledger_tree"], "modified": old["decision_ledger_modified"], "present": present})
    # The scripts ask Git and write "unknown" without it. An export inside another repository
    # may get an answer from there, so what they say counts only if this checkout is one.
    if git_root() is not None:
        check(step, "the evidence script saw the same decision_ledger/",
              new["decision_ledger_tree"] in (present, "unknown"),
              {"regenerated": new["decision_ledger_tree"], "present": present})
    # Without an answer from Git the scripts write "unknown" and count the files as modified.
    step["reported"] = {f"{side} {k}": None if e["decision_ledger_tree"] == "unknown" else v
                        for side, e in (("committed", old), ("regenerated", new))
                        for k, v in e.items() if k.endswith("_modified")}


def check_timings(step: dict) -> None:
    """Timings are not compared, but each must at least be a measurement."""
    rows = [r for r in step["machine_dependent"] if r["reason"] == TIMING]
    bad = [r["path"] for r in rows if type(r["regenerated"]) not in (int, float)
           or not math.isfinite(r["regenerated"]) or r["regenerated"] < 0]
    check(step, "every timing is a number, not negative", bool(rows) and not bad, bad or len(rows))


def need_root() -> None:
    if platform.system() != "Linux" or os.geteuid() != 0:
        raise Skip("needs Linux and root: it starts processes under other user ids")


def others_can_run_python() -> bool:
    """The three-user runs start this interpreter, with its packages, under other user ids."""
    try:
        return subprocess.run([sys.executable, "-c", "import langgraph"], user=65534, group=65534, extra_groups=[],
                              cwd="/", capture_output=True, timeout=120).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def need_module(*names: str, hint: str) -> None:
    if missing(*names):
        raise Skip(f"{', '.join(missing(*names))} not installed ({hint})")


# ---------------------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------------------
def integrity(ctx: Context, step: dict) -> None:
    _, text = ctx.run(step, "integrity.jsonl", "bench/reproduce_integrity.py", ".", timeout=600)
    rows = [load(line, "integrity.jsonl") for line in text.splitlines()]
    reference = [load(line, INTEGRITY) for line in committed(step, INTEGRITY).splitlines()]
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
        reference = load(committed(step, relative), relative)
        step.update(compare(reference, document, SPECS[relative]))
        check_library(step, reference, document)
        if any(why == TIMING for _, why in SPECS[relative]):
            check_timings(step)
        return document
    return run


def privsep(ctx: Context, step: dict) -> None:
    need_root()
    document = custody_json("privsep", 300)(ctx, step)
    uids = [document.get("custodian_uid"), document.get("agent_uid")]
    check(step, "custodian and agent ran under two different non-root uids", len(set(uids)) == 2 and all(uids), uids)


# The fields that bench/custody/kill9.py writes for every trial, and those for one outcome only.
KILL9_FIELDS = {"killed_after_ack", "producer_still_sending_at_kill", "acknowledged", "final_journal_line_complete",
                "restart", "recovered_commits", "lost_acknowledged"}
KILL9_ONLY = {"started": {"recovered_heads_match_ledger"}, "refused_incomplete_final_line": {"exit_code"}}


def kill9(ctx: Context, step: dict) -> None:
    trials = ctx.kill9_trials
    _, text = ctx.run(step, "kill9.json", "bench/custody/kill9.py", "--trials", str(trials), timeout=1800)
    document = load(text, "kill9.json")
    relative = f"{CUSTODY}/kill9.json"
    reference = load(committed(step, relative), relative)
    spec = SPECS[relative]
    if trials != KILL9_TRIALS:
        # The seed fixes each trial's kill point in order, so the first N trials correspond.
        reference["results"] = reference["results"][:trials]
        spec += (("trials", f"reduced with --kill9-trials; first {trials} of {KILL9_TRIALS} trials compared"),)
    step["parameters"] = {"trials": trials, "committed_trials": KILL9_TRIALS}
    step.update(compare(reference, document, spec, OPTIONAL[relative]))
    check_library(step, reference, document)
    rows = document["results"]
    check(step, "the requested number of trials ran", len(rows) == document["trials"] == trials, len(rows))
    check(step, "each trial restarted, or refused an incomplete final line as documented",
          all(r["restart"] in ("started", "refused_incomplete_final_line") for r in rows))
    started = [r for r in rows if r["restart"] == "started"]
    refused = [r for r in rows if r["restart"] != "started"]
    sending = sum(r["producer_still_sending_at_kill"] is True for r in rows)
    step["observed"] = {"trials": len(rows), "killed while the producer was sending": sending,
                        "restarted": len(started), "refused to start": len(refused),
                        "acknowledged commits": sum(r["acknowledged"] for r in rows)}
    # The minimums, and why they are what they are, are stated in REPRODUCING.md.
    check(step, "in at least half of the trials the producer was still sending when SIGKILL was sent",
          2 * sending >= len(rows) > 0, sending)
    check(step, "at least one trial restarted and had its recovered commits read back",
          any(r["recovered_commits"] >= 1 for r in started), len(started))
    check(step, "after each restart every recovered head was one of the ledger's",
          all(r.get("recovered_heads_match_ledger") is True for r in started))
    check(step, "each refused start exited with a non-zero code",
          all(type(r.get("exit_code")) is int and r["exit_code"] > 0 for r in refused),
          [r.get("exit_code") for r in refused])
    wrong = [i for i, r in enumerate(rows) if r.keys() != KILL9_FIELDS | KILL9_ONLY.get(r["restart"], set())]
    check(step, "each trial has exactly the fields of its outcome", not wrong, {"trials": wrong})
    check(step, "the final journal line is complete in each trial that restarted, and only in those",
          all(r["final_journal_line_complete"] is (r["restart"] == "started") for r in rows))
    check(step, "each trial acknowledged at least as many commits as its kill point",
          all(r["acknowledged"] >= r["killed_after_ack"] for r in rows))
    totals = [document["trials_killed_while_producer_sending"], document["acknowledged_commits_total"],
              document["restart_outcomes"]["started"], document["restart_outcomes"]["refused_incomplete_final_line"]]
    counted = [sending, sum(r["acknowledged"] for r in rows), len(started),
               sum(r["restart"] == "refused_incomplete_final_line" for r in rows)]
    check(step, "the totals are those of the trials", totals == counted, {"stated": totals, "counted": counted})


OUTCOME = re.compile(r"^(tests/\S+?\.py::.+) (PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)(?: \(.*\))?\s*(?:\[ *\d+%\])?$")


# If a test writes to the terminal, that text separates its name from its outcome.
NAME_ONLY = re.compile(r"^(tests/\S+?\.py::.*\S) *$")
OUTCOME_ONLY = re.compile(r"^(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)(?: \(.*\))? +\[ *\d+%\]$")
# A module that pytest skipped as a whole has no line per test, only one in the summary.
SKIPPED_MODULE = re.compile(r"^SKIPPED \[\d+\] (tests/\S+?\.py):\d+: ")
COUNTED = re.compile(r"(\d+) (?:passed|failed|errors?|skipped|xfailed|xpassed)\b")


def outcomes(log: str) -> dict[str, str]:
    lines = log.splitlines()
    found: dict[str, str] = {}
    unfinished = None
    for line in lines:
        if match := OUTCOME.match(line):
            found[match.group(1)], unfinished = match.group(2), None
        elif match := NAME_ONLY.match(line):
            unfinished = match.group(1)
        elif unfinished and (match := OUTCOME_ONLY.match(line)):
            found[unfinished], unfinished = match.group(1), None
    files = {name.split("::")[0] for name in found}
    skipped = {m.group(1) for m in map(SKIPPED_MODULE.match, lines) if m}
    return {**found, **{name: "SKIPPED" for name in sorted(skipped - files)}}


def pytest(ctx: Context, step: dict, name: str, *args: str) -> dict[str, str]:
    need_module("pytest", hint="requirements/test.lock or the `test` extra")
    # As root the root-only tests must run: with this set they fail instead of skipping.
    env = {"ADL_REQUIRE_PRIVSEP": "1"} if ctx.root and platform.system() == "Linux" else {}
    # Its own temporary root: /tmp/pytest-of-USER may be left over from, and owned by, another user.
    with tempfile.TemporaryDirectory(prefix="adl-reproduce-") as temporary:
        if ctx.user is not None:
            os.chown(temporary, ctx.user, ctx.user)
            env["HOME"] = temporary
            # Two tests clone this checkout, which Git refuses for one of another user. Whoever has a
            # checkout of their own has no such problem, so this throwaway home trusts this one only.
            trusted = [str(ROOT), *filter(None, [git("rev-parse", "--absolute-git-dir")])]
            Path(temporary, ".gitconfig").write_text(
                "[safe]\n" + "".join(f"\tdirectory = {json.dumps(path)}\n" for path in trusted), encoding="utf-8")
        _, log = ctx.run(step, name, "-m", "pytest", "-v", "-rs", "-p", "no:cacheprovider", *args,
                         timeout=7200, COLUMNS="200", PYTEST_DEBUG_TEMPROOT=temporary, **env)
    return read_log(step, log)


def read_log(step: dict, log: str) -> dict[str, str]:
    """The outcome of every test in a log of pytest, with the check that none is missing."""
    found = outcomes(log)
    lines = log.strip().splitlines()
    step["summary_line"] = lines[-1].strip("= ") if lines else ""
    step["tests"] = found
    step["skipped_tests"] = [line for line in lines if line.startswith("SKIPPED [")]
    counted = sum(map(int, COUNTED.findall(step["summary_line"])))
    check(step, "the log names every test that pytest counted", len(found) == counted > 0,
          {"named": len(found), "counted": counted})
    return found


# Outcomes that a manifest may hold. A failing test is never an expected one.
EXPECTED_OUTCOMES = {"PASSED", "SKIPPED", "XFAIL"}
PROFILES = ("root+live", "user+live", "root+nolive", "user+nolive")
PASS_LOGS = {"tests": "pytest_suite.txt", "governed_tests": "pytest_governed.txt"}
# What --write-expected runs: pass -> (step, profile). Without the `live` extra the governed step is skipped.
PASSES = {f"{name}-{selected}": (name, selected) for selected in PROFILES for name in PASS_LOGS
          if name == "tests" or selected.endswith("+live")}


def profile(ctx: Context) -> str:
    return f"{'root' if ctx.root else 'user'}+{'live' if ctx.live else 'nolive'}"


# Without a Git checkout, as in the container, these skip; with one they must run.
NEED_CHECKOUT = ("tests/test_live_evaluation.py::test_require_commit_against_a_real_head",
                 "tests/test_live_evaluation.py::test_an_edited_pricing_file_runs_but_does_not_verify_elsewhere",
                 # The image build leaves the recorded live evidence out.
                 "tests/test_verify_live_evidence.py::test_the_committed_bundles_have_the_digests_from_the_job_logs")
# These compare with the code at an earlier commit. They skip where that commit is not in the checkout: in an
# unpacked archive, in the container and in a shallow clone. Where it is there, they must run.
NEED_COMMIT = {
    "tests/test_redteam_conditions.py::test_original_conditions_plan_and_figures_are_those_of_main": "b1441f1",
    "tests/test_redteam_conditions.py::test_original_conditions_inputs_are_those_of_main": "b1441f1",
    "tests/test_redteam_conditions.py::test_a_bundle_made_at_main_verifies_there_and_here_fails_only_on_provenance":
        "b1441f1",
    "tests/test_redteam_conditions.py::test_a_bundle_made_at_another_commit_does_not_name_the_workflow_around_the_tests":
        "b1441f1",
    "tests/test_verify_live_evidence.py::test_the_committed_bundles_verify_with_the_code_that_made_them[b1441f1]": "b1441f1",
    "tests/test_verify_live_evidence.py::test_the_committed_bundles_verify_with_the_code_that_made_them[6c1b0cb]": "6c1b0cb"}


def may_skip() -> dict[str, str]:
    """The tests that may skip in this copy of the repository although they pass elsewhere, and why."""
    here = git_root() is not None
    allowed = {} if here else dict.fromkeys(NEED_CHECKOUT, "it needs a Git checkout")
    return allowed | {test: f"it needs commit {commit}, which is not in this copy"
                      for test, commit in NEED_COMMIT.items()
                      if not here or git("cat-file", "-e", commit + "^{commit}") is None}


def compare_outcomes(ctx: Context, step: dict, name: str, found: dict[str, str]) -> None:
    """Compare every test with bench/expected/NAME.json, for the privileges and extras of this run."""
    relative, selected = f"{EXPECTED}/{name}.json", profile(ctx)
    raw = (ROOT / relative).read_bytes()
    manifest = load(raw.decode("utf-8"), relative)
    if selected not in manifest["profiles"]:
        raise Failed(f"{relative} has no expected outcomes for {selected}")
    expected = {test: value if isinstance(value, str) else value[selected]
                for test, value in manifest["outcomes"].items()
                if isinstance(value, str) or selected in value}
    if not expected or not set(expected.values()) <= EXPECTED_OUTCOMES:
        raise Failed(f"{relative} is empty or holds an outcome that cannot be expected")
    for test, why in may_skip().items():
        if expected.get(test) == "PASSED" and found.get(test) == "SKIPPED":
            expected.pop(test)
            found = {name: outcome for name, outcome in found.items() if name != test}
            step.setdefault("not_compared", []).append(f"{test}: skipped, because {why}")
    differences = [{"test": test, "expected": expected.get(test, ABSENT), "observed": found.get(test, ABSENT)}
                   for test in [*expected, *(t for t in found if t not in expected)]
                   if expected.get(test) != found.get(test)]
    step["expected_outcomes"] = {"manifest": relative, "sha256": sha256(raw).hexdigest(), "profile": selected,
                                 "tests": len(expected), "differences": differences}
    check(step, f"every test had the outcome that {relative} records for {selected}", not differences,
          f"{len(differences)} of {len(expected)} differ" if differences else len(expected))


def parsed(path: Path) -> ast.Module:
    try:
        return ast.parse(path.read_bytes())
    except (SyntaxError, ValueError):
        return ast.Module(body=[], type_ignores=[])  # pytest reports it


def needs_live(module: ast.Module) -> bool:
    """Does it import a package of the `live` extra, or call importorskip("one of them"), anywhere?"""
    names: list[Any] = []
    for node in ast.walk(module):
        if isinstance(node, ast.Import):
            names += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level:
            names.append(node.module)
        elif isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) == "importorskip":
            names += [value.value for value in [*node.args, *(k.value for k in node.keywords)][:1]
                      if isinstance(value, ast.Constant)]
    return any(isinstance(name, str) and name.split(".")[0] in LIVE_MODULES for name in names)


def has_tests(module: ast.Module) -> bool:
    return any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test")
               for node in ast.walk(module))


def test_files() -> dict[str, str]:
    """Test file -> the step it belongs to: governed_tests if it needs the `live` extra, else tests."""
    return {str(path.relative_to(ROOT)): "governed_tests" if needs_live(parsed(path)) else "tests"
            for path in sorted((ROOT / "tests").rglob("*.py")) if path.match("test_*.py") or path.match("*_test.py")}


def governed_files() -> list[str]:
    return [name for name, step in test_files().items() if step == "governed_tests"]


def uncollected_files() -> list[str]:
    """Files below tests/ that define tests, under a name that pytest does not look into."""
    collected = test_files()
    return sorted(name for path in (ROOT / "tests").rglob("*.py")
                  if (name := str(path.relative_to(ROOT))) not in collected and has_tests(parsed(path)))


def check_files(step: dict) -> None:
    """Every test file must be in a step and in the manifest of that step. None may drop out unseen."""
    listed = {name: {test.split("::")[0] for test in load(path.read_text(encoding="utf-8"), path.name)["outcomes"]}
              for name in ("tests", "governed_tests") if (path := ROOT / EXPECTED / f"{name}.json").is_file()}
    lost = {name: f"not in {EXPECTED}/{owner}.json; run --write-expected"
            for name, owner in test_files().items() if name not in listed.get(owner, ())}
    lost |= dict.fromkeys(uncollected_files(), "defines tests, but pytest does not collect a file of this name")
    check(step, "every test file belongs to a test step and to its list of expected outcomes", not lost, len(lost))
    for name, why in lost.items():
        check(step, f"{name}: {why}", False)


def run_tests(ctx: Context, step: dict) -> dict[str, str]:
    return pytest(ctx, step, PASS_LOGS["tests"], "tests", *(f"--ignore={f}" for f in governed_files()))


def run_governed_tests(ctx: Context, step: dict) -> dict[str, str]:
    return pytest(ctx, step, PASS_LOGS["governed_tests"], *governed_files())


def tests(ctx: Context, step: dict) -> None:
    check_files(step)
    found = run_tests(ctx, step)
    compare_outcomes(ctx, step, "tests", found)
    # The custody tests also have a committed log, which is part of the evidence.
    reference = outcomes(committed(step, f"{CUSTODY}/pytest_test_custody.txt"))
    current = {k: v for k, v in found.items() if k.startswith("tests/test_custody.py::")}
    skipped = f"tests/test_custody.py::{ROOT_ONLY_CUSTODY_TEST}"
    if not ctx.root and current.get(skipped) == "SKIPPED":
        reference.pop(skipped, None)
        current.pop(skipped)
        step.setdefault("not_compared", []).append(
            f"{skipped}: skipped without root; the committed log is from root")
    step.update(compare({k: {"outcome": v} for k, v in reference.items()},
                        {k: {"outcome": v} for k, v in current.items()}, ()))


def governed_tests(ctx: Context, step: dict) -> None:
    need_live()
    check_files(step)
    compare_outcomes(ctx, step, "governed_tests", run_governed_tests(ctx, step))


def need_live() -> None:
    need_module(*LIVE_MODULES, hint="requirements/live.lock or the `live` extra, Python 3.11+")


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


def nullable() -> tuple[str, ...]:
    return NULL_WITHOUT_GIT if git_root() is None else ()


def report_clean(step: dict, reference: dict, document: dict) -> None:
    step["reported"] = {f"{side} working_tree_clean": d["environment"]["working_tree_clean"]
                        for side, d in (("committed", reference), ("regenerated", document))}


def without_runs(document: dict, keep: Callable[[str], bool]) -> dict:
    # Keyed by name, so that a missing or reordered run cannot shift the comparison. A second run
    # of the same name gets a key of its own and is then a difference.
    runs: dict[str, dict] = {}
    for run in filter(lambda r: keep(r["name"]), document["runs"]):
        count = sum(r["name"] == run["name"] for r in runs.values())
        runs[run["name"] + (f" (repeated {count})" if count else "")] = run
    return {**document, "runs": runs}


def matrix(ctx: Context, step: dict) -> None:
    need_live()
    code, document = matrix_run(ctx, step)
    reference = load(committed(step, MATRIX), MATRIX)
    spec = (*SPECS[MATRIX], ("all_passed", "covers the separate-users run too; compared in that step"))
    step.update(compare(without_runs(reference, lambda n: n != SEPARATE_RUN),
                        without_runs(document, lambda n: n != SEPARATE_RUN), spec, nullable=nullable()))
    check_timings(step)
    report_clean(step, reference, document)
    not_passed = [r["name"] for r in document["runs"] if not r["passed"]]
    # Without root the script itself records the separate-users run as not run and exits 1.
    allowed = [] if ctx.root else [SEPARATE_RUN]
    check(step, "no run failed" + ("" if ctx.root else " (the separate-users run needs root)"),
          not_passed == allowed and code == (1 if allowed else 0), {"exit_code": code, "not_passed": not_passed})


def matrix_separate_users(ctx: Context, step: dict) -> None:
    need_root()
    need_live()
    _, document = matrix_run(ctx, step)
    reference = load(committed(step, MATRIX), MATRIX)
    step.update(compare(without_runs(reference, lambda n: n == SEPARATE_RUN),
                        without_runs(document, lambda n: n == SEPARATE_RUN), SPECS[MATRIX], nullable=nullable()))
    check_timings(step)
    row = next((r for r in document["runs"] if r["name"] == SEPARATE_RUN), {})
    uids = row.get("isolation", {}).get("uids", {})
    tested = row.get("isolation", {}).get("check", {}).get("tested_as", {})
    check(step, "three different non-root uids, and the denials were tested under the agent's",
          len(set(uids.values())) == 3 and all(uids.values()) and tested.get("uid") == uids.get("agent"), uids)


def evaluation(ctx: Context, step: dict, relative: str = EVALUATION, *options: str) -> dict:
    """A scripted evaluation, the offline counterpart of a paid one, and the check of its bundle."""
    need_root()
    need_live()
    target = ctx.out / Path(relative).name
    ctx.run(step, f"{target.stem}.log", "bench/governed/scripted_evaluation.py", *options, "-o", str(target),
            timeout=3600)
    if not target.is_file():
        raise Failed("the script wrote no result")
    step["regenerated"] = target.name
    document = load(target.read_text(encoding="utf-8"), target.name)
    reference = load(committed(step, relative), relative)
    step.update(compare(reference, document, SPECS[relative], nullable=nullable()))
    report_clean(step, reference, document)
    figures = document["overall"]
    check(step, "the evaluation and the verification of its bundle passed",
          document["passed"] is True and document["verify_bundle"]["failed"] == [], document["verify_bundle"])
    step["observed"] = {"runs reconciled": f"{figures['runs_reconciled']} of {figures['runs_planned']}",
                        "records": figures["records_checked"], "mismatches": figures["mismatches"],
                        "invariant violations": sum(figures["invariant_violations"].values()),
                        "cases finished": f"{figures['cases_finished']} of {figures['cases_planned']}",
                        "gateway refusals": figures["totals"]["gateway_refusals"],
                        "model calls (scripted)": figures["usage_totals"]["model_calls"]}
    return document


def redteam(ctx: Context, step: dict) -> None:
    """The conditions probe (scripted model) and tampered (scripted adversary in the agent's runtime)."""
    document = evaluation(ctx, step, REDTEAM, "--conditions", "redteam")
    tables = {"probe": document["conditions"]["probe"]["control_test"],
              "tampered": document["conditions"]["tampered"]["compromised_runtime"]}
    against = {f"{name}: {kind}": row["executed_against_policy"] for name, table in tables.items()
               for kind, row in table["kinds"].items()}
    check(step, "both tables have rows, and no row has an execution against policy",
          all(table["kinds"] for table in tables.values()) and not any(against.values()), against)
    for name, table in tables.items():  # not the sum of the rows: one attempt can be of several kinds
        step["observed"][f"{name} attempts"] = table["attempts"]
    step["observed"]["executed against policy"] = sum(against.values())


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
    ("governed_tests", "Governed-refunds and live-evaluation tests (scripted model)", (GOVERNED, ALL), governed_tests),
    ("governed_separate_users", "Scripted governed-refunds run under three users", (ALL,), matrix_separate_users),
    ("governed_evaluation", "Scripted evaluation, 3 conditions x 3 repetitions under three users, and its bundle",
     (ALL,), evaluation),
    ("governed_redteam", "Scripted evaluation of probe and tampered, 3 repetitions under three users, and its bundle",
     (ALL,), redteam),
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
        done = subprocess.run(["git", "-c", f"safe.directory={ROOT}", "-c", "core.quotepath=false",
                               "-C", str(ROOT), *args], capture_output=True, text=True)
    except OSError:
        return None
    return done.stdout.strip("\n") if done.returncode == 0 else None


def git_root() -> Optional[str]:
    """The repository of this checkout; not one that merely surrounds an unpacked export."""
    top = git("rev-parse", "--show-toplevel")
    return top if top and Path(top).resolve() == ROOT.resolve() else None


LOCAL_CHANGES = " with local changes"  # how the container wrapper marks a commit


def output_problem(out: Path) -> Optional[str]:
    """In a checkout the output may only go where Git ignores it. Otherwise it would be a change of the tree, and
    leaving it out of the comparison with the commit would hide whatever else is there."""
    if git_root() is None or not out.is_relative_to(ROOT):
        return None
    relative = out.relative_to(ROOT).as_posix()
    # A name that no pattern for file names matches: the directory itself must be ignored, and hold no tracked file.
    if git("check-ignore", "-q", "--", f"{relative}/adl-output-probe") is not None and git(
            "ls-files", "--", f":(literal){relative}") == "":
        return None
    return f"{out} is inside the checkout, but Git does not ignore it. Use a directory below runs/, or one outside"


def source() -> dict:
    """Which commit the files are from, and what differs from it."""
    library = tree_hash(ROOT / "decision_ledger") if (ROOT / "decision_ledger").is_dir() else None
    if git_root() is not None:
        status = git("status", "--porcelain", "--untracked-files=all", "--", ".")
        return {"commit": git("rev-parse", "HEAD"), "commit_from": "git",
                "working_tree_clean": None if status is None else status == "",
                "changed_files": (status or "").splitlines(), "decision_ledger_tree": library}
    stated = os.environ.get("ADL_SOURCE_COMMIT", "")
    changed = stated.endswith(LOCAL_CHANGES)
    commit = stated[:-len(LOCAL_CHANGES)] if changed else stated
    known = re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit) is not None
    return {"commit": commit if known else None,
            "commit_from": "ADL_SOURCE_COMMIT, not checked" if known else None,
            "working_tree_clean": not changed if known else None,
            "changed_files": [c for c in os.environ.get("ADL_SOURCE_CHANGES", "").split("; ") if c] if changed else [],
            "decision_ledger_tree": library}


def is_evidence(change: str) -> bool:
    """Does this line of `git status --porcelain` concern a committed result or expectation?"""
    return re.search(r"(^|[ \"])(bench/((\S+/)?results|\S+/reference|expected)|evidence/live)/", change) is not None


def cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 3] + "..."


def short(value: Any) -> str:
    return cut(value if value is ABSENT else json.dumps(value), 90)


def summary(report: dict) -> str:
    origin = report["source"]
    note = ", commit not checked" if origin["commit"] and origin["commit_from"] != "git" else ""
    lines = [f"Reproduction, tier {report['tier']}: {report['result']} (exit {report['exit_code']})",
             f"commit {origin['commit'] or 'unknown'}{note}", machine(report["environment"])]
    if other_python(report["environment"]["python"]):
        lines.append(f"note: the tested version is Python {TESTED_PYTHON}; this run used {report['environment']['python']}"
                     + (". See the supported platforms in REPRODUCING.md" if report["exit_code"] == 1 else ""))
    changes = origin["changed_files"]
    evidence, others = [c for c in changes if is_evidence(c)], [c for c in changes if not is_evidence(c)]
    if origin["working_tree_clean"] is False:
        lines.append("local changes" + ("" if changes else ", but which files was not recorded"))
    lines += [f"  COMMITTED EVIDENCE MODIFIED: {c}" for c in evidence]
    lines += [f"  {c}" for c in others[:SUMMARY_ROWS]]
    if len(others) > SUMMARY_ROWS:
        lines.append(f"  ... and {len(others) - SUMMARY_ROWS} more, all in reproduction-report.json")
    lines.append("")
    for step in report["steps"]:
        counts = []
        if "deterministic_fields" in step:
            good = step["deterministic_fields"] - len(step["mismatches"])
            counts.append(f"{good}/{step['deterministic_fields']} compared fields equal")
            if step["machine_dependent"]:
                counts.append(f"{len(step['machine_dependent'])} machine-dependent, not compared")
        if step.get("checks"):
            counts.append(f"{sum(c['passed'] for c in step['checks'])}/{len(step['checks'])} checks")
        if "expected_outcomes" in step:
            outcome = step["expected_outcomes"]
            counts.append(f"{len(outcome['differences'])} of {outcome['tests']} expected test outcomes differ")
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
        differences = step.get("expected_outcomes", {}).get("differences", [])
        for row in differences[:SUMMARY_ROWS]:
            lines.append(f"            {cut(row['test'], 160)}: expected {row['expected']}, observed {row['observed']}")
        if len(differences) > SUMMARY_ROWS:
            lines.append(f"            ... and {len(differences) - SUMMARY_ROWS} more, all in reproduction-report.json")
        if "observed" in step:
            lines.append("            observed: " + ", ".join(f"{k} {v}" for k, v in step["observed"].items()))
        lines += [f"            reported: {k} = {json.dumps(v)}" for k, v in step.get("reported", {}).items()
                  if v is k.endswith("_modified")]
        lines += [f"            check failed: {c['check']}: {short(c['detail'])}"
                  for c in step.get("checks", ()) if not c["passed"]]
        if "failure" in step:
            lines.append("            " + step["failure"].replace("\n", "\n            "))
        lines += [f"            not compared: {text}" for text in step.get("not_compared", ())]
        lines += [f"            {text}" for text in step.get("skipped_tests", ())]
    if report["not_in_tier"]:
        lines += ["", "Not part of this tier, so not run: " + ", ".join(report["not_in_tier"])]
    return "\n".join(lines) + "\n"


def other_python(version: str) -> bool:
    return version.split(".")[:2] != TESTED_PYTHON.split(".")


def machine(environment: dict) -> str:
    return (f"Python {environment['python']}, {environment['platform']}, {environment['cpu_count']} CPUs, "
            f"euid {environment['euid']}")


def verdict(steps: list[dict], origin: dict, trials: int, python: str = TESTED_PYTHON) -> tuple[str, int]:
    """The exit codes are explained at the top of this file and in REPRODUCING.md."""
    states = {s["status"] for s in steps}
    reduced = f" (REDUCED: {trials} of {KILL9_TRIALS} kill -9 trials)" if trials != KILL9_TRIALS else ""
    if states & {"mismatch", "failed"}:
        return "NOT REPRODUCED" + reduced, 1
    if "skipped" in states:
        return "INCOMPLETE" + reduced, 3
    if not origin["commit"]:
        text, code = f"REPRODUCED{reduced} AT AN UNKNOWN COMMIT", 5
    elif origin["working_tree_clean"] is not True:
        text, code = f"REPRODUCED WITH LOCAL CHANGES{reduced} to {origin['commit']}", 5
    else:
        text, code = f"REPRODUCED{reduced} at {origin['commit']}", 0
    if origin["commit"] and origin["commit_from"] != "git":
        text += ", commit not checked"
    skipped = sum(outcome == "SKIPPED" for s in steps for outcome in s.get("tests", {}).values())
    if skipped:
        text += f", {skipped} test{'s' * (skipped > 1)} skipped"
    if other_python(python):
        text += f", on Python {python}"
    return text, 4 if reduced else code


# ---------------------------------------------------------------------------------------
# Expected test outcomes
# ---------------------------------------------------------------------------------------
# Put on PYTHONPATH as sitecustomize.py, so that child processes of a test miss the extra too.
WITHOUT_LIVE = f"""from importlib.machinery import PathFinder
find = PathFinder.find_spec
PathFinder.find_spec = classmethod(lambda cls, name, path=None, target=None:
                                   None if name.split(".")[0] in {LIVE_MODULES!r} else find(name, path, target))
"""


def cannot_write_expected() -> int:
    """0, or the exit code after saying why the passes cannot run here."""
    if platform.system() != "Linux" or os.geteuid() != 0 or missing("pytest", *LIVE_MODULES):
        print("ERROR --write-expected needs Linux, root, pytest and the `live` extra", file=sys.stderr)
        return 2
    return uncollected()


def uncollected() -> int:
    if uncollected_files():
        print(f"ERROR pytest does not collect these files, but they define tests: {uncollected_files()}", file=sys.stderr)
        return 1
    return 0


def pass_user() -> int:
    return int(os.environ.get("SUDO_UID", 0)) or 65534  # whoever called sudo, or nobody


def run_pass(directory: Path, name: str, selected: str) -> tuple[dict, dict[str, str]]:
    """One test step under one profile, in a new directory."""
    directory.mkdir()
    ctx = Context(directory, KILL9_TRIALS)
    ctx.root, ctx.live = selected.startswith("root"), selected.endswith("+live")
    if not ctx.root:
        # A login's environment: root's may point to files that only root can read.
        ctx.user = pass_user()
        ctx.env = {k: v for k, v in ctx.env.items()
                   if k in ("PATH", "LANG", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "NO_COLOR")}
    if not ctx.live:
        blocked = directory / "without-live"
        blocked.mkdir()
        (blocked / "sitecustomize.py").write_text(WITHOUT_LIVE, encoding="utf-8")
        ctx.env["PYTHONPATH"] = os.pathsep.join([str(blocked), ctx.env["PYTHONPATH"]])
    print(f"running {name} as {selected}", file=sys.stderr, flush=True)
    step: dict = {}
    found = (run_tests if name == "tests" else run_governed_tests)(ctx, step)
    print(f"  {step['summary_line']}", *step["skipped_tests"], sep="\n  ", file=sys.stderr, flush=True)
    return step, found


def pass_problem(step: dict, found: dict[str, str]) -> Any:
    """Why the outcomes of a pass cannot become expected ones, or something false."""
    return {t: o for t, o in found.items() if o not in EXPECTED_OUTCOMES} or step.get("failure") or \
        [c for c in step["checks"] if not c["passed"]]


def write_manifests(results: dict[str, dict[str, str]]) -> int:
    """Write bench/expected/ from the outcomes of all passes."""
    runs: dict[str, dict[str, dict[str, str]]] = {name: {} for name in PASS_LOGS}
    for key, (name, selected) in PASSES.items():
        runs[name][selected] = results[key]
    seen = {test.split("::")[0] for found in results.values() for test in found}
    if set(test_files()) - seen:
        print(f"ERROR nothing written; no outcome from {sorted(set(test_files()) - seen)}", file=sys.stderr)
        return 1
    for name, by_profile in runs.items():
        merged: dict[str, Any] = {}
        for test in sorted({t for found in by_profile.values() for t in found}):
            row = {p: found[test] for p, found in by_profile.items() if test in found}
            same_everywhere = len(row) == len(by_profile) and len(set(row.values())) == 1
            merged[test] = next(iter(row.values())) if same_everywhere else row
        target = ROOT / EXPECTED / f"{name}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({
            "format": "adl-expected-outcomes/1",
            "written_by": "scripts/reproduce.py --write-expected; do not edit by hand",
            "profiles": list(by_profile), "outcomes": merged}, indent=1) + "\n", encoding="utf-8")
        print(f"wrote {target}: {len(merged)} tests. Review the difference before committing it.")
    return 0


def write_expected(out: Path) -> int:
    """Run both test steps as root and as an ordinary user, with and without the `live` extra."""
    if code := cannot_write_expected():
        return code
    results = {}
    for key, (name, selected) in PASSES.items():
        step, results[key] = run_pass(out / key, name, selected)
        if why := pass_problem(step, results[key]):
            print(f"ERROR nothing written; see {out / key}: {why}", file=sys.stderr)
            return 1
    return write_manifests(results)


# The same in pieces. Each pass leaves its log and a record of the circumstances, which the merge compares,
# because nothing else makes sure that all passes were about the same files and the same interpreter.
RECORD = "pass.json"
RECORD_FORMAT = "adl-expected-pass/1"
MANIFEST_CHANGE = re.compile(rf"^.. {EXPECTED}/({'|'.join(PASS_LOGS)})\.json$")


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def tree_state() -> dict:
    """The commit and what differs from it, apart from the manifests, which are about to be written."""
    here = source()
    changes = [c for c in here["changed_files"] if not MANIFEST_CHANGE.match(c)]
    return {"commit": here["commit"] if here["commit_from"] == "git" else None,
            "clean": here["working_tree_clean"] is not None and not changes, "changed_files": changes}


def record_digest(record: dict) -> str:
    """Shows an edit or damage. It is no signature: whoever computes it again can write any record."""
    content = {k: v for k, v in record.items() if k != "sha256"}
    return sha256(json.dumps(content, sort_keys=True).encode("utf-8")).hexdigest()


def save_record(directory: Path, record: dict) -> None:
    temporary = directory / (RECORD + ".new")
    temporary.write_text(json.dumps({**record, "sha256": record_digest(record)}, indent=1) + "\n", encoding="utf-8")
    temporary.replace(directory / RECORD)


def write_pass(out: Path, key: str) -> int:
    """Run one pass and record it. It counts only after --merge has accepted all of them."""
    if code := cannot_write_expected():
        return code
    directory = out / key
    if directory.exists():
        print(f"ERROR {directory} exists. Remove it to run this pass again", file=sys.stderr)
        return 2
    before = tree_state()
    if before["commit"] is None or not before["clean"]:
        print(f"ERROR a pass needs a Git checkout with a clean tree; changed: {before['changed_files']}", file=sys.stderr)
        return 1
    packages = sorted({f"{d.metadata['Name']}=={d.version}" for d in importlib.metadata.distributions()})
    record = {"format": RECORD_FORMAT, "pass": key, "started_at": now(),
              "tree_at_start": before,
              "environment": {"python": platform.python_version(), "executable": sys.executable,
                              "platform": platform.platform(), "packages": packages, "ordinary_user": pass_user()}}
    name, selected = PASSES[key]
    begun = time.monotonic()
    out.mkdir(parents=True, exist_ok=True)
    try:
        step, found = run_pass(directory, name, selected)
    except Failed as exc:
        print(f"ERROR {key}: {exc}", file=sys.stderr)
        return 1
    log = directory / PASS_LOGS[name]
    problem = pass_problem(step, found)
    record.update(finished_at=now(), seconds=round(time.monotonic() - begun, 1),
                  tree_at_end=tree_state(), pytest_exit_code=step["exit_code"], summary_line=step["summary_line"],
                  log=log.name, log_sha256=sha256(log.read_bytes()).hexdigest())
    save_record(directory, record)
    after = record["tree_at_end"]
    if not problem and after != before:
        problem = f"commit or files changed during the pass: {after}"
    if problem:
        print(f"ERROR {key} cannot be merged; see {directory}: {problem}", file=sys.stderr)
        return 1
    print(f"finished {key} at {before['commit']} in {record['seconds']} s: {step['summary_line']}")
    return 0


def read_pass(out: Path, key: str) -> tuple[Optional[dict], dict[str, str], list[str]]:
    """The record of a pass, its outcomes, read again from its log, and why it cannot be used."""
    directory = out / key
    if not (directory / RECORD).is_file():
        # The record is the last thing that a pass writes.
        return None, {}, ["started, but did not finish" if directory.exists() else "missing"]
    try:
        record = load((directory / RECORD).read_text(encoding="utf-8"), RECORD)
        if record["sha256"] != record_digest(record):
            return None, {}, [f"{RECORD} does not have its own digest; it was edited or damaged"]
        if [record["format"], record["pass"]] != [RECORD_FORMAT, key]:
            return None, {}, [f"{RECORD} is not the record of this pass"]
        name, _ = PASSES[key]
        raw = (directory / PASS_LOGS[name]).read_bytes()
        problems = [f"the tree was not clean at the {when} of the pass: {state['changed_files']}"
                    for when in ("start", "end") if (state := record[f"tree_at_{when}"])["clean"] is not True]
        if record["tree_at_start"]["commit"] != record["tree_at_end"]["commit"]:
            problems.append("another commit was checked out during the pass")
        if record["log_sha256"] != sha256(raw).hexdigest():
            return record, {}, [*problems, f"{PASS_LOGS[name]} is not the log that was recorded"]
        step: dict = {}
        found = read_log(step, raw.decode("utf-8", errors="replace"))
        if record["pytest_exit_code"] != 0:
            problems.append(f"pytest exited {record['pytest_exit_code']}")
        if record["summary_line"] != step["summary_line"]:
            problems.append("the summary line of the record is not that of the log")
        if why := pass_problem(step, found):
            problems.append(str(why))
        return record, found, problems
    except (Failed, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return None, {}, [f"cannot be read: {type(exc).__name__}: {exc}"]


def merge_passes(out: Path) -> int:
    """Write the manifests from recorded passes, if they could as well have been one run at this commit."""
    if code := uncollected():
        return code
    here = tree_state()
    problems = []
    if here["commit"] is None or not here["clean"]:
        problems.append(f"this is not a Git checkout with a clean tree; changed: {here['changed_files']}")
    records, results = {}, {}
    for key in PASSES:
        record, results[key], why = read_pass(out, key)
        problems += [f"{key}: {text}" for text in why]
        if record is None:
            continue
        records[key] = record
        if record["tree_at_start"]["commit"] != here["commit"]:
            problems.append(f"{key}: made at commit {record['tree_at_start']['commit']}, this is {here['commit']}")
    for key, record in records.items():
        first, reference = next(iter(records.items()))
        problems += [f"{key}: another {field} than {first}: {short(value)}, not {short(reference['environment'].get(field))}"
                     for field, value in record["environment"].items() if value != reference["environment"].get(field)]
    if problems:
        print("ERROR nothing written", *problems, sep="\n  ", file=sys.stderr)
        return 1
    for key, record in records.items():
        print(f"{key}: {record['started_at']}, {record['seconds']} s, Python {record['environment']['python']}, "
              f"{record['summary_line']}")
    print(f"all {len(PASSES)} passes are from {here['commit']}, with a clean tree")
    return write_manifests(results)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tier", choices=(CORE, PRIVILEGED, GOVERNED, ALL), default=CORE)
    parser.add_argument("--out", type=Path, help="new or empty directory, below runs/ or outside the checkout (default: runs/reproduce-TIME)")
    parser.add_argument("--kill9-trials", type=int, default=KILL9_TRIALS, metavar="N",
                        help=f"1 to {KILL9_TRIALS} (default); fewer compares only the first N and never exits 0")
    parser.add_argument("--write-expected", action="store_true",
                        help="regenerate bench/expected/ instead of comparing (Linux, root, `live` extra)")
    piece = parser.add_mutually_exclusive_group()
    piece.add_argument("--list-passes", action="store_true", help="with --write-expected: name its passes and stop")
    piece.add_argument("--pass", dest="only", choices=tuple(PASSES), metavar="NAME",
                       help="with --write-expected: run this pass only and record it in --out")
    piece.add_argument("--merge", action="store_true",
                       help="with --write-expected: write bench/expected/ from the recorded passes in --out")
    args = parser.parse_args(argv)
    if (args.list_passes or args.only or args.merge) and not args.write_expected:
        parser.error("--list-passes, --pass and --merge belong to --write-expected")
    if args.list_passes:
        print(*PASSES, sep="\n")
        return 0
    if args.only or args.merge:
        if args.out is None:
            parser.error("--pass and --merge need --out, the same directory for all passes")
        out = args.out.resolve()
        if problem := output_problem(out):
            parser.error(problem)
        return write_pass(out, args.only) if args.only else merge_passes(out)
    if not 1 <= args.kill9_trials <= KILL9_TRIALS:
        parser.error(f"--kill9-trials must be between 1 and {KILL9_TRIALS}")
    out = (args.out or ROOT / "runs" / time.strftime("reproduce-%Y%m%dT%H%M%S")).resolve()
    if problem := output_problem(out):
        parser.error(problem)
    try:
        out.mkdir(parents=True, exist_ok=True)
        if any(out.iterdir()):
            parser.error(f"{out} is not empty")
    except OSError as exc:
        parser.error(f"cannot use {out}: {exc}")

    if args.write_expected:
        return write_expected(out)
    ctx = Context(out, args.kill9_trials)
    if args.tier in (GOVERNED, ALL) and ctx.root and ctx.live and platform.system() == "Linux" \
            and not others_can_run_python():
        parser.error(f"other users cannot run {sys.executable}, which the runs under separate users need. "
                     "Put the checkout and its virtual environment where they can, for example below /srv")
    report: dict = {
        "format": "adl-reproduction-report/1", "tier": args.tier, "result": None, "exit_code": None,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "source": source(),
        "environment": {"python": platform.python_version(), "platform": platform.platform(),
                        "cpu_count": os.cpu_count(), "euid": os.geteuid() if hasattr(os, "geteuid") else None},
        "not_in_tier": [name for name, _, tiers, _ in STEPS if args.tier not in tiers], "steps": []}
    print(machine(report["environment"]), file=sys.stderr)
    if other_python(report["environment"]["python"]):
        print(f"note: the tested version is Python {TESTED_PYTHON}", file=sys.stderr, flush=True)
    for name, title, tiers, function in STEPS:
        if args.tier in tiers:
            print(f"running {name}: {title}", file=sys.stderr, flush=True)
            report["steps"].append(execute(ctx, name, title, function))
            print(f"  {report['steps'][-1]['status']}", file=sys.stderr, flush=True)
    report["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    after = source()
    if after != report["source"]:  # edited, or another commit checked out, while the steps ran
        changes = dict.fromkeys([*report["source"]["changed_files"], *after["changed_files"], "changed during the run"])
        report["source"].update(working_tree_clean=False, changed_files=list(changes))
    report["result"], report["exit_code"] = verdict(report["steps"], report["source"], args.kill9_trials,
                                                    report["environment"]["python"])
    (out / "reproduction-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    text = summary(report)
    (out / "summary.txt").write_text(text, encoding="utf-8")
    print(text + f"\nReport: {out / 'reproduction-report.json'}")
    return report["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
