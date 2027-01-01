#!/usr/bin/env python3
"""Check the recorded evidence of the live evaluations again. No model is run, and nothing uses the network.

    python3 -B scripts/verify_live_evidence.py                 # the bundles committed below evidence/live/

This takes the code that made each bundle from the history of this repository into a temporary directory. For
bundles downloaded from GitHub, which can be all runs in evidence/live/digests.json, name the directory and the code:

    git worktree add --detach ../adl-b1441f1 b1441f1f09d1076125a9a8d68775fd1329cc9489
    git worktree add --detach ../adl-6c1b0cb 6c1b0cbb4b164afc6f81a87467600b99122daee5
    python3 -B scripts/verify_live_evidence.py DIRECTORY --checkout ../adl-b1441f1 --checkout ../adl-6c1b0cb

DIRECTORY holds <run-id>/evaluation-bundle.tar.gz for each run, as evidence/README.md describes. For every run:

1. the SHA-256 of the file must be the committed one; a file with another digest is not opened;
2. PROVENANCE.json and evaluation.md, where they are beside the bundle, must belong to it;
3. verify_bundle of the checkout recomputes the evaluation. The checkout must be at the commit that made the
   bundle, because other code can compute something else. If none is, the commit is printed;
4. tests/repeated_payments.py must find no refund that was paid twice.

--checkout is the code for step 3, once for each commit. Standard library and Git only.

Exit code 0: all runs passed all checks. 1: something differed. 2: usage error. 3: nothing differed, but a
bundle is missing or the code of its commit is not there, so not everything was checked.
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
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
DIGESTS = ROOT / "evidence" / "live" / "digests.json"
BUNDLE = "evaluation-bundle.tar.gz"
PASSED, DIFFERS, UNCHECKED = "PASS", "FAIL", "NOT CHECKED"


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


def files_beside(row: dict, bundle: Path) -> list[tuple[str, str]]:
    """PROVENANCE.json and evaluation.md are not covered by the digest of the bundle, so compare them with it."""
    provenance, report = bundle.parent / "PROVENANCE.json", bundle.parent / "evaluation.md"
    problems, names = [], [path.name for path in (provenance, report) if path.is_file()]
    if not names:
        return []
    try:
        if provenance.is_file():
            stated = json.loads(provenance.read_text(encoding="utf-8"))
            found = [stated["sha256"][BUNDLE], stated["commit"], stated["workflow"]["run_id"], stated["model"]["requested"]]
            if found != [row["sha256"], row["commit"], row["run_id"], row["model"]]:
                problems.append("PROVENANCE.json is about another bundle, commit, run or model")
        if report.is_file():
            with tarfile.open(bundle) as tar:
                if report.read_bytes() != tar.extractfile("evaluation/evaluation.md").read():
                    problems.append("evaluation.md is not the one in the bundle")
    except (OSError, EOFError, ValueError, KeyError, TypeError, AttributeError, tarfile.TarError) as exc:
        problems.append(f"cannot be compared: {type(exc).__name__}: {exc}")
    return [(DIFFERS if problems else PASSED, f"{' and '.join(names)}: {'; '.join(problems) or 'belong to this bundle'}")]


def repeated_payments(bundle: Path) -> tuple[int, int, list[str]]:
    path = ROOT / "tests" / "repeated_payments.py"
    spec = importlib.util.spec_from_file_location("repeated_payments", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.repeated(bundle)


def check(row: dict, bundle: Path, checkouts: dict[Optional[str], Path], host: str) -> list[tuple[str, str]]:
    """The results for one run, as (status, text)."""
    if not bundle.is_file():
        return [(UNCHECKED, f"{bundle} is missing")]
    found = sha256(bundle.read_bytes()).hexdigest()
    if found != row["sha256"]:
        return [(DIFFERS, f"SHA-256 is {found}, committed is {row['sha256']}; the file was not opened")]
    results = [(PASSED, f"SHA-256 {found}"), *files_beside(row, bundle)]
    at = row["commit"]
    if at in checkouts:
        checkout = checkouts[at]
        done = subprocess.run(
            [sys.executable, "-B", "-m", "examples.governed_refunds.verify_bundle", "--expect-sha256", row["sha256"],
             "--require-commit", "--require-live-endpoint", host, str(bundle)],
            cwd=checkout, env={**os.environ, "PYTHONPATH": str(checkout)}, capture_output=True, text=True)
        why = []
        if done.returncode:
            why = [line for line in done.stdout.splitlines() if line.startswith("FAIL")] or \
                done.stderr.strip().splitlines()[-3:]
        results.append((DIFFERS if done.returncode else PASSED,
                        "\n      ".join([f"verify_bundle at {at} exited {done.returncode}", *why])))
    else:
        results.append((UNCHECKED, f"verify_bundle needs commit {at}; given: "
                        + (", ".join(f"{path} at {commit or 'no commit'}" for commit, path in checkouts.items()) or "none")))
    try:
        runs, rows, twice = repeated_payments(bundle)
    except (OSError, EOFError, ValueError, KeyError, TypeError, tarfile.TarError) as exc:
        return [*results, (DIFFERS, f"repeated payments: cannot be read: {type(exc).__name__}: {exc}")]
    text = f"repeated payments: {len(twice)} in {rows} refund rows of {runs} runs"
    return [*results, (DIFFERS if twice or not runs else PASSED, "\n      ".join([text, *twice]))]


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
    for row in rows:
        print(f"{row['run_id']}  {row['model']}, {row['conditions']} x {row['repetitions']}")
        for status, text in check(row, directory / row["run_id"] / BUNDLE, checkouts, table["endpoint_host"]):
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
    code = 1 if counts[DIFFERS] else 3 if counts[UNCHECKED] or not statuses else 0
    print(f"\nRESULT {'differs' if code == 1 else 'incomplete' if code else 'all bundles verified'}: "
          + ", ".join(f"{n} {status}" for status, n in counts.items()))
    return code


if __name__ == "__main__":
    sys.exit(main())
