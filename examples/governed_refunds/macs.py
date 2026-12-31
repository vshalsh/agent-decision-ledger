"""Domain-separated HMACs. Used by the gateway service and the reconciler, never by the agent."""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

from decision_ledger import canonical_json


def sign(key: bytes, domain: str, body: dict) -> str:
    """HMAC-SHA256 over ``domain`` NUL canonical JSON of ``body`` (which excludes ``mac``)."""
    message = domain.encode("ascii") + b"\x00" + canonical_json(body).encode("ascii")
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def mac_ok(key: bytes, domain: str, signed: Any) -> bool:
    if not isinstance(signed, dict) or not isinstance(signed.get("mac"), str):
        return False
    body = {k: v for k, v in signed.items() if k != "mac"}
    try:
        return hmac.compare_digest(sign(key, domain, body).encode(), signed["mac"].encode("utf-8", "replace"))
    except (TypeError, ValueError):
        return False
