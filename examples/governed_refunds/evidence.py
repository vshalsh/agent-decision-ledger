"""Collect what a run left behind after its services have stopped, however it ended.

A run that ends normally exports the business data through the gateway's auditor endpoint.
After an abnormal end the operator, who can read the state directories, takes everything
from there: the services may be dead, and requests may have been in progress when the
agent died.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import tempfile
from pathlib import Path
from typing import Any

from decision_ledger import canonical_json

from . import business
from .gateway_service import DATABASE, KEY_FILES

KEYS_README = """\
Throwaway HMAC keys of this one run. They are needed to repeat the reconciliation:

    python -m examples.governed_refunds.reconcile OUT

Whoever holds them can also forge approvals, receipts and statements for this run. They are
never reused. Do not store keys of a real gateway like this.
"""


def write_json(path: Path, doc: Any) -> None:
    path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def write_lines(path: Path, docs: list[dict]) -> None:
    path.write_text("".join(canonical_json(d) + "\n" for d in docs), encoding="utf-8")


def take(source: Path, target: Path) -> None:
    """Copy a regular file. The agent owns its directory, so do not follow a link it may have left."""
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError(f"{source} is not a regular file")
        with target.open("wb") as copy:
            shutil.copyfileobj(stream, copy)


def keep_keys(state: Path, out: Path) -> None:
    keys = out / "keys"
    keys.mkdir(mode=0o700, exist_ok=True)
    for name in KEY_FILES:
        take(state / name, keys / name)
    (keys / "README").write_text(KEYS_README, encoding="ascii")
    for path in keys.iterdir():
        path.chmod(0o600)


def _business_data(state: Path, out: Path, work: Path) -> None:
    """Read a copy of the database, so that rolling back a half-written transaction leaves the original alone."""
    files = [p for p in (state / (DATABASE + suffix) for suffix in ("", "-journal")) if p.exists()]
    scratch = Path(tempfile.mkdtemp(prefix="recovered-", dir=work))
    for path in files:
        take(path, scratch / path.name)
    try:
        business.BusinessSystem(scratch / DATABASE).close()
        write_json(out / "business.json", business.dump(scratch / DATABASE))
        write_lines(out / "gateway-log.jsonl", business.statement_log(scratch / DATABASE))
    except (sqlite3.Error, ValueError):
        (out / "gateway-database").mkdir(exist_ok=True)
        for path in files:
            take(path, out / "gateway-database" / path.name)
        raise


def collect(work: Path, out: Path, *, keys: bool) -> list[str]:
    """Copy all that exists from the state directories below ``work``; return what could not be had."""
    problems = []
    state = work / "gateway" / "state"
    steps = [
        ("ledger", work / "agent" / "ledger.jsonl", lambda p: take(p, out / "ledger.jsonl")),
        ("business data", state / DATABASE, lambda p: _business_data(state, out, work)),
        # Absent if the custodian is external: then only its auditor endpoint has the journal.
        ("custody journal", work / "custodian" / "state" / "journal.jsonl",
         lambda p: take(p, out / "custody-journal.jsonl")),
    ]
    if keys:
        steps.append(("keys", state / KEY_FILES[0], lambda p: keep_keys(state, out)))
    for name, source, step in steps:
        try:
            if source.exists():
                step(source)
        except (OSError, ValueError, sqlite3.Error) as exc:
            problems.append(f"{name} not recovered: {type(exc).__name__}: {exc}")
    return problems
