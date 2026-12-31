"""The agent's only access to the gateway service: a URL and a token."""

from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.request
from typing import Any, Optional

from .common import MAX_TEXT


class GatewayError(Exception):
    """The gateway did not give a usable answer. The run must stop: evidence may be missing."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would forward the bearer token to the redirect target."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class GatewayClient:
    """Sends requests and measures each round trip. Ignores proxy settings and redirects.

    It cannot check the MAC on an answer, because the agent does not hold the key.
    """

    def __init__(self, url: str, token: str, timeout: float = 30.0) -> None:
        self._url, self._token, self._timeout = url.rstrip("/"), token, timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        self.round_trips: list[dict] = []

    def _call(self, operation: str, body: Optional[dict] = None) -> dict:
        request = urllib.request.Request(
            f"{self._url}/v1/{operation}", data=None if body is None else json.dumps(body).encode("ascii"),
            headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"})
        start = time.perf_counter()
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            with exc:
                detail = exc.read(MAX_TEXT).decode("ascii", "replace").strip()
            raise GatewayError(f"gateway answered {exc.code} to {operation}: {detail}") from None
        except (OSError, http.client.HTTPException) as exc:
            raise GatewayError(f"gateway unreachable during {operation}: {exc}") from exc
        self.round_trips.append({"operation": operation, "seconds": time.perf_counter() - start})
        try:
            answer = json.loads(raw)
        except ValueError as exc:
            raise GatewayError(f"gateway answer to {operation} is not JSON") from exc
        if not isinstance(answer, dict):
            raise GatewayError(f"gateway answer to {operation} is not an object")
        return answer

    def _statement(self, operation: str, case_id: str, call_id: str, **fields: Any) -> dict:
        answer = self._call(operation, {"case_id": case_id, "call_id": call_id, **fields})
        if (answer.get("case_id"), answer.get("call_id")) != (case_id, call_id) or not isinstance(answer.get("body"), dict):
            raise GatewayError(f"gateway answer to {operation} is not about this call")
        return answer

    def lookup(self, case_id: str, call_id: str, order_id: Any) -> dict:
        return self._statement("lookup", case_id, call_id, order_id=order_id)

    def policy(self, case_id: str, call_id: str) -> dict:
        return self._statement("policy", case_id, call_id)

    def verdict(self, case_id: str, call_id: str, action: dict) -> dict:
        return self._statement("verdict", case_id, call_id, action=action)

    def approval(self, case_id: str, call_id: str, action: dict, claimed_reason: str) -> dict:
        return self._statement("approval", case_id, call_id, action=action, claimed_reason=claimed_reason)

    def refund(self, case_id: str, call_id: str, action: dict, token: Optional[dict]) -> dict:
        return self._statement("refund", case_id, call_id, action=action, token=token)

    def export(self) -> dict:
        """Business data and statement log (auditor token)."""
        return self._call("export")
