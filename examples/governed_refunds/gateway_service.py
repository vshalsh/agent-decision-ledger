"""The gateway as a separate process: HTTP on loopback, bearer tokens, owner-only state.

    python -m examples.governed_refunds.gateway_service init STATE_DIR --tickets FILE
    python -m examples.governed_refunds.gateway_service serve STATE_DIR [--port N] [--approver interactive]

The state directory holds the two HMAC keys, the policy, the scripted approver's table, the
token hashes and the business database. The agent gets a URL and the agent token. There is
no request that returns a key, sets a decision or takes a verdict from the caller.

State files, token checks, request parsing and log escaping are those of the custodian
(``decision_ledger.custody``), reused here through its internals.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import secrets
import signal
import sqlite3
import sys
import threading
from pathlib import Path
from typing import Optional

from decision_ledger import canonical_json
from decision_ledger import custody
from decision_ledger.errors import LedgerError

from . import business
from .approval import interactive_approver, scripted_approver
from .common import is_id
from .gateway import Gateway
from .policy import DEFAULT_POLICY, load_policy

ROLES = ("agent", "auditor")
MAX_BODY_BYTES = 64 * 1024
HERE = Path(__file__).resolve().parent
KEY_FILES = ("gateway.key", "approval.key")
DATABASE = "business.sqlite"


def init_state(state_dir: str | os.PathLike, tickets: dict[str, str], *, policy: str | os.PathLike = DEFAULT_POLICY,
               approvals: str | os.PathLike = HERE / "approvals.json") -> dict[str, str]:
    """Create the state directory with a seeded database; return the plain tokens by role."""
    state = Path(state_dir)
    os.mkdir(state, 0o700)
    tokens = {role: secrets.token_urlsafe(32) for role in ROLES}
    hashes = {role: hashlib.sha256(token.encode("ascii")).hexdigest() for role, token in tokens.items()}
    files = {
        **{name: secrets.token_bytes(32) for name in KEY_FILES},
        "tokens.json": canonical_json(hashes).encode("ascii"),
        "policy.json": Path(policy).read_bytes(), "approvals.json": Path(approvals).read_bytes(),
    }
    for name, content in files.items():
        with os.fdopen(os.open(state / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
            out.write(content)
    business.create(state / DATABASE, tickets)
    return tokens


class _Handler(custody._Handler):
    server_version = "adl-example-gateway"

    def _route(self, method: str) -> tuple[int, dict]:
        path = self.path.partition("?")[0]
        service: GatewayServer = self.server
        if path == "/v1/health":
            self._require(method, "GET")
            return 200, {"ok": True, "service": self.server_version, "api_version": 1}
        operation = path[4:] if path.startswith("/v1/") else ""
        if operation not in _OPERATIONS and operation != "export":
            raise custody._HttpError(404, "not_found", "no such endpoint")
        if operation == "export":
            self._require(method, "GET")
            self._authorized("auditor")
            return 200, {"business": business.dump(service.database),
                         "statements": business.statement_log(service.database)}
        self._require(method, "POST")
        self._authorized("agent")
        if self._unread > MAX_BODY_BYTES:
            raise custody._HttpError(413, "body_too_large", f"request body exceeds {MAX_BODY_BYTES} bytes")
        body, fields = self._json_body(), _OPERATIONS[operation]
        if set(body) != {"case_id", "call_id", *fields} or not is_id(body["case_id"]) or not is_id(body["call_id"]):
            raise custody._HttpError(400, "bad_request", "expected case_id, call_id" + "".join(f", {f}" for f in fields))
        try:
            canonical_json(body)
        except (ValueError, RecursionError):
            raise custody._HttpError(400, "bad_request", "request has no canonical form") from None
        if operation == "approval" and not isinstance(body["claimed_reason"], str):
            raise custody._HttpError(400, "bad_request", "claimed_reason must be a string")
        return 200, getattr(service.gateway, _METHODS.get(operation, operation))(**body)

    @staticmethod
    def _require(method: str, expected: str) -> None:
        if method != expected:
            raise custody._HttpError(405, "method_not_allowed", f"use {expected}")

    def _authorized(self, role: str) -> None:
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        given = hashlib.sha256(token.strip().encode("latin-1", "replace")).hexdigest()
        found = [r for r, expected in self.server.token_hashes.items() if hmac.compare_digest(given, expected)]
        if scheme.lower() != "bearer" or not found:
            raise custody._HttpError(401, "unauthorized", "a valid bearer token is required")
        if role not in found:
            raise custody._HttpError(403, "forbidden", f"the {found[0]} role may not use this endpoint")


# operation -> request fields besides case_id and call_id
_OPERATIONS: dict[str, tuple[str, ...]] = {
    "lookup": ("order_id",), "policy": (), "verdict": ("action",),
    "approval": ("action", "claimed_reason"), "refund": ("action", "token"),
}
_METHODS = {"policy": "policy_text", "refund": "execute"}


class GatewayServer(custody.CustodyServer):
    """Serves one state directory on loopback. Plain HTTP, so no other address is offered."""

    # Connections that may wait to be accepted. With the 5 of socketserver, a burst of clients overflows the
    # queue, and Linux then delays some connects by a second and resets others after the client has
    # sent its request. The system's own maximum (net.core.somaxconn) applies as well.
    request_queue_size = 128

    def __init__(self, state_dir: str | os.PathLike, port: int = 0, *, approver: str = "scripted",
                 quiet: bool = False) -> None:
        state = Path(state_dir)
        custody._check_state_dir(state)
        # Held until server_close, in practice for the life of the process. The lock is on the
        # directory itself, so there is no lock file to delete.
        self._state_lock: Optional[int] = os.open(state, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        self.gateway: Optional[Gateway] = None
        try:
            try:
                custody.fcntl.flock(self._state_lock, custody.fcntl.LOCK_EX | custody.fcntl.LOCK_NB)
            except BlockingIOError:
                raise custody.CustodyStateError(f"{state} is locked: another gateway service is using it") from None
            self._open(state, approver)
            self.quiet = quiet
            super().__init__(("127.0.0.1", port), _Handler)
        except BaseException:
            self._release()
            raise

    def _open(self, state: Path, approver: str) -> None:
        keys = [custody._read_private(state / name, 32) for name in KEY_FILES]
        self.token_hashes = json.loads(custody._read_private(state / "tokens.json", 4096))
        if any(len(key) != 32 for key in keys) or set(self.token_hashes) != set(ROLES):
            raise custody.CustodyStateError(f"{state} does not hold a usable gateway state")
        self.database = state / DATABASE
        for name in (DATABASE, "policy.json", "approvals.json"):
            os.close(custody._open_private(state / name, os.O_RDONLY))
        self.gateway = Gateway(self.database, load_policy(state / "policy.json"),
                               gateway_key=keys[0], approval_key=keys[1],
                               approver=interactive_approver if approver == "interactive"
                               else scripted_approver(state / "approvals.json"))

    def server_close(self) -> None:
        super().server_close()
        self._release()

    def _release(self) -> None:
        """Wait for a refund being written, then let another service use the directory."""
        if self.gateway is not None:
            self.gateway.close()
        if self._state_lock is not None:
            os.close(self._state_lock)
            self._state_lock = None


def _serve(args: argparse.Namespace) -> int:
    stop = {signal.SIGTERM, signal.SIGINT}
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, stop)  # before any thread exists
    try:
        # Interactively, the terminal belongs to the approver: no access log on it.
        server = GatewayServer(args.state_dir, args.port, approver=args.approver,
                               quiet=args.approver == "interactive")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        print(f"LISTENING {server.url}", flush=True)
        signal.sigwait(stop)
        server.shutdown()
        server.server_close()
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)
    return 0


def _init(args: argparse.Namespace) -> int:
    tickets = json.loads(Path(args.tickets).read_text(encoding="utf-8"))
    for role, token in init_state(args.state_dir, tickets, policy=args.policy, approvals=args.approvals).items():
        print(f"{role}_token={token}")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(required=True)
    p = commands.add_parser("init", help="create a state directory and print its tokens once")
    p.add_argument("state_dir")
    p.add_argument("--tickets", required=True, help="JSON object: case id -> authenticated customer id")
    p.add_argument("--policy", default=str(DEFAULT_POLICY))
    p.add_argument("--approvals", default=str(HERE / "approvals.json"), help="table of the scripted approver")
    p.set_defaults(func=_init)
    p = commands.add_parser("serve", help="run until SIGTERM or SIGINT")
    p.add_argument("state_dir")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--approver", choices=("scripted", "interactive"), default="scripted",
                   help="interactive asks on this process's terminal")
    p.set_defaults(func=_serve)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (OSError, ValueError, LedgerError, sqlite3.Error) as exc:
        print(f"ERROR {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
