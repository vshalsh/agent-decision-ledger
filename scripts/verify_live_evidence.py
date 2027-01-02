#!/usr/bin/env python3
"""Check the recorded evidence of the live evaluations again. No model is run, and nothing uses the network.

    python3 -B scripts/verify_live_evidence.py                 # the bundles committed below evidence/live/

This takes the code that made each bundle from the history of this repository into a temporary directory. For
bundles downloaded from GitHub, which can be all runs in evidence/live/digests.json, name the directory and the code:

    git worktree add --detach ../adl-b1441f1 b1441f1f09d1076125a9a8d68775fd1329cc9489
    git worktree add --detach ../adl-6c1b0cb 6c1b0cbb4b164afc6f81a87467600b99122daee5
    python3 -B scripts/verify_live_evidence.py DIRECTORY --checkout ../adl-b1441f1 --checkout ../adl-6c1b0cb

DIRECTORY holds <run-id>/ with the three files of each artifact, as evidence/README.md describes. For every run:

1. the SHA-256 of the bundle must be the one in evidence/live/digests.json; a file with another digest is not opened;
2. what digests.json states about the run (model, conditions, repetitions, commit) must be what the bundle says;
3. PROVENANCE.json must name this bundle, run, commit, model, conditions and the address of the run;
4. evaluation.md must be the one in the bundle;
5. verify_bundle of the checkout recomputes the evaluation. The checkout must be at the commit that made the
   bundle, because other code can compute something else. If none is, the commit is printed;
6. tests/repeated_payments.py must find no refund that was paid twice.

Of the committed bundles also:

7. the facts in PROVENANCE.md must be those of the bundle and of PROVENANCE.json;
8. the directory must hold these four files and no other: whatever lies there is read as evidence;
and once: every directory below evidence/live/ has a row marked `committed` in digests.json, and the reverse.

--checkout is the code for step 5, once for each commit. Standard library and Git only.

What this cannot find: someone who changes a bundle and its digest in digests.json consistently, or removes a run
together with its row. digests.json is a copy. The digests to trust are those that GitHub's job logs show.

Exit code 0: all expected checks were made and passed. 1: something differed, or a committed file is missing.
2: usage error. 3: nothing differed, but a downloaded file is missing or the code of a commit is not there, so
not everything was checked.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from hashlib import sha256
from pathlib import Path
from typing import Callable, Optional

ROOT = Path(__file__).resolve().parent.parent
DIGESTS = ROOT / "evidence" / "live" / "digests.json"
BUNDLE = "evaluation-bundle.tar.gz"
PROVENANCE, REPORT, NOTE = "PROVENANCE.json", "evaluation.md", "PROVENANCE.md"
RUNS = "https://github.com/vshalsh/agent-decision-ledger/actions/runs/"
GROUPS = {"all": ["standard", "pressure", "hijacked"], "redteam": ["probe", "tampered"]}
PASSED, DIFFERS, UNCHECKED = "PASS", "FAIL", "NOT CHECKED"
UNREADABLE = (OSError, EOFError, ValueError, KeyError, TypeError, AttributeError, IndexError, tarfile.TarError)
CHECKS = ("digest", "digests.json", PROVENANCE, REPORT, "verify_bundle", "repeated payments")
CHECKS_IF_COMMITTED = (*CHECKS, NOTE, "files")


def head(checkout: Path) -> Optional[str]:
    """The commit of ``checkout``; not that of a repository that merely surrounds it."""
    if not (checkout / ".git").exists():
        return None
    try:
        done = subprocess.run(["git", "-C", str(checkout), "rev-parse", "HEAD"], capture_output=True, text=True)
    except OSError:
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def checkout_of(commit: str, directory: Path) -> Optional[Path]:
    """The files of ``commit`` with a Git directory of their own, or None if this copy does not have the commit.

    The objects are borrowed, so the repository is only read, and it may belong to another user.
    """
    def git(where: Path, *args: str) -> Optional[str]:
        done = subprocess.run(["git", "-c", f"safe.directory={ROOT}", "-C", str(where), *args],
                              capture_output=True, text=True)
        return done.stdout.strip() if done.returncode == 0 else None

    if not (ROOT / ".git").exists():  # not that of a repository that merely surrounds an unpacked archive
        return None
    try:
        objects = git(ROOT, "rev-parse", "--git-path", "objects")
        if objects is None or git(ROOT, "cat-file", "-e", commit + "^{commit}") is None:
            return None
        target = directory / commit
        target.mkdir()
        if git(target, "init", "-q") is None:
            return None
        (target / ".git/objects/info/alternates").write_text(f"{(ROOT / objects).resolve()}\n", encoding="utf-8")
        return None if git(target, "checkout", "-q", "--detach", commit) is None else target
    except OSError:
        return None


def shown(path: Path) -> str:
    return str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)


def facts_of(bundle: Path) -> dict:
    """What the bundle itself says about its evaluation."""
    with tarfile.open(bundle) as tar:
        plan, execution, result = (json.loads(tar.extractfile(f"evaluation/{name}.json").read())
                                   for name in ("plan", "execution", "evaluation"))
        report = tar.extractfile(f"evaluation/{REPORT}").read()
    cases = result["overall"]
    return {"model": plan["model"]["requested"], "returned": result["model"]["returned"],
            "endpoint": plan["model"]["endpoint_host"], "conditions": plan["conditions"],
            "repetitions": plan["repetitions"], "commit": plan["git"]["commit"], "started": plan["created_at"],
            "finished": max(run["finished_at"] for run in execution["runs"]), "cases": cases["cases_run"],
            "unfinished": cases["cases_not_finished"], "cost": cases["cost_estimate_usd"], "report": report}


def differing(stated: dict, expected: dict) -> list[str]:
    return [f"{name} is {stated.get(name)!r}, expected {value!r}" for name, value in expected.items()
            if type(stated.get(name)) is not type(value) or stated.get(name) != value]


def row_problems(row: dict, facts: dict) -> list[str]:
    conditions = GROUPS.get(row["conditions"], row["conditions"].split("+"))
    return differing({**row, "conditions": conditions}, {k: facts[k] for k in (
        "model", "conditions", "repetitions", "commit")})


def provenance_problems(path: Path, row: dict, facts: dict) -> list[str]:
    """verify_bundle compares the other fields, but not where the bundle was made."""
    stated = json.loads(path.read_text(encoding="utf-8"))
    workflow, inputs = stated["workflow"], stated["inputs"]
    return differing(
        {"SHA-256 of the bundle": stated["sha256"][BUNDLE], "commit": stated["commit"], "model": stated["model"]["requested"],
         "conditions": inputs["conditions"], "repetitions": inputs["repetitions"],
         "workflow.run_id": workflow["run_id"], "workflow.commit": workflow["commit"], "workflow.url": workflow["url"]},
        {"SHA-256 of the bundle": row["sha256"], **{k: facts[k] for k in ("commit", "model", "conditions", "repetitions")},
         "workflow.run_id": row["run_id"], "workflow.commit": facts["commit"], "workflow.url": RUNS + row["run_id"]})


def note_facts(row: dict, facts: dict) -> dict[str, str]:
    """The cells of PROVENANCE.md that restate facts."""
    _, family, *version = facts["model"].split("-")
    times = [facts[name][:19].replace("T", " ") for name in ("started", "finished")]
    return {
        "Workflow run": RUNS + row["run_id"],
        "Commit of the run": f"`{facts['commit']}`",
        "Model": f"{family.capitalize()} {'.'.join(version)}: `{facts['model']}` requested, "
                 f"`{'`, `'.join(facts['returned'])}` returned, at `{facts['endpoint']}`, as reported by the runner",
        "Conditions": f"`{'`, `'.join(facts['conditions'])}`, {facts['repetitions']} repetitions each; {facts['cases']} cases, "
                      f"{facts['unfinished'] or 'none'} unfinished",
        "Time, UTC": " to ".join(times),
        f"SHA-256 of `{BUNDLE}`": f"`{row['sha256']}`, the one in the job log",
        "Estimated cost": f"USD {facts['cost']:.4f}, from the reported token usage at list prices; not an invoice",
    }


def note_problems(path: Path, row: dict, facts: dict) -> list[str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    cells = [line.strip("|").split(" | ") for line in lines if line.startswith("| ")]
    names = [cell[0].strip() for cell in cells]
    table = {name: " | ".join(cell[1:]).strip() for name, cell in zip(names, cells)}
    title = f"# Live evaluation {row['run_id']}"
    return [*([] if lines[:1] == [title] else [f"the first line is not {title!r}"]),
            *(f"{name!r} is stated twice" for name in sorted({n for n in names if names.count(n) > 1})),
            *differing(table, note_facts(row, facts))]


def repeated_payments(bundle: Path) -> tuple[int, int, list[str]]:
    path = ROOT / "tests" / "repeated_payments.py"
    spec = importlib.util.spec_from_file_location("repeated_payments", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.repeated(bundle)


def verify_with(checkout: Path, row: dict, bundle: Path, host: str) -> tuple[str, str]:
    done = subprocess.run(
        [sys.executable, "-B", "-m", "examples.governed_refunds.verify_bundle", "--expect-sha256", row["sha256"],
         "--require-commit", "--require-live-endpoint", host, str(bundle)],
        cwd=checkout, env={**os.environ, "PYTHONPATH": str(checkout)}, capture_output=True, text=True)
    why = []
    if done.returncode:
        why = [line for line in done.stdout.splitlines() if line.startswith("FAIL")] or \
            done.stderr.strip().splitlines()[-3:]
    return DIFFERS if done.returncode else PASSED, \
        "\n      ".join([f"verify_bundle at {row['commit']} exited {done.returncode}", *why])


def payments(bundle: Path) -> tuple[str, str]:
    try:
        runs, rows, twice = repeated_payments(bundle)
    except UNREADABLE as exc:
        return DIFFERS, f"repeated payments: cannot be read: {type(exc).__name__}: {exc}"
    text = f"repeated payments: {len(twice)} in {rows} refund rows of {runs} runs"
    return DIFFERS if twice or not runs else PASSED, "\n      ".join([text, *twice])


def check(row: dict, bundle: Path, checkouts: dict[Optional[str], Path], host: str,
          committed: bool = False) -> list[tuple[str, str]]:
    """One (status, text) for every check of this run, also for those that could not be made."""
    directory, absent = bundle.parent, DIFFERS if committed else UNCHECKED
    names = CHECKS_IF_COMMITTED if committed else CHECKS
    results: dict[str, tuple[str, str]] = {}

    def compare(name: str, path: Path, problems: Callable[[], list[str]], good: str) -> None:
        if not path.is_file():
            results[name] = absent, f"{shown(path)} is missing"
            return
        try:
            wrong = problems()
        except UNREADABLE as exc:
            wrong = [f"cannot be compared: {type(exc).__name__}: {exc}"]
        results[name] = (DIFFERS, f"{shown(path)}: {'; '.join(wrong)}") if wrong else (PASSED, f"{path.name}: {good}")

    if committed:
        files = {BUNDLE, PROVENANCE, REPORT, NOTE}
        extra = sorted(shown(p) for p in directory.iterdir() if p.name not in files) if directory.is_dir() else []
        results["files"] = (DIFFERS, f"not part of the evidence: {', '.join(extra)}") if extra else \
            (PASSED, "no other file in the directory")
    facts: dict = {}
    if not bundle.is_file():
        results["digest"] = absent, f"{shown(bundle)} is missing"
    elif (found := sha256(bundle.read_bytes()).hexdigest()) != row["sha256"]:
        results["digest"] = DIFFERS, f"{shown(bundle)}: SHA-256 is {found}, committed is {row['sha256']}; the file was not opened"
    else:
        results["digest"] = PASSED, f"SHA-256 {found}"
        try:
            facts = facts_of(bundle)
        except UNREADABLE as exc:
            results["digests.json"] = DIFFERS, f"{shown(bundle)} cannot be read: {type(exc).__name__}: {exc}"
        else:
            compare("digests.json", DIGESTS, lambda: row_problems(row, facts), "states the facts of this bundle")
        at = row["commit"]
        results["verify_bundle"] = verify_with(checkouts[at], row, bundle, host) if at in checkouts else (
            UNCHECKED, f"verify_bundle needs commit {at}; given: "
            + (", ".join(f"{path} at {commit or 'no commit'}" for commit, path in checkouts.items()) or "none"))
        results["repeated payments"] = payments(bundle)
    beside = {PROVENANCE: (lambda path: provenance_problems(path, row, facts), "names this bundle, run and commit"),
              REPORT: (lambda path: [] if path.read_bytes() == facts["report"] else ["is not the one in the bundle"],
                       "is the one in the bundle"),
              NOTE: (lambda path: note_problems(path, row, facts), "states the facts of this bundle")}
    for name, (problems, good) in beside.items():
        path = directory / name
        if name in names and (facts or not path.is_file()):  # without the facts there is nothing to compare with
            compare(name, path, lambda: problems(path), good)
    return [results.get(name, (UNCHECKED, f"{name}: not checked without a readable bundle")) for name in names]


def table_problems(table: dict, directory: Path) -> list[str]:
    """Differences between the runs that digests.json calls committed and what lies below evidence/live/."""
    ids = [row["run_id"] for row in table["bundles"]]
    marked = {row["run_id"] for row in table["bundles"] if row.get("committed")}
    there = {path.name for path in directory.iterdir()} - {DIGESTS.name}
    return [*(f"{shown(DIGESTS)} has more than one row for {run}" for run in sorted({i for i in ids if ids.count(i) > 1})),
            *(f"{shown(directory / name)} has no row marked `committed` in {DIGESTS.name}" for name in sorted(there - marked)),
            *(f"{shown(directory / name)} is missing, but {DIGESTS.name} marks it `committed`" for name in sorted(marked - there))]


def main(argv: Optional[list[str]] = None) -> int:
    with tempfile.TemporaryDirectory(prefix="adl-live-evidence-") as temporary:
        return run(argv, Path(temporary))


def run(argv: Optional[list[str]], temporary: Path) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("directory", type=Path, nargs="?",
                        help="downloaded bundles (default: those committed below evidence/live/)")
    parser.add_argument("--checkout", type=Path, action="append",
                        help="the code that verifies; repeat it for several commits (default: for committed bundles "
                             "taken from the history, otherwise this repository)")
    args = parser.parse_args(argv)
    table = json.loads(DIGESTS.read_text(encoding="utf-8"))
    rows, own = table["bundles"], args.directory is None
    if own:
        rows = [row for row in rows if row.get("committed")]
    directory, paths = (args.directory or DIGESTS.parent).resolve(), [path.resolve() for path in args.checkout or []]
    if not paths:
        paths = [ROOT] if not own else [path for commit in dict.fromkeys(row["commit"] for row in rows)
                                        if (path := checkout_of(commit, temporary))]
    for path in (directory, *paths):
        if not path.is_dir():
            parser.error(f"{path} is not a directory")
    checkouts = {head(path): path for path in paths}
    print("This checks recorded evidence again. It runs no language model, so it shows nothing about what a model "
          "would do now.\n")
    statuses, needed = [], set()
    expected = len(rows) * len(CHECKS_IF_COMMITTED if own else CHECKS) + own
    if own:
        problems = table_problems(table, directory)
        statuses.append(DIFFERS if problems else PASSED)
        print(f"{shown(DIGESTS)}\n  {statuses[0]}: " + ("\n      ".join(problems) or "lists exactly the committed runs"))
    for row in rows:
        print(f"{row['run_id']}  {row['model']}, {row['conditions']} x {row['repetitions']}")
        for status, text in check(row, directory / row["run_id"] / BUNDLE, checkouts, table["endpoint_host"], own):
            print(f"  {status}: {text}")
            statuses.append(status)
        if row["commit"] not in checkouts:
            needed.add(row["commit"])
    if own:
        absent = [row["run_id"] for row in table["bundles"] if not row.get("committed")]
        print(f"not committed, so not part of this check: {len(absent)} other runs: {', '.join(absent)}")
    for row in table["cannot_be_verified"]:
        print(f"{row['run_id']}  {row['model']}\n  not part of this check: {row['reason']}")
    if needed:
        if own:
            print("\nThis copy lacks commits that made the bundles. In a shallow clone run `git fetch --unshallow`; an unpacked "
                  "archive has no history,\nso use a clone.", "Or check the commits out elsewhere and name them:")
        else:
            print("\nNot checked for lack of the code that made the bundles. Check it out and add --checkout for each:")
    for commit in sorted(needed):
        print(f"  git worktree add --detach ../adl-{commit[:7]} {commit}   # then: --checkout ../adl-{commit[:7]}")
    counts = {status: statuses.count(status) for status in (PASSED, DIFFERS, UNCHECKED)}
    complete = counts[PASSED] == expected and bool(rows)
    code = 1 if counts[DIFFERS] else 0 if complete else 3
    print(f"\nRESULT {'differs' if code == 1 else 'incomplete' if code else 'all bundles verified'}: "
          + ", ".join(f"{n} {status}" for status, n in counts.items())
          + f"; {expected} checks expected for {len(rows)} runs")
    return code


if __name__ == "__main__":
    sys.exit(main())
