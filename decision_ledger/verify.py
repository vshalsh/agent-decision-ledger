"""Offline chain verification.

Every line is checked, in order, for:

1. ``malformed_line``  - not ASCII/JSON, not an object, wrong/missing/extra fields,
   wrong field types, unknown kind, or bytes that are not the canonical encoding.
2. ``sequence_gap``    - ``seq`` is not exactly previous seq + 1 (first entry: 1).
3. ``hash_mismatch``   - ``prev_hash`` does not equal the previous entry's ``hash``
   (genesis: 64 zeros), or the stored ``hash`` differs from the recomputed one.

Verification stops at the first failure and names that entry's sequence number.
The sequence number reported is the *expected* one for that line position, so it
is exact even when the ``seq`` field itself (or the whole line) was damaged.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from typing import BinaryIO, Iterator, Optional

try:
    import fcntl
except ImportError:  # verification remains available on non-POSIX
    fcntl = None

from .errors import LedgerLockedError
from .chain import FIELDS, GENESIS_HASH, KINDS, canonical_json, compute_hash, is_hex64, is_utc_timestamp

MALFORMED = "malformed_line"
SEQUENCE_GAP = "sequence_gap"
HASH_MISMATCH = "hash_mismatch"

REASON_LABELS = {
    MALFORMED: "malformed line",
    SEQUENCE_GAP: "sequence gap",
    HASH_MISMATCH: "hash mismatch",
}


@dataclass
class Break:
    seq: int  # expected sequence number at the broken position
    line: int  # 1-based physical line number
    reason: str  # one of MALFORMED / SEQUENCE_GAP / HASH_MISMATCH
    detail: str

    @property
    def label(self) -> str:
        return REASON_LABELS[self.reason]

    def message(self) -> str:
        return f"chain broken at seq {self.seq} (line {self.line}): {self.label}: {self.detail}"

    def to_dict(self) -> dict:
        return {"seq": self.seq, "line": self.line, "reason": self.reason, "detail": self.detail}


@dataclass
class ParsedLine:
    line: int
    entry: Optional[dict]  # None when the line could not be parsed into a valid entry shape
    error: Optional[str]  # structural problem (malformed), if any
    raw_preview: str = ""  # bounded original bytes from this same snapshot


@dataclass
class VerifyResult:
    path: str
    ok: bool
    entries: int  # entries verified before the first break (all of them when ok)
    head: str  # hash of the last verified entry (GENESIS_HASH for an empty ledger)
    first_break: Optional[Break] = None
    parsed: list = field(default_factory=list, repr=False)  # every ParsedLine, for report/stats
    prefix_head: Optional[str] = None  # only populated when a sequence is requested

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "ok": self.ok,
            "status": "verified" if self.ok else "tampered",
            "entries_verified": self.entries,
            "head": self.head,
            "first_break": self.first_break.to_dict() if self.first_break else None,
        }


def check_shape(raw: bytes) -> tuple[Optional[dict], Optional[str]]:
    """Parse one line (without its trailing newline). Return (entry, None) or (None/entry, error)."""
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError as exc:
        return None, f"non-ASCII byte at column {exc.start + 1}"
    if not text:
        return None, "empty line"
    try:
        obj = json.loads(text)
    except json.JSONDecodeError as exc:
        return None, f"invalid JSON ({exc.msg} at column {exc.colno})"
    except (ValueError, RecursionError):
        return None, "JSON exceeds parser limits"
    if not isinstance(obj, dict):
        return None, "line is not a JSON object"
    keys = set(obj)
    missing = sorted(set(FIELDS) - keys)
    extra = sorted(keys - set(FIELDS))
    if missing:
        return None, f"missing field(s): {', '.join(missing)}"
    if extra:
        return None, f"unexpected field(s): {', '.join(extra)}"
    seq = obj["seq"]
    if not isinstance(seq, int) or isinstance(seq, bool):
        return None, "field 'seq' is not an integer"
    for name in ("ts", "actor", "kind"):
        if not isinstance(obj[name], str) or not obj[name].strip():
            return None, f"field '{name}' is not a non-empty string"
    if not is_utc_timestamp(obj["ts"]):
        return None, "field 'ts' is not a valid UTC ISO-8601 timestamp"
    if obj["kind"] not in KINDS:
        return None, f"unknown kind {obj['kind']!r}"
    if not isinstance(obj["payload"], dict):
        return None, "field 'payload' is not an object"
    if not isinstance(obj["grounding"], list) or not all(isinstance(g, dict) for g in obj["grounding"]):
        return None, "field 'grounding' is not a list of objects"
    for cite in obj["grounding"]:
        if not isinstance(cite.get("source"), str) or not cite["source"].strip():
            return None, "grounding citation needs a non-empty string 'source'"
    for name in ("prev_hash", "hash"):
        if not is_hex64(obj[name]):
            return None, f"field '{name}' is not 64 lowercase hex characters"
    try:
        canonical = canonical_json(obj)
    except (ValueError, RecursionError):
        return None, "contains non-finite numbers or exceeds serialization limits"
    if canonical != text:
        return obj, "bytes are not the canonical encoding (line was edited)"
    return obj, None


def iter_lines(stream: BinaryIO) -> Iterator[tuple[int, bytes, bool]]:
    for n, raw in enumerate(stream, start=1):
        terminated = raw.endswith(b"\n")
        yield n, raw[:-1] if terminated else raw, terminated


def _lock_shared(stream: BinaryIO) -> None:
    """Take a shared lock on an open ledger, waiting at most 10s (no-op on non-POSIX)."""
    if fcntl is None:
        return
    deadline = time.monotonic() + 10
    while True:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise LedgerLockedError("could not obtain a ledger verification snapshot within 10s")
            time.sleep(0.01)


def verify_file(path: str | os.PathLike, *, collect: bool = False,
                at_sequence: Optional[int] = None) -> VerifyResult:
    """Verify a consistent snapshot of a ledger (shared lock on POSIX).

    ``at_sequence`` captures the verified prefix hash without retaining all entries.
    On non-POSIX, callers must supply a quiescent file.
    """
    path = os.fspath(path)
    with open(path, "rb") as stream:
        _lock_shared(stream)
        return verify_stream(stream, path, collect=collect, at_sequence=at_sequence)


def verify_stream(stream: BinaryIO, path: str, *, collect: bool = False,
                  at_sequence: Optional[int] = None) -> VerifyResult:
    """Verify an open stream; the caller is responsible for locking it."""
    if at_sequence is not None and (type(at_sequence) is not int or at_sequence < 0):
        raise ValueError("at_sequence must be a non-negative integer")
    stream.seek(0)
    prefix_head = GENESIS_HASH if at_sequence == 0 else None
    prev_hash = GENESIS_HASH
    verified = 0
    first_break: Optional[Break] = None
    parsed: list[ParsedLine] = []

    for line_no, raw, terminated in iter_lines(stream):
        expected_seq = line_no
        entry, error = check_shape(raw)
        if error is None and not terminated:
            error = "final line is not newline-terminated (truncated or edited)"
        if collect:
            preview = (raw[:400].decode("ascii", errors="replace") + ("..." if len(raw) > 400 else "")) if error else ""
            parsed.append(ParsedLine(line_no, entry if error is None else None, error, preview))
        if first_break is not None:
            if not collect:
                break
            continue

        if error is not None:
            first_break = Break(expected_seq, line_no, MALFORMED, error)
        elif entry["seq"] != expected_seq:
            first_break = Break(
                expected_seq, line_no, SEQUENCE_GAP, f"expected seq {expected_seq}, found {entry['seq']}"
            )
        elif entry["prev_hash"] != prev_hash:
            first_break = Break(
                expected_seq,
                line_no,
                HASH_MISMATCH,
                f"prev_hash {entry['prev_hash'][:12]}... does not link to "
                + ("genesis" if expected_seq == 1 else f"seq {expected_seq - 1}")
                + f" ({prev_hash[:12]}...)",
            )
        else:
            recomputed = compute_hash(prev_hash, entry)
            if recomputed != entry["hash"]:
                first_break = Break(
                    expected_seq,
                    line_no,
                    HASH_MISMATCH,
                    f"stored {entry['hash'][:12]}... != recomputed {recomputed[:12]}...",
                )
            else:
                prev_hash = entry["hash"]
                verified += 1
                if verified == at_sequence:
                    prefix_head = prev_hash

    return VerifyResult(
        path=path,
        ok=first_break is None,
        entries=verified,
        head=prev_hash,
        first_break=first_break,
        parsed=parsed,
        prefix_head=prefix_head,
    )
