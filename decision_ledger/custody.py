"""Checkpoint custodian: a separate process that owns the key and the latest commitment.

An HMAC checkpoint authenticates a ledger prefix but says nothing about freshness: an
older authentic checkpoint still matches a ledger rolled back to that point. The
custodian closes that gap by remembering, per ledger, the latest (entries, head) it
accepted, and by accepting only records that extend it.

This module holds the custodian state (:class:`Custodian`), its HTTP server
(:func:`create_server`), the client (:class:`CustodyClient`) and the ``adl custody``
handlers. It is not imported by the package root, so the core stays free of HTTP code.
See docs/CUSTODY.md for the threat model and its limits.
"""

from __future__ import annotations

import errno
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import secrets
import signal
import socket
import socketserver
import ssl
import stat
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, BinaryIO, Iterator, Optional

from .chain import GENESIS_HASH, canonical_json, compute_hash, is_hex64, is_utc_timestamp
from .checkpoint import Checkpoint, CheckpointError, _decode, _mac, _validate_id, _validate_key
from .errors import LedgerCorruptError, LedgerError
from .ledger import _utc_now, format_ts
from .verify import (HASH_MISMATCH, MALFORMED, SEQUENCE_GAP, Break, _lock_shared, check_shape,
                     fcntl, verify_file as _verify_chain)

API_VERSION = 1
MAX_BODY_BYTES = 8 * 1024 * 1024
MAX_RECORDS_PER_COMMIT = 5000
DEFAULT_BATCH = 500
ROLES = ("producer", "auditor")

# Must differ from the checkpoint domain: both MACs use the same key.
_JOURNAL_DOMAIN = b"agent-decision-ledger/custody-journal/v1\x00"
_ZERO_MAC = "0" * 64
_JOURNAL_FIELDS = {"version", "serial", "ledger_id", "entries", "head", "prev_entries",
                   "prev_head", "committed_at", "prev_mac", "mac"}
_MAX_DISCARD_BYTES = 4 * MAX_BODY_BYTES
_BODY_MARGIN = 4096  # room for the JSON envelope around the records
_SYNC_ATTEMPTS = 50  # each retry means another client advanced the same ledger

# Reasons reported by CustodyClient.verify_file and CustodyDivergedError.
CHAIN_BROKEN = "chain_broken"
BEHIND_COMMITMENT = "behind_commitment"
PREFIX_MISMATCH = "prefix_mismatch"
UNKNOWN_LEDGER = "unknown_ledger"


# ---------------------------------------------------------------------- errors
class CustodyError(LedgerError):
    """Base class for custody errors."""


class CustodyStateError(CustodyError):
    """The custodian's state directory is unusable (permissions, lock, missing file, I/O)."""


class JournalIntegrityError(CustodyStateError):
    """The commit journal failed verification."""


class StaleBase(CustodyError):
    """Custodian side: the commit does not start at the latest commitment."""

    def __init__(self, entries: int, head: str) -> None:
        super().__init__(f"commit base does not match the latest commitment ({entries} entries)")
        self.entries, self.head = entries, head


class ContinuityError(CustodyError):
    """Custodian side: a submitted record does not continue the committed chain."""

    def __init__(self, sequence: int, reason: str, detail: str) -> None:
        super().__init__(f"record at seq {sequence} refused: {reason}: {detail}")
        self.sequence, self.reason, self.detail = sequence, reason, detail


class CustodyUnavailableError(CustodyError):
    """Client side: the custodian could not be reached, or its answer was not usable."""


class CustodyRequestError(CustodyError):
    """Client side: the custodian answered with an error. ``code`` is machine-readable."""

    def __init__(self, status: int, code: str, message: str, body: dict) -> None:
        super().__init__(f"custodian refused the request ({status} {code}): {message}")
        self.status, self.code, self.body = status, code, body


class CustodyDivergedError(CustodyError):
    """Client side: the local ledger does not contain the committed history.

    ``reason`` is ``behind_commitment`` or ``prefix_mismatch``. Nothing was sent.
    """

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


# ---------------------------------------------------------------------- state files
def _require_private(info: os.stat_result, what: str) -> None:
    if os.name != "posix":
        return
    if info.st_mode & 0o077:
        raise CustodyStateError(f"{what} is accessible to group or other users; refusing to use it")
    if info.st_uid != os.geteuid():
        raise CustodyStateError(f"{what} is not owned by the user running this process")


def _open_private(path: Path, flags: int) -> int:
    """Open an existing owner-only regular file without following a final symlink."""
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise CustodyStateError(f"{path} is not a regular file")
        _require_private(info, str(path))
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_private(path: Path, limit: int) -> bytes:
    with os.fdopen(_open_private(path, os.O_RDONLY), "rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise CustodyStateError(f"{path} exceeds {limit} bytes")
    return data


def _check_state_dir(state: Path) -> None:
    info = os.stat(state)
    if not stat.S_ISDIR(info.st_mode):
        raise CustodyStateError(f"{state} is not a directory")
    _require_private(info, f"state directory {state}")


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def init_state(state_dir: str | os.PathLike) -> dict[str, str]:
    """Create a custodian state directory and return the plain tokens, keyed by role.

    The directory must be absent, or empty and already owner-only. The tokens are not
    stored anywhere; only their SHA-256 hashes are.
    """
    if fcntl is None:  # pragma: no cover - non-POSIX
        raise CustodyStateError("the custodian requires POSIX file locking (Linux/macOS)")
    state = Path(state_dir)
    try:
        os.mkdir(state, 0o700)
    except FileExistsError:
        pass
    _check_state_dir(state)
    if any(state.iterdir()):
        raise CustodyStateError(f"state directory {state} is not empty; refusing to overwrite it")
    tokens = {role: secrets.token_urlsafe(32) for role in ROLES}
    hashes = {role: hashlib.sha256(token.encode("ascii")).hexdigest() for role, token in tokens.items()}
    files = {
        "key": secrets.token_bytes(32),
        "tokens.json": (canonical_json({"version": 1, "tokens": hashes}) + "\n").encode("ascii"),
        # Created here so that a missing journal at start is an error, not an empty history.
        "journal.jsonl": b"",
    }
    for name, content in files.items():
        with os.fdopen(os.open(state / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
    _fsync_dir(state)
    return tokens


def _load_token_hashes(path: Path) -> dict[str, str]:
    try:
        doc = json.loads(_read_private(path, 4096))
        hashes = doc["tokens"]
        if doc["version"] == 1 and set(hashes) == set(ROLES) and all(map(is_hex64, hashes.values())):
            return hashes
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        pass
    raise CustodyStateError(f"{path} is malformed")


# ---------------------------------------------------------------------- custodian
def _journal_mac(key: bytes, body: dict) -> str:
    return hmac.new(key, _JOURNAL_DOMAIN + canonical_json(body).encode("ascii"), hashlib.sha256).hexdigest()


def check_continuity(records: list[str], entries: int, head: str) -> str:
    """Check that raw ledger lines extend (``entries``, ``head``); return the new head."""
    for seq, text in enumerate(records, start=entries + 1):
        entry, error = check_shape(text.encode("utf-8", "surrogatepass"))
        if error is not None:
            raise ContinuityError(seq, MALFORMED, error[:300])
        if entry["seq"] != seq:
            raise ContinuityError(seq, SEQUENCE_GAP, f"expected seq {seq}, found {entry['seq']}"[:300])
        if entry["prev_hash"] != head:
            raise ContinuityError(seq, HASH_MISMATCH, "prev_hash does not link to the preceding record")
        if compute_hash(head, entry) != entry["hash"]:
            raise ContinuityError(seq, HASH_MISMATCH, "stored hash differs from the recomputed hash")
        head = entry["hash"]
    return head


class Custodian:
    """Commitment state backed by an append-only, MAC-chained journal.

    Opening it takes an exclusive lock on the journal, held until :meth:`close`, and
    replays the whole journal; any inconsistency raises and nothing is served.
    """

    def __init__(self, state_dir: str | os.PathLike) -> None:
        if fcntl is None:  # pragma: no cover - non-POSIX
            raise CustodyStateError("the custodian requires POSIX file locking (Linux/macOS)")
        self.state_dir = Path(state_dir)
        _check_state_dir(self.state_dir)
        # The rules of checkpoint.read_key, plus the ownership rule of the other state files.
        self._key = _read_private(self.state_dir / "key", 32)
        _validate_key(self._key)
        self._token_hashes = _load_token_hashes(self.state_dir / "tokens.json")
        self._journal_path = self.state_dir / "journal.jsonl"
        self._lock = threading.Lock()  # serialises commits and close
        self._failure: Optional[str] = None
        self._serial = 0
        self._last_mac = _ZERO_MAC
        # ledger_id -> journal records, oldest first. A record is appended only after it
        # is durable, so readers without the lock see only acknowledged commitments.
        self._commits: dict[str, list[dict]] = {}
        self._fd: Optional[int] = _open_private(self._journal_path, os.O_RDWR | os.O_APPEND)
        try:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise CustodyStateError(
                    f"{self._journal_path} is locked: another custodian is using this state directory"
                ) from None
            self._size = self._replay()
        except BaseException:
            self.close()
            raise

    def __enter__(self) -> "Custodian":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def close(self) -> None:
        """Wait for a commit in progress, then release the journal."""
        with self._lock:
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None

    @property
    def healthy(self) -> bool:
        return self._fd is not None and self._failure is None

    # ---------------------------------------------------------------- journal
    def _replay(self) -> int:
        size = 0
        with os.fdopen(os.dup(self._fd), "rb") as stream:
            stream.seek(0)
            for number, raw in enumerate(stream, start=1):
                record, problem = self._check_journal_line(raw)
                if problem:
                    raise JournalIntegrityError(
                        f"{self._journal_path} line {number}: {problem}; refusing to start")
                self._accept(record)
                size += len(raw)
        return size

    def _check_journal_line(self, raw: bytes) -> tuple[Optional[dict], Optional[str]]:
        if not raw.endswith(b"\n"):
            return None, "incomplete final line (an interrupted write or an edit)"
        try:
            record = json.loads(raw)
            canonical = (canonical_json(record) + "\n").encode("ascii")
        except (ValueError, RecursionError):
            return None, "not valid JSON"
        if not isinstance(record, dict) or set(record) != _JOURNAL_FIELDS or canonical != raw:
            return None, "not a canonical journal record"
        mac = record["mac"]
        body = {k: v for k, v in record.items() if k != "mac"}
        if not is_hex64(mac) or not hmac.compare_digest(_journal_mac(self._key, body), mac):
            return None, "authentication code does not match"
        # The MAC shows this key wrote the record; the rest shows it belongs at this position.
        try:
            _validate_id(record["ledger_id"])
        except CheckpointError as exc:
            return None, str(exc)
        numbers = (record["version"], record["serial"], record["entries"], record["prev_entries"])
        if any(type(n) is not int for n in numbers) or record["version"] != 1:
            return None, "unsupported version or non-integer count"
        if not is_hex64(record["head"]) or not is_utc_timestamp(record["committed_at"]):
            return None, "invalid head or timestamp"
        if record["serial"] != self._serial + 1:
            return None, f"expected serial {self._serial + 1}, found {record['serial']}"
        if record["prev_mac"] != self._last_mac:
            return None, "prev_mac does not link to the preceding record"
        if (record["prev_entries"], record["prev_head"]) != self._base(record["ledger_id"]):
            return None, "record does not extend the ledger's previous commitment"
        if record["entries"] <= record["prev_entries"]:
            return None, "record does not advance the ledger"
        return record, None

    def _accept(self, record: dict) -> None:
        self._serial, self._last_mac = record["serial"], record["mac"]
        self._commits.setdefault(record["ledger_id"], []).append(record)

    def _append_durably(self, line: bytes) -> None:
        """Write and fsync one line. After any failure, refuse commits until a restart."""
        try:
            named = os.stat(self._journal_path, follow_symlinks=False)
            held = os.fstat(self._fd)
            if not os.path.samestat(named, held) or held.st_size != self._size:
                self._failure = "journal file was replaced or modified while in use"
                raise CustodyStateError(self._failure)
            if os.write(self._fd, line) != len(line):
                raise OSError(errno.EIO, "short write")
            os.fsync(self._fd)
        except OSError as exc:
            self._failure = f"journal write failed: {exc.strerror or exc}"
            try:  # The record was not acknowledged; remove whatever part of it was written.
                os.ftruncate(self._fd, self._size)
                os.fsync(self._fd)
            except OSError:
                pass  # The next start verifies the journal and reports what it finds.
            raise CustodyStateError(self._failure) from exc
        self._size += len(line)

    # ---------------------------------------------------------------- operations
    def _base(self, ledger_id: str) -> tuple[int, str]:
        commits = self._commits.get(ledger_id)
        return (commits[-1]["entries"], commits[-1]["head"]) if commits else (0, GENESIS_HASH)

    def _commitment(self, ledger_id: str) -> dict:
        """The current commitment, with its standard v1 checkpoint."""
        commits = self._commits.get(ledger_id)
        last = commits[-1] if commits else {"entries": 0, "head": GENESIS_HASH, "serial": None,
                                            "committed_at": None}
        unsigned = Checkpoint(ledger_id, last["entries"], last["head"], "")
        cp = Checkpoint(ledger_id, last["entries"], last["head"], _mac(self._key, unsigned.body()))
        return {"ledger_id": ledger_id, "entries": last["entries"], "head": last["head"],
                "serial": last["serial"], "committed_at": last["committed_at"],
                "checkpoint": cp.to_dict()}

    def latest(self, ledger_id: str) -> Optional[dict]:
        """Latest commitment, or ``None`` if nothing was ever committed for this ledger."""
        return self._commitment(ledger_id) if ledger_id in self._commits else None

    def history(self, ledger_id: str) -> Optional[list[dict]]:
        commits = self._commits.get(ledger_id)
        return None if commits is None else [dict(record) for record in commits]

    def check_checkpoint(self, ledger_id: str, data: dict) -> Optional[dict]:
        """Is ``data`` an authentic checkpoint of this ledger, and is it the latest one?"""
        if ledger_id not in self._commits:
            return None
        entries, head = self._base(ledger_id)
        try:
            cp = _decode(data, ledger_id=ledger_id, key=self._key)
        except CheckpointError:
            return {"authentic": False, "fresh": False, "latest_entries": entries}
        return {"authentic": True, "fresh": (cp.entries, cp.head) == (entries, head),
                "latest_entries": entries}

    def commit(self, ledger_id: str, from_entries: int, from_head: str, records: list[str]) -> dict:
        """Accept ``records`` if they extend the latest commitment; otherwise raise, unchanged."""
        _validate_id(ledger_id)
        with self._lock:
            if self._fd is None:
                raise CustodyStateError("custodian is shutting down")
            if self._failure:
                raise CustodyStateError(self._failure)
            entries, head = self._base(ledger_id)
            if (from_entries, from_head) != (entries, head):
                raise StaleBase(entries, head)
            if records:
                new_head = check_continuity(records, entries, head)
                body = {"version": 1, "serial": self._serial + 1, "ledger_id": ledger_id,
                        "entries": entries + len(records), "head": new_head,
                        "prev_entries": entries, "prev_head": head,
                        "committed_at": format_ts(_utc_now()), "prev_mac": self._last_mac}
                record = {**body, "mac": _journal_mac(self._key, body)}
                self._append_durably((canonical_json(record) + "\n").encode("ascii"))
                self._accept(record)
            return self._commitment(ledger_id)

    def role_for(self, token: bytes) -> Optional[str]:
        digest = hashlib.sha256(token).hexdigest()
        found = None
        for role, expected in self._token_hashes.items():  # no early exit
            if hmac.compare_digest(digest, expected):
                found = role
        return found


# ---------------------------------------------------------------------- HTTP server
class _HttpError(Exception):
    def __init__(self, status: int, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.body = {"code": code, "message": message, **extra}


# action -> (method, roles allowed)
_ROUTES = {
    "commit": ("POST", ("producer",)),
    "latest": ("GET", ROLES),
    "check-checkpoint": ("POST", ROLES),
    "history": ("GET", ("auditor",)),
}


class _Handler(BaseHTTPRequestHandler):
    # HTTP/1.0 (the base class default): one request per connection, so an unread or
    # half-read body can never be taken for the next request.
    server_version = "adl-custody"
    sys_version = ""
    timeout = 30
    disable_nagle_algorithm = True

    def setup(self) -> None:
        if isinstance(self.request, ssl.SSLSocket):  # handshake here, not in the accept loop
            self.request.settimeout(self.timeout)
            self.request.do_handshake()
        super().setup()

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        self._unread = 0
        try:
            if method == "POST":
                self._unread = self._content_length()
            status, doc = self._route(method)
        except _HttpError as exc:
            status, doc = exc.status, exc.body
        except (ConnectionError, TimeoutError):
            raise  # nobody left to answer
        except Exception as exc:  # noqa: BLE001 - never leak details to the client
            self._log(f"internal error: {type(exc).__name__}")
            status, doc = 500, {"code": "internal", "message": "internal error"}
        # Drain a refused body so the client can finish sending and read the answer.
        remaining = min(self._unread, _MAX_DISCARD_BYTES)
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                break
            remaining -= len(chunk)
        self._send(status, doc)

    def _route(self, method: str) -> tuple[int, dict]:
        custodian: Custodian = self.server.custodian
        parts = self.path.partition("?")[0].split("/")
        if parts == ["", "v1", "health"]:
            if method != "GET":
                raise _HttpError(405, "method_not_allowed", "use GET")
            return (200 if custodian.healthy else 503), {
                "ok": custodian.healthy, "service": "adl-custody", "api_version": API_VERSION}
        if len(parts) != 5 or parts[:3] != ["", "v1", "ledgers"] or parts[4] not in _ROUTES:
            raise _HttpError(404, "not_found", "no such endpoint")
        expected_method, roles = _ROUTES[parts[4]]
        if method != expected_method:
            raise _HttpError(405, "method_not_allowed", f"use {expected_method}")
        self._authorize(custodian, roles)
        ledger_id = self._ledger_id(parts[3])

        if parts[4] == "commit":
            return self._commit(custodian, ledger_id)
        if parts[4] == "latest":
            doc = custodian.latest(ledger_id)
        elif parts[4] == "history":
            commits = custodian.history(ledger_id)
            doc = None if commits is None else {"ledger_id": ledger_id, "commits": commits}
        else:
            doc = custodian.check_checkpoint(ledger_id, self._json_body())
        if doc is None:
            raise _HttpError(404, UNKNOWN_LEDGER, "nothing has been committed for this ledger")
        return 200, doc

    def _commit(self, custodian: Custodian, ledger_id: str) -> tuple[int, dict]:
        body = self._json_body()
        if set(body) != {"from_entries", "from_head", "records"}:
            raise _HttpError(400, "bad_request", "expected from_entries, from_head and records")
        base, head, records = body["from_entries"], body["from_head"], body["records"]
        if type(base) is not int or base < 0 or not is_hex64(head):
            raise _HttpError(400, "bad_request", "invalid from_entries or from_head")
        if not isinstance(records, list) or not all(isinstance(r, str) for r in records):
            raise _HttpError(400, "bad_request", "records must be a list of strings")
        if len(records) > MAX_RECORDS_PER_COMMIT:
            raise _HttpError(413, "too_many_records", f"at most {MAX_RECORDS_PER_COMMIT} records per commit")
        try:
            return 200, custodian.commit(ledger_id, base, head, records)
        except StaleBase as exc:
            raise _HttpError(409, "stale_base", str(exc),
                             latest={"entries": exc.entries, "head": exc.head}) from None
        except ContinuityError as exc:
            raise _HttpError(422, "continuity", str(exc), sequence=exc.sequence,
                             reason=exc.reason, detail=exc.detail) from None
        except CustodyStateError as exc:
            self._log(f"commit unavailable: {exc}")
            raise _HttpError(503, "custodian_unavailable",
                             "the custodian cannot accept commits; see its log") from None

    def _authorize(self, custodian: Custodian, roles: tuple[str, ...]) -> None:
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        role = custodian.role_for(token.strip().encode("latin-1", "replace"))
        if scheme.lower() != "bearer" or role is None:
            raise _HttpError(401, "unauthorized", "a valid bearer token is required")
        if role not in roles:
            raise _HttpError(403, "forbidden", f"the {role} role may not use this endpoint")

    @staticmethod
    def _ledger_id(segment: str) -> str:
        try:
            ledger_id = urllib.parse.unquote_to_bytes(segment.encode("ascii")).decode("utf-8")
            _validate_id(ledger_id)
            return ledger_id
        except (UnicodeError, CheckpointError):
            raise _HttpError(400, "bad_ledger_id",
                             "ledger id must be 1-256 characters of percent-encoded UTF-8") from None

    def _content_length(self) -> int:
        value = self.headers.get("Content-Length", "")
        if self.headers.get("Transfer-Encoding") or not value:
            raise _HttpError(411, "length_required", "a Content-Length header is required")
        if not (value.isascii() and value.isdigit() and len(value) <= 18):
            raise _HttpError(400, "bad_request", "invalid Content-Length")
        return int(value)

    def _json_body(self) -> dict:
        length = self._unread
        if length > MAX_BODY_BYTES:
            raise _HttpError(413, "body_too_large", f"request body exceeds {MAX_BODY_BYTES} bytes")
        raw = self.rfile.read(length)
        self._unread = 0
        try:
            doc = json.loads(raw.decode("utf-8")) if len(raw) == length else None
        except (ValueError, RecursionError):
            doc = None
        if not isinstance(doc, dict):
            raise _HttpError(400, "bad_request", "request body is not a complete JSON object")
        return doc

    def _send(self, status: int, doc: dict) -> None:
        data = (canonical_json(doc) + "\n").encode("ascii")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def send_error(self, code: int, message: Optional[str] = None, explain: Optional[str] = None) -> None:
        # Base-class protocol errors. Its message can quote client input, so do not reuse it.
        self._send(int(code), {"code": "http_error", "message": "request not supported"})

    # Log method, path and status only: never headers, query strings or bodies.
    def log_request(self, code: Any = "-", size: Any = "-") -> None:
        path = getattr(self, "path", "-").partition("?")[0]
        self._log(f"{self.command or '-'} {path!a} {int(code)}")

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - base signature
        pass

    def _log(self, text: str) -> None:
        self.server.log(text)


class CustodyServer(ThreadingHTTPServer):
    """HTTP(S) front end of one :class:`Custodian`. Build it with :func:`create_server`."""

    daemon_threads = True  # an idle connection must not delay shutdown
    custodian: Custodian
    tls = False
    quiet = False

    def server_bind(self) -> None:
        # Skip HTTPServer.server_bind: it does a reverse DNS lookup.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"{'https' if self.tls else 'http'}://{f'[{host}]' if ':' in host else host}:{port}"

    def log(self, text: str) -> None:
        # Every log line passes here. Escape anything but printable ASCII, whatever field it
        # came from, so that a client cannot send terminal sequences or forge lines.
        text = "".join(c if " " <= c <= "~" else ascii(c)[1:-1] for c in text)
        if not self.quiet:
            print(f"{format_ts(_utc_now())} {text}", file=sys.stderr, flush=True)

    def handle_error(self, request: Any, client_address: Any) -> None:
        self.log(f"connection dropped: {type(sys.exc_info()[1]).__name__}")


def create_server(custodian: Custodian, host: str = "127.0.0.1", port: int = 0, *,
                  tls_cert: Optional[str] = None, tls_key: Optional[str] = None,
                  allow_remote_http: bool = False, quiet: bool = False) -> CustodyServer:
    """Bind a server; the caller runs ``serve_forever`` and later closes server and custodian."""
    if (tls_cert is None) != (tls_key is None):
        raise CustodyError("a TLS certificate and key must be supplied together")
    if not 0 <= port <= 65535:
        raise CustodyError("port must be between 0 and 65535")
    context = None
    if tls_cert is not None:
        context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        context.load_cert_chain(tls_cert, tls_key)
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    server_class = type("CustodyServer", (CustodyServer,), {"address_family": family})
    server = server_class((host, port), _Handler, bind_and_activate=False)
    try:
        server.server_bind()
        # Judge the address actually bound, not the name that was given.
        bound = ipaddress.ip_address(server.server_address[0].partition("%")[0])
        if context is None and not bound.is_loopback and not allow_remote_http:
            raise CustodyError(
                f"refusing plain HTTP on non-loopback address {bound}: bearer tokens would be sent "
                "in clear text. Use --tls-cert/--tls-key, or --insecure-allow-remote-http")
        if context is not None:
            server.socket = context.wrap_socket(server.socket, server_side=True,
                                                do_handshake_on_connect=False)
            server.tls = True
        server.custodian, server.quiet = custodian, quiet
        server.server_activate()
    except BaseException:
        server.server_close()
        raise
    return server


# ---------------------------------------------------------------------- client
@dataclass(frozen=True)
class CommitResult:
    ledger_id: str
    from_entries: int  # custodian's commitment before this call
    entries: int  # and after it
    head: str
    checkpoint: dict  # v1 checkpoint of the new commitment

    def to_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass(frozen=True)
class CustodyVerifyResult:
    path: str
    ledger_id: str
    ok: bool
    reason: Optional[str]  # None when ok, otherwise one of the reason constants above
    message: str
    entries: int  # locally verified entries (those before the first break, if any)
    head: str
    committed_entries: Optional[int]  # None for an unknown ledger
    committed_head: Optional[str]
    uncommitted_entries: int  # verified local entries the custodian has not committed: not protected
    first_break: Optional[Break] = None

    def to_dict(self) -> dict:
        return {**self.__dict__, "first_break": self.first_break.to_dict() if self.first_break else None}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would forward the bearer token to the redirect target."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class CustodyClient:
    """Client for a custodian. Ignores proxy settings and never follows redirects."""

    def __init__(self, url: str, token: str, cafile: Optional[str] = None, timeout: float = 30.0) -> None:
        try:
            parts = urllib.parse.urlsplit(url)
            valid = (parts.scheme in ("http", "https") and parts.hostname and parts.username is None
                     and not parts.query and not parts.fragment and (parts.port is None or parts.port > 0))
        except ValueError:
            valid = False
        if not valid:
            raise CustodyError("custodian URL must look like http://host:port or https://host:port")
        if not token or not token.isascii() or not token.isprintable() or " " in token:
            raise CustodyError("custody token is empty or contains invalid characters")
        if cafile is not None and parts.scheme != "https":
            raise CustodyError("a CA file was given but the custodian URL is not https")
        self._url, self._token, self._timeout = url.rstrip("/"), token, timeout
        handlers: list = [urllib.request.ProxyHandler({}), _NoRedirect()]
        if parts.scheme == "https":
            context = ssl.create_default_context(cafile=cafile)
            handlers.append(urllib.request.HTTPSHandler(context=context))
        self._opener = urllib.request.build_opener(*handlers)

    # ---------------------------------------------------------------- requests
    def _request(self, ledger_id: str, action: str, body: Optional[dict] = None) -> dict:
        _validate_id(ledger_id)
        try:
            quoted = urllib.parse.quote(ledger_id, safe="")
        except UnicodeEncodeError:
            raise CustodyError("ledger identity cannot be encoded as UTF-8") from None
        request = urllib.request.Request(
            f"{self._url}/v1/ledgers/{quoted}/{action}",
            data=None if body is None else json.dumps(body, separators=(",", ":")).encode("ascii"),
            headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"},
        )
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                doc = json.loads(response.read())
        except urllib.error.HTTPError as exc:
            with exc:
                raise self._refusal(exc) from None
        except (OSError, http.client.HTTPException) as exc:
            reason = getattr(exc, "reason", None) or exc
            raise CustodyUnavailableError(f"cannot reach the custodian at {self._url}: {reason}") from exc
        except (ValueError, RecursionError) as exc:
            raise CustodyUnavailableError("the custodian's answer is not valid JSON") from exc
        if not isinstance(doc, dict):
            raise CustodyUnavailableError("the custodian's answer is not a JSON object")
        return doc

    @staticmethod
    def _refusal(exc: urllib.error.HTTPError) -> CustodyRequestError:
        try:
            body = json.loads(exc.read(65536))
            code, message = str(body["code"]), str(body["message"])
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, RecursionError):
            body, code, message = {}, "http_error", "no usable error body"
        return CustodyRequestError(exc.code, code, message, body)

    def _commitment(self, ledger_id: str, action: str, body: Optional[dict] = None) -> dict:
        doc = self._request(ledger_id, action, body)
        if (doc.get("ledger_id") != ledger_id or type(doc.get("entries")) is not int
                or doc["entries"] < 0 or not is_hex64(doc.get("head"))
                or not isinstance(doc.get("checkpoint"), dict)):
            raise CustodyUnavailableError("the custodian's answer is not a commitment for this ledger")
        return doc

    # ---------------------------------------------------------------- API
    def latest(self, ledger_id: str) -> dict:
        """Latest commitment. Raises CustodyRequestError (code ``unknown_ledger``) if there is none."""
        return self._commitment(ledger_id, "latest")

    def check_checkpoint(self, ledger_id: str, checkpoint: dict) -> dict:
        """Ask whether a v1 checkpoint dict is authentic and still the latest."""
        return self._request(ledger_id, "check-checkpoint", checkpoint)

    def history(self, ledger_id: str) -> list[dict]:
        """This ledger's journal records, oldest first (auditor token)."""
        commits = self._request(ledger_id, "history").get("commits")
        if not isinstance(commits, list):
            raise CustodyUnavailableError("the custodian's answer has no commit list")
        return commits

    def _latest_or_none(self, ledger_id: str) -> Optional[dict]:
        try:
            return self.latest(ledger_id)
        except CustodyRequestError as exc:
            if exc.code == UNKNOWN_LEDGER:
                return None
            raise

    def commit_file(self, path: str | os.PathLike, ledger_id: str, batch: int = DEFAULT_BATCH) -> CommitResult:
        """Send every record the custodian does not have yet, ``batch`` records at a time.

        Raises :class:`CustodyDivergedError`, having sent nothing, if the file is shorter
        than the commitment or its record at that position has another hash. This is not a
        verification of the file: records before that position are not read back.
        A record refused by the custodian leaves earlier batches committed.
        """
        if type(batch) is not int or not 1 <= batch <= MAX_RECORDS_PER_COMMIT:
            raise ValueError(f"batch must be between 1 and {MAX_RECORDS_PER_COMMIT}")
        first_base: Optional[int] = None
        for attempt in range(1, _SYNC_ATTEMPTS + 1):
            # Ask first, read second: the file then holds at least what was committed.
            known = self._latest_or_none(ledger_id)
            entries, head = (known["entries"], known["head"]) if known else (0, GENESIS_HASH)
            if first_base is None:
                first_base = entries
            try:
                done = self._send_from(os.fspath(path), ledger_id, entries, head, batch)
            except CustodyRequestError as exc:
                # Another client committed the same ledger in the meantime: look again.
                if exc.code == "stale_base" and attempt < _SYNC_ATTEMPTS:
                    continue
                raise
            return CommitResult(ledger_id, first_base, done["entries"], done["head"], done["checkpoint"])
        raise AssertionError("unreachable")

    def _send_from(self, path: str, ledger_id: str, entries: int, head: str, batch: int) -> dict:
        with open(path, "rb") as stream:
            start, end = _locate_suffix(stream, path, entries, head)
            # The lock is released: cooperating writers only append beyond ``end``, and the
            # custodian checks every record anyway.
            done = None
            for records in _batches(stream, path, start, end, entries, batch):
                done = self._commitment(ledger_id, "commit", {
                    "from_entries": entries, "from_head": head, "records": records})
                entries += len(records)
                head = json.loads(records[-1])["hash"]
                if (done["entries"], done["head"]) != (entries, head):
                    raise CustodyUnavailableError("the custodian acknowledged a different commitment")
            if done is None:
                done = self._commitment(ledger_id, "commit", {
                    "from_entries": entries, "from_head": head, "records": []})
        return done

    def verify_file(self, path: str | os.PathLike, ledger_id: str) -> CustodyVerifyResult:
        """Verify the whole local chain and require it to contain the latest commitment."""
        known = self._latest_or_none(ledger_id)
        k, committed_head = (known["entries"], known["head"]) if known else (0, None)
        result = _verify_chain(path, at_sequence=k)
        if known is None:
            reason, message = UNKNOWN_LEDGER, "the custodian has no commitment for this ledger"
        elif not result.ok:
            reason, message = CHAIN_BROKEN, result.first_break.message()
        elif result.entries < k:
            reason, message = BEHIND_COMMITMENT, (
                f"ledger has {result.entries} entries but {k} were committed (rolled back or truncated)")
        elif result.prefix_head != committed_head:
            reason, message = PREFIX_MISMATCH, (
                f"the first {k} entries are not the committed ones (history rewritten)")
        else:
            reason, message = None, f"ledger contains the latest commitment of {k} entries"
        return CustodyVerifyResult(
            path=result.path, ledger_id=ledger_id, ok=reason is None, reason=reason, message=message,
            entries=result.entries, head=result.head, committed_entries=k if known else None,
            committed_head=committed_head, uncommitted_entries=max(0, result.entries - k),
            first_break=result.first_break)


@contextmanager
def _shared_lock(stream: BinaryIO) -> Iterator[None]:
    _lock_shared(stream)
    try:
        yield
    finally:
        if fcntl is not None:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _locate_suffix(stream: BinaryIO, path: str, entries: int, head: str) -> tuple[int, int]:
    """Under a shared lock, check record ``entries`` and return the byte range that follows it."""
    count = offset = start = 0
    last = committed = b""
    with _shared_lock(stream):
        for last in stream:
            count += 1
            offset += len(last)
            if count == entries:
                start, committed = offset, last
    if last and not last.endswith(b"\n"):
        raise LedgerCorruptError(f"{path} ends with a partial line; nothing was sent")
    if count < entries:
        raise CustodyDivergedError(BEHIND_COMMITMENT, (
            f"{path} has {count} records but the custodian has committed {entries}: the local "
            "ledger has diverged from committed history; nothing was sent"))
    if entries:
        entry, error = check_shape(committed[:-1])
        if error or entry["hash"] != head or compute_hash(entry["prev_hash"], entry) != head:
            raise CustodyDivergedError(PREFIX_MISMATCH, (
                f"{path}: record {entries} is not the committed one: the local ledger has diverged "
                "from committed history; nothing was sent"))
    return start, offset


def _batches(stream: BinaryIO, path: str, start: int, end: int, entries: int, batch: int) -> Iterator[list[str]]:
    """Yield raw lines from a byte range, bounded by record count and encoded request size."""
    limit = MAX_BODY_BYTES - _BODY_MARGIN
    records: list[str] = []
    size, seq = 0, entries
    stream.seek(start)
    while start < end:
        raw = stream.readline()
        start += len(raw)
        seq += 1
        if not raw.endswith(b"\n"):
            raise LedgerCorruptError(f"{path} changed while it was being read")
        try:  # Everything else about the record is for the custodian to judge.
            text = raw[:-1].decode("ascii")
        except UnicodeDecodeError:
            raise LedgerCorruptError(f"{path}: record {seq} contains non-ASCII bytes; it was not sent") from None
        cost = len(json.dumps(text)) + 1
        if cost > limit:
            raise CustodyError(f"{path}: record {seq} is too large for one commit request")
        if records and (len(records) == batch or size + cost > limit):
            yield records
            records, size = [], 0
        records.append(text)
        size += cost
    if records:
        yield records


# ---------------------------------------------------------------------- adl custody ...
# Same meaning as in cli.py: 0 ok, 1 verification failed or refused, 2 usage or operational error.
_OK, _REFUSED, _ERROR = 0, 1, 2


def _client(args: Any) -> CustodyClient:
    if args.token_file is not None:
        try:
            token = _read_private(Path(args.token_file), 4096).decode("ascii").strip()
        except UnicodeDecodeError:
            raise CustodyError(f"{args.token_file} does not contain a token") from None
    else:
        token = os.environ.get("ADL_CUSTODY_TOKEN", "").strip()
        if not token:
            raise CustodyError("no token: use --token-file or set ADL_CUSTODY_TOKEN")
    return CustodyClient(args.url, token, cafile=args.cafile)


def _cmd_init(args: Any) -> int:
    tokens = init_state(args.state_dir)
    print(f"PASS custodian state created in {args.state_dir}")
    print("These tokens are shown once and are not stored:")
    for role, token in tokens.items():
        print(f"{role}_token={token}")
    return _OK


def _cmd_serve(args: Any) -> int:
    stop = {signal.SIGTERM, signal.SIGINT}
    # Blocked before any thread exists, so that only sigwait below receives them.
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, stop)
    try:
        with Custodian(args.state_dir) as custodian:
            server = create_server(custodian, args.host, args.port, tls_cert=args.tls_cert,
                                   tls_key=args.tls_key, allow_remote_http=args.insecure_allow_remote_http)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                print(f"LISTENING {server.url}", flush=True)
                signal.sigwait(stop)
            finally:
                server.shutdown()
                server.server_close()
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)
    return _OK


def _cmd_commit(args: Any) -> int:
    result = _client(args).commit_file(args.ledger, args.ledger_id, batch=args.batch)
    added = result.entries - result.from_entries
    print(f"PASS committed {added} new entries; custodian now holds {result.entries} entries, "
          f"head {result.head[:16]}")
    return _OK


def _cmd_verify(args: Any) -> int:
    result = _client(args).verify_file(args.ledger, args.ledger_id)
    if args.format == "json":
        print(json.dumps(result.to_dict(), sort_keys=True))
    else:
        print(f"{'PASS' if result.ok else f'FAIL {result.reason}'} {result.path}: {result.message}")
        if result.ok:
            print(f"  {result.uncommitted_entries} later entries are not committed and not protected")
    return _OK if result.ok else _REFUSED


def _cmd_status(args: Any) -> int:
    doc = _client(args).latest(args.ledger_id)
    print(f"ledger_id={canonical_json(args.ledger_id)} entries={doc['entries']} head={doc['head']} "
          f"committed_at={doc.get('committed_at')}")
    return _OK


_COMMANDS = {"init": _cmd_init, "serve": _cmd_serve, "commit": _cmd_commit,
             "verify": _cmd_verify, "status": _cmd_status}


def run_command(args: Any) -> int:
    """Entry point used by ``decision_ledger.cli`` for ``adl custody``."""
    try:
        return _COMMANDS[args.custody_command](args)
    except (CustodyDivergedError, JournalIntegrityError, LedgerCorruptError) as exc:
        print(f"FAIL {exc}", file=sys.stderr)
        return _REFUSED
    except CustodyRequestError as exc:
        refused = exc.code in ("stale_base", "continuity", UNKNOWN_LEDGER)
        print(f"{'FAIL' if refused else 'ERROR'} {exc}", file=sys.stderr)
        return _REFUSED if refused else _ERROR
    except (LedgerError, ValueError) as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return _ERROR
