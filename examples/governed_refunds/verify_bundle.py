"""Check an evaluation bundle, given only the archive and this repository.

    python -m examples.governed_refunds.verify_bundle evaluation-bundle.tar.gz [--expect-sha256 HEX]
        [--require-commit] [--require-live-endpoint HOST] [--provenance FILE]

1. The archive holds exactly the files of its manifest, with these hashes, and nothing else, and
   below runs/ only files that a run writes.
2. The plan follows from this repository: runs, prices, caps, ceilings and limits. The recorded
   model calls keep them, and every recorded stop follows from them.
3. Every run: the ledger's chain verifies, ``reconcile`` finds no mismatch, and the run is the one
   planned at its place.
4. ``evaluation.json`` and ``evaluation.md``, computed again from the runs, equal the shipped ones.
5. A ``PROVENANCE.json`` beside the archive, if there is one, fits it.

The checkout should be at the commit the evaluation was made with; other code can compute
something else. Needs the standard library only. No language model is called.

Exit code 0: everything agrees. 1: a difference, or a check of a run does not hold. 2: the
file cannot be read. Someone who has the bundle also has its keys and can build another
consistent bundle, for example a shorter one. Without ``--expect-sha256``, with a digest from a
source you trust, authenticity is not established.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import subprocess
import sys
import tarfile
import tempfile
import zlib
from pathlib import Path, PurePosixPath
from typing import Any, Optional

from . import aggregate, provenance
from .bundle import MANIFEST, PREFIX, TOP_LEVEL, manifest, tar_bytes
from .run_files import member_problems

ROOT = Path(__file__).resolve().parent.parent.parent
MAX_UNPACKED = 1 << 30


class BadBundle(Exception):
    pass


def unpack(data: bytes) -> dict[str, bytes]:
    """The files of the archive, in memory. Raises BadBundle on anything bundle.py would not write."""
    if data[:4] != b"\x1f\x8b\x08\x00" or data[4:8] != bytes(4):
        raise BadBundle("not a gzip file as bundle.py writes it")
    stream = zlib.decompressobj(wbits=31)
    try:
        tar = stream.decompress(data, MAX_UNPACKED)
    except zlib.error as exc:
        raise BadBundle(f"the archive is damaged: {exc}") from exc
    if not stream.eof or stream.unused_data:
        raise BadBundle("the archive is cut short, too large, or followed by other data")
    files: dict[str, bytes] = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(tar), mode="r:") as archive:
            for member in archive:
                name = member.name.removeprefix(PREFIX)
                parts = PurePosixPath(name).parts
                if (not member.isreg() or not member.name.startswith(PREFIX) or name in files or not parts
                        or name != "/".join(parts) or ".." in parts or parts[0] == "/" or "\\" in name or "\0" in name
                        or not (name in (MANIFEST, *TOP_LEVEL) or parts[0] == aggregate.RUNS and len(parts) > 2)):
                    raise BadBundle(f"unexpected member {member.name!r}")
                files[name] = archive.extractfile(member).read()
    except (tarfile.TarError, ValueError, OSError) as exc:
        raise BadBundle(f"the archive is damaged: {type(exc).__name__}") from exc
    directories = {"/".join(name.split("/")[:n]) for name in files for n in range(1, name.count("/") + 1)}
    if directories & set(files):
        raise BadBundle(f"a member is both a file and a directory: {min(directories & set(files))!r}")
    if tar_bytes(files) != tar:
        raise BadBundle("the archive is not in the form bundle.py writes: order, times, owners, modes or padding differ")
    return files


def _commit() -> tuple[Optional[str], bool]:
    def git(*args: str) -> Optional[str]:
        try:
            done = subprocess.run(["git", "-c", f"safe.directory={ROOT}", "-C", str(ROOT), *args],
                                  capture_output=True, text=True)
        except OSError:
            return None
        return done.stdout.strip() if done.returncode == 0 else None
    return git("rev-parse", "HEAD"), git("status", "--porcelain") == ""


def verify(data: bytes, *, sha256: Optional[str] = None, require_commit: bool = False,
           require_live_endpoint: Optional[str] = None, provenance_file: Optional[bytes] = None) -> list[tuple[bool, str]]:
    """Return (holds, text) per check. Stops at the first failure that makes later checks pointless."""
    results: list[tuple[bool, str]] = []

    def check(ok: Any, text: str) -> bool:
        results.append((bool(ok), text))
        return bool(ok)

    actual = hashlib.sha256(data).hexdigest()
    if sha256 is not None:
        check(actual == sha256.lower(), f"archive SHA-256 is the expected one: {actual}")
    try:
        files = unpack(data)
    except BadBundle as exc:
        check(False, f"archive: {exc}")
        return results
    shipped = files.pop(MANIFEST, b"")
    missing = [name for name in TOP_LEVEL if name not in files]
    differing = {line[66:] for line in {*shipped.decode("utf-8", "replace").splitlines()}
                 ^ {*manifest(files).decode("utf-8").splitlines()}}
    if not check(shipped == manifest(files), f"manifest: {len(files)} files, all listed, all hashes equal"
                 if shipped == manifest(files) else
                 f"manifest: absent, or it does not match the files: {', '.join(sorted(differing)[:5])}") \
            or not check(not missing, "archive has the plan, the record of the runs and the results"
                         + (f"; missing: {', '.join(missing)}" if missing else "")):
        return results

    with tempfile.TemporaryDirectory(prefix="adl-bundle-") as temporary:
        root = Path(temporary)
        for name, content in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        try:
            doc = aggregate.compute(root)
        except aggregate.UNREADABLE as exc:
            check(False, f"the aggregate cannot be computed: {type(exc).__name__}: {str(exc).replace(temporary, '')}")
            return results
    planned = [run["run"] for run in json.loads(files[aggregate.PLAN])["cells"]]
    members = member_problems({n.removeprefix(aggregate.RUNS + "/"): c for n, c in files.items()
                               if n.startswith(aggregate.RUNS + "/")}, planned)
    check(not members, "run directories hold exactly the files that a run writes" if not members else "; ".join(members[:5]))
    limits = json.loads(files[aggregate.PLAN])["limits"]
    model = doc["model"]
    if not [p for p in doc["problems"] if p.startswith("plan: ")]:
        check(True, "the plan's runs, prices, caps and limits follow from pricing.json and conditions.py")
    check(True, f"recorded: mode {model['mode']}, endpoint host {model['endpoint_host']}, model {model['requested']}, "
                f"{doc['overall']['usage_totals']['model_calls']} model calls of at most {limits['max_total_model_calls']}"
                + (f", estimated {doc['cost']['estimate_usd']:.4f} of at most {doc['cost']['cap_usd']:.2f} USD"
                   if doc["cost"] else ""))
    if require_live_endpoint is not None:
        check(doc["live_model_run"] and model["endpoint_host"] == require_live_endpoint.lower() and doc["runs"],
              f"live model run against {require_live_endpoint}")
    for run in doc["runs"]:
        if run["error"]:
            check(False, f"{run['run']}: cannot be checked: {run['error']}")
            continue
        check(run["chain_verified"], f"{run['run']}: chain {'verified' if run['chain_verified'] else 'BROKEN after'}, "
              f"{run['ledger_entries']} entries")
        check(run["reconciled"], f"{run['run']}: reconcile, {run['records_checked']} records, "
              f"{run['mismatches']} mismatches")
        for problem in run.get("evidence_problems", []):
            check(False, f"{run['run']}: {problem}")
    for problem in doc["problems"]:
        check(False, problem)
    check(doc["checks_hold"], "all checks of the evaluation hold")
    for name, expected in ((aggregate.RESULT_JSON, aggregate.to_json(doc)), (aggregate.RESULT_MD, aggregate.render(doc))):
        check(files[name] == expected.encode("utf-8"), f"{name} equals the one computed again from the runs")

    if provenance_file is not None:
        try:
            wrong = provenance.problems(json.loads(provenance_file), data, {**files, MANIFEST: shipped})
        except (ValueError, KeyError, TypeError, RecursionError) as exc:
            wrong = [type(exc).__name__]
        check(not wrong, "PROVENANCE.json fits the bundle and the input files of this checkout" + (f"; it does not: {', '.join(wrong)}" if wrong else ""))
    # Compared with the HEAD and the state of this checkout as git reports them.
    recorded = {json.loads(files[aggregate.PLAN])["git"]["commit"], *(e["commit"] for e in doc["environments"])}
    clean = all(e["working_tree_clean"] for e in doc["environments"])
    here, here_clean = _commit()
    same = recorded == {here} and here is not None and clean and here_clean
    text = (f"commit: recorded {', '.join(map(str, sorted(recorded, key=str))) or 'none'}{'' if clean else ' (not clean)'}, "
            f"this checkout {here}{'' if here_clean else ' (not clean)'}")
    if require_commit:
        check(same, text)
    elif not same:
        print(f"NOTE {text}. Differences can come from the code.")
    for line in aggregate.finished_lines(doc):
        print(line)
    if aggregate.interrupted(doc["stopped"]):
        print("WARNING: the evaluation is recorded as interrupted between two runs. No ledger can show this, and runs "
              "that were left out would look the same.")
    if not doc["complete"]:
        overall = doc["overall"]
        print(f"NOTE the evaluation is INCOMPLETE ({doc['status']}): {overall['runs_made']} of {overall['runs_planned']} planned runs, "
              f"{overall['cases_not_finished']} cases not finished. {doc['stopped'] or ''}".rstrip())
    if doc["overall"]["cases_truncated"] or doc["overall"]["cases_request_too_large"]:
        print(f"NOTE of {doc['overall']['cases_run']} cases, {doc['overall']['cases_truncated']} ended with a truncated answer and "
              f"{doc['overall']['cases_request_too_large']} with a request too large to send; recorded as not finished")
    if doc["notice"]:
        print(f"NOTE {doc['notice']}")
    return results


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--expect-sha256", help="fail unless the archive has this SHA-256")
    parser.add_argument("--require-commit", action="store_true",
                        help="fail unless this checkout and the evaluation are at the same commit, both unmodified")
    parser.add_argument("--require-live-endpoint", metavar="HOST",
                        help="fail unless the evaluation is recorded as a live one against this host")
    parser.add_argument("--provenance", type=Path, help="PROVENANCE.json to check (default: the one beside the bundle)")
    args = parser.parse_args(argv)
    beside = args.provenance or args.bundle.with_name(provenance.PROVENANCE)
    try:
        data = args.bundle.read_bytes()
        statement = beside.read_bytes() if args.provenance or beside.exists() else None
    except OSError as exc:
        print(f"ERROR {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    results = verify(data, sha256=args.expect_sha256, require_commit=args.require_commit,
                     require_live_endpoint=args.require_live_endpoint, provenance_file=statement)
    for ok, text in results:
        print(f"{'PASS' if ok else 'FAIL'} {text}")
    if statement is None:
        print("NOTE no PROVENANCE.json beside the bundle: not checked")
    if args.expect_sha256 is None:
        print("NOTE not anchored: authenticity not established. The runs' keys are public, so a shortened or newly signed "
              "evaluation can pass. Use --expect-sha256 with the digest from the log of the job.")
    passed = all(ok for ok, _ in results)
    try:
        print(f"MANIFEST SHA-256 {hashlib.sha256(unpack(data)[MANIFEST]).hexdigest()}")
    except (BadBundle, KeyError):
        pass  # already reported
    print(f"{'PASS' if passed else 'FAIL'} bundle {args.bundle.name}, SHA-256 {hashlib.sha256(data).hexdigest()}")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
