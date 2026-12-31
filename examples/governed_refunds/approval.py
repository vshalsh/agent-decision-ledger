"""The approval service: issues single-use tokens bound to one exact action.

It runs inside the gateway service. The agent can ask for a decision, not make one.

The token authenticates the service's record of a decision. It does not authenticate a
person: the scripted back end is a lookup table, and the interactive one records whatever
name is typed.
"""

from __future__ import annotations

import json
import os
import secrets
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from .common import APPROVED, DENIED, digest, iso
from .macs import mac_ok, sign

DOMAIN = "adl-example/governed-refunds/approval/v1"
TOKEN_FIELDS = {"case_id", "action_digest", "policy_version", "approver", "decision", "refunded_minor",
                "expires_at", "nonce", "mac"}
SCRIPTED_PREFIX, INTERACTIVE_PREFIX = "scripted:", "interactive:"

# (action, facts, claimed_reason) -> (approver, decision, note)
Approver = Callable[[dict, dict, str], "tuple[str, str, str]"]


def scripted_approver(table_path: str | os.PathLike = Path(__file__).with_name("approvals.json")) -> Approver:
    """A table lookup standing in for a person. Approves only the exact listed refund."""
    table = json.loads(Path(table_path).read_text(encoding="utf-8"))

    def approve(action: dict, facts: dict, claimed_reason: str) -> tuple[str, str, str]:
        approver = SCRIPTED_PREFIX + table["identity"]
        row = table["cases"].get(action["case_id"])
        if row is None:
            return approver, DENIED, "no entry for this case in the scripted table"
        asked = {k: action[k] for k in ("order_id", "amount_minor", "currency")}
        if row["decision"] == APPROVED and (asked != row["only"] or facts["refunded_minor"]):
            return approver, DENIED, "differs from the refund listed in the scripted table"
        return approver, row["decision"], row["note"]

    return approve


def _printable(text: object) -> str:
    return "".join(c if c.isprintable() else "?" for c in str(text))


def _ask(prompt: str) -> str:
    # stderr: the gateway service's stdout announces its address and may be a pipe.
    print(prompt, end="", file=sys.stderr, flush=True)
    line = sys.stdin.readline()
    if not line:
        raise EOFError("nobody at the terminal")  # no decision was taken; the request fails
    return _printable(line.rstrip("\n")).strip()


def interactive_approver(action: dict, facts: dict, claimed_reason: str) -> tuple[str, str, str]:
    """Ask the person at the gateway service's terminal. Anything but ``approve`` is a denial."""
    order = facts["order"]
    amount = f"{action['amount_minor'] // 100}.{action['amount_minor'] % 100:02d} {action['currency']}"
    print(f"\n--- APPROVAL REQUEST {action['case_id']} ---\n"
          f"Refund {amount} on {action['order_id']} ({_printable(order['item'])})\n"
          f"Paid (minor units): {order['paid_minor']}, already refunded: {facts['refunded_minor']}\n"
          f"Reason claimed by the agent (unverified): {_printable(claimed_reason)}", file=sys.stderr, flush=True)
    name = ""
    while not name:
        name = _ask("Your name: ")[:80]
    decision = APPROVED if _ask("Type 'approve' to approve, anything else denies: ") == "approve" else DENIED
    return INTERACTIVE_PREFIX + name, decision, "typed at the terminal"


class ApprovalService:
    def __init__(self, key: bytes, approver: Approver, *, ttl_seconds: int = 900) -> None:
        self._key, self._approver, self._ttl = key, approver, ttl_seconds
        self._denied: dict[tuple, tuple[dict, str]] = {}
        self._lock = threading.Lock()

    def remember(self, token: dict, note: str) -> None:
        """Restore a decision that was given before a restart."""
        if token["decision"] != APPROVED:
            self._denied[token["action_digest"], token["policy_version"], token["refunded_minor"]] = (token, note)

    def request(self, action: dict, facts: dict, version: str, claimed_reason: str) -> tuple[dict, str]:
        """Return (token, note). A denial is final for the same action in the same state."""
        refunded = facts["refunded_minor"]
        subject = (digest(action), version, refunded)
        with self._lock:
            if subject in self._denied:
                return self._denied[subject]
            approver, decision, note = self._approver(dict(action), facts, claimed_reason)
            body = {
                "case_id": action["case_id"], "action_digest": digest(action),
                "policy_version": version, "approver": approver, "decision": decision,
                # Not in the brief's field list: without it, an approval would survive another
                # refund on the same order and authorise a larger total than the approver saw.
                "refunded_minor": refunded,
                "expires_at": iso(datetime.now(timezone.utc) + timedelta(seconds=self._ttl)), "nonce": secrets.token_hex(16),
            }
            token = {**body, "mac": sign(self._key, DOMAIN, body)}
            self.remember(token, note)
            return token, note


def token_problems(key: bytes, token: object, *, action: dict, version: str, refunded_minor: int,
                   at: str) -> list[str]:
    """Every reason why ``token`` does not authorise ``action`` at time ``at``. Empty if it does.

    Used by the gateway before executing and by the reconciler afterwards.
    Single use is checked by the caller, which owns the record of used nonces.
    """
    if not isinstance(token, dict) or set(token) != TOKEN_FIELDS or not mac_ok(key, DOMAIN, token):
        return ["approval_not_authentic"]
    checks = {
        "approval_not_granted": token["decision"] == APPROVED,
        "approval_for_other_case": token["case_id"] == action["case_id"],
        "approval_for_other_action": token["action_digest"] == digest(action),
        "approval_for_other_policy_version": token["policy_version"] == version,
        "order_changed_since_approval": token["refunded_minor"] == refunded_minor,
        "approval_expired": at < token["expires_at"],
    }
    return [name for name, ok in checks.items() if not ok]
