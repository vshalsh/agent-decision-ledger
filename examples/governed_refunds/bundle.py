"""Pack an evaluation into one archive that others can check with verify_bundle.py.

    python -m examples.governed_refunds.bundle EVALUATION_DIR [-o FILE]

The aggregate is computed again first. The archive holds every run directory including its
throwaway keys, without report.html (a rendering of the ledger, made again with `adl report`), the plan, the record of what was run, ``evaluation.json``, ``evaluation.md``
and ``MANIFEST.sha256``. Member order, modes, owners and times are fixed, so the same files
give the same tar bytes. (The gzip layer can differ between versions of zlib.)
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import os
import stat
import sys
import tarfile
from pathlib import Path
from typing import Optional

from . import aggregate
from .run_files import NOT_BUNDLED

BUNDLE = "evaluation-bundle.tar.gz"
MANIFEST = "MANIFEST.sha256"
PREFIX = "evaluation/"
TOP_LEVEL = (aggregate.PLAN, aggregate.EXECUTION_LOG, aggregate.RESULT_JSON, aggregate.RESULT_MD)


def collect(root: Path) -> dict[str, bytes]:
    """Relative name -> content of everything that belongs to the evaluation."""
    paths = [root / name for name in TOP_LEVEL]
    for directory, _, names in os.walk(root / aggregate.RUNS):
        paths += [Path(directory, name) for name in names if name not in NOT_BUNDLED]
    files = {}
    for path in paths:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError(f"{path} is not a regular file")
        files[path.relative_to(root).as_posix()] = path.read_bytes()
    return files


def manifest(files: dict[str, bytes]) -> bytes:
    """In the format of sha256sum, sorted by name."""
    return "".join(f"{hashlib.sha256(files[name]).hexdigest()}  {name}\n" for name in sorted(files)).encode("utf-8")


def tar_bytes(files: dict[str, bytes]) -> bytes:
    """The one tar representation of these files. verify_bundle.py compares with it."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name in sorted(files):
            info = tarfile.TarInfo(PREFIX + name)
            info.size, info.mode = len(files[name]), 0o600
            tar.addfile(info, io.BytesIO(files[name]))  # TarInfo's defaults: mtime 0, owner 0, no names
    return stream.getvalue()


def create(root: Path, target: Path) -> tuple[dict, str]:
    """Aggregate, pack, and return the evaluation and the SHA-256 of the archive."""
    doc = aggregate.write(root)
    files = collect(root)
    files[MANIFEST] = manifest(files)
    data = gzip.compress(tar_bytes(files), mtime=0)
    target.write_bytes(data)
    return doc, hashlib.sha256(data).hexdigest()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("evaluation", type=Path, help="output directory of evaluate.py")
    parser.add_argument("-o", "--output", type=Path, help=f"archive to write (default: EVALUATION_DIR/{BUNDLE})")
    args = parser.parse_args(argv)
    target = args.output or args.evaluation / BUNDLE
    try:
        doc, sha256 = create(args.evaluation, target)
    except aggregate.UNREADABLE as exc:
        print(f"ERROR {aggregate.failure(exc)}", file=sys.stderr)
        return 2
    print(f"Bundle: {target}\nSHA-256: {sha256}")
    return aggregate.exit_code(doc)


if __name__ == "__main__":
    sys.exit(main())
