"""Authenticated, versioned commitments to a verified ledger prefix.

HMAC is symmetric authentication, not a digital signature. The checkpoint and key
must be controlled by a trusted party outside the agent's write boundary.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .chain import GENESIS_HASH, canonical_json, is_hex64
from .errors import LedgerError
from .verify import VerifyResult, verify_file

_VERSION = 1
_ALGORITHM = "HMAC-SHA256"
_DOMAIN = b"agent-decision-ledger/checkpoint/v1\x00"
_MAX_CHECKPOINT_BYTES = 8192


class CheckpointError(LedgerError):
    """Invalid or unauthenticated checkpoint, identity mismatch, or broken source."""


class CheckpointSourceError(CheckpointError):
    """Cannot checkpoint a ledger with a broken chain."""


def _validate_key(key: bytes) -> None:
    if not isinstance(key, bytes) or len(key) != 32:
        raise CheckpointError("checkpoint key must contain exactly 32 random bytes")


def _validate_id(ledger_id: str) -> None:
    if not isinstance(ledger_id, str) or not ledger_id.strip() or len(ledger_id) > 256:
        raise CheckpointError("ledger identity must be a non-empty string of at most 256 characters")


def _mac(key: bytes, body: dict) -> str:
    _validate_key(key)
    return hmac.new(key, _DOMAIN + canonical_json(body).encode("ascii"), hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class Checkpoint:
    ledger_id: str
    entries: int
    head: str
    mac: str

    def body(self) -> dict:
        return {"version": _VERSION, "algorithm": _ALGORITHM, "ledger_id": self.ledger_id,
                "entries": self.entries, "head": self.head}

    def to_dict(self) -> dict:
        return {**self.body(), "mac": self.mac}


def read_key(path: str | os.PathLike) -> bytes:
    """Read a raw 256-bit key from an owner-only regular file (POSIX)."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        mode = os.fstat(stream.fileno()).st_mode
        if not stat.S_ISREG(mode) or (os.name == "posix" and mode & 0o077):
            raise CheckpointError("key must be an owner-only regular file (chmod 600)")
        key = stream.read(33)
    _validate_key(key)
    return key


def create_checkpoint(path: str | os.PathLike, *, ledger_id: str, key: bytes) -> Checkpoint:
    """Verify the complete source, then authenticate its current head and count."""
    _validate_key(key)
    _validate_id(ledger_id)
    result = verify_file(path)
    if not result.ok:
        raise CheckpointSourceError(result.first_break.message())
    unsigned = Checkpoint(ledger_id, result.entries, result.head, "")
    return Checkpoint(ledger_id, result.entries, result.head, _mac(key, unsigned.body()))


def _decode(data: Any, *, ledger_id: str, key: bytes) -> Checkpoint:
    _validate_id(ledger_id)
    _validate_key(key)
    fields = {"version", "algorithm", "ledger_id", "entries", "head", "mac"}
    if not isinstance(data, dict) or set(data) != fields:
        raise CheckpointError("invalid checkpoint fields")
    if type(data["version"]) is not int or data["version"] != _VERSION or data["algorithm"] != _ALGORITHM:
        raise CheckpointError("unsupported checkpoint version or algorithm")
    _validate_id(data["ledger_id"])
    if type(data["entries"]) is not int or data["entries"] < 0:
        raise CheckpointError("invalid checkpoint count")
    if not is_hex64(data["head"]) or not is_hex64(data["mac"]):
        raise CheckpointError("invalid checkpoint head or authentication code")
    if data["entries"] == 0 and data["head"] != GENESIS_HASH:
        raise CheckpointError("invalid empty checkpoint")
    cp = Checkpoint(data["ledger_id"], data["entries"], data["head"], data["mac"])
    if not hmac.compare_digest(_mac(key, cp.body()), cp.mac):
        raise CheckpointError("checkpoint authentication failed")
    if cp.ledger_id != ledger_id:
        raise CheckpointError("checkpoint ledger identity mismatch")
    return cp


def read_checkpoint(path: str | os.PathLike, *, ledger_id: str, key: bytes) -> Checkpoint:
    """Read and authenticate a canonical checkpoint against an expected ledger ID."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise CheckpointError("checkpoint must be a regular file")
        raw = stream.read(_MAX_CHECKPOINT_BYTES + 1)
    if len(raw) > _MAX_CHECKPOINT_BYTES:
        raise CheckpointError("checkpoint exceeds size limit")
    try:
        doc = json.loads(raw)
        if raw != (canonical_json(doc) + "\n").encode("ascii"):
            raise CheckpointError("checkpoint is not in canonical format")
    except (ValueError, UnicodeError, RecursionError, TypeError) as exc:
        raise CheckpointError("malformed checkpoint") from exc
    return _decode(doc, ledger_id=ledger_id, key=key)


def write_checkpoint(path: str | os.PathLike, cp: Checkpoint) -> None:
    """Write owner-only checkpoint to a new path; never overwrite an existing anchor."""
    import tempfile

    target = Path(path)
    fd, temp = tempfile.mkstemp(prefix=".adl-checkpoint-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write((canonical_json(cp.to_dict()) + "\n").encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
        # Hard-link publication does not overwrite a prior checkpoint.
        os.link(temp, target)
        if os.name == "posix":
            dir_fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    finally:
        os.unlink(temp)


def check_checkpoint(result: VerifyResult, checkpoint: Checkpoint) -> dict:
    """Compare a chain result computed with at_sequence=checkpoint.entries."""
    ok = (result.ok and result.entries >= checkpoint.entries
          and result.prefix_head is not None and hmac.compare_digest(result.prefix_head, checkpoint.head))
    return {"check": "checkpoint", "ok": ok, "expected": checkpoint.head,
            "found": result.prefix_head, "checkpoint_entries": checkpoint.entries,
            "ledger_id": checkpoint.ledger_id,
            "message": "authenticated checkpoint does not match the verified ledger prefix"}
