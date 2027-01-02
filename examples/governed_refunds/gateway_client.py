"""The agent's only access to the gateway service: a URL and a token.

Only the opening of a connection is tried again, a few times: nothing has been sent by then, so the
gateway cannot have seen the request. A connection that breaks later is an error at once. Repeating
``refund`` would not pay twice, because the gateway's idempotency key is the digest of the action, and
the other operations change no business data. But the gateway logs a signed statement for each
request it handles, so after a blind repeat its log would hold an answer that the agent never
recorded, and the reconciler would rightly report it. No operation is idempotent in that sense.
"""

from __future__ import annotations

import http.client
import json
import random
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


CONNECT_ATTEMPTS = 5
CONNECT_BACKOFF_SECONDS = 0.05  # doubled each time, less up to half of it at random; 0.75 s in all at most


class _Connection(http.client.HTTPConnection):
    """Tries again if the connection is turned down. A connect that timed out has had its time."""

    def __init__(self, *args: Any, failures: list[str], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._failures = failures

    def connect(self) -> None:
        for attempt in range(CONNECT_ATTEMPTS):
            try:
                return super().connect()
            except (ConnectionRefusedError, ConnectionResetError, ConnectionAbortedError) as exc:
                self._failures.append(type(exc).__name__)
                if attempt == CONNECT_ATTEMPTS - 1:
                    raise
            time.sleep(CONNECT_BACKOFF_SECONDS * 2 ** attempt * random.uniform(0.5, 1))


class _Http(urllib.request.HTTPHandler):
    def http_open(self, request: urllib.request.Request) -> Any:
        return self.do_open(_Connection, request, failures=request.connect_failures)


class GatewayClient:
    """Sends requests and measures each round trip. Ignores proxy settings and redirects.

    It cannot check the MAC on an answer, because the agent does not hold the key.
    """

    def __init__(self, url: str, token: str, timeout: float = 30.0) -> None:
        self._url, self._token, self._timeout = url.rstrip("/"), token, timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect(), _Http())
        self.round_trips: list[dict] = []

    def _call(self, operation: str, body: Optional[dict] = None) -> dict:
        request = urllib.request.Request(
            f"{self._url}/v1/{operation}", data=None if body is None else json.dumps(body).encode("ascii"),
            headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"})
        request.connect_failures = failures = []
        start = time.perf_counter()
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            with exc:
                detail = exc.read(MAX_TEXT).decode("ascii", "replace").strip()
            after = f" after {len(failures)} failed connects" if failures else ""
            raise GatewayError(f"gateway answered {exc.code} to {operation}{after}: {detail}") from None
        except (OSError, http.client.HTTPException) as exc:
            phase = f"no connection in {CONNECT_ATTEMPTS} attempts" if len(failures) == CONNECT_ATTEMPTS else \
                f"not sent again, failed connects before: {len(failures)}"
            raise GatewayError(f"gateway unreachable during {operation}: {type(exc).__name__}: {exc} "
                               f"after {time.perf_counter() - start:.2f} s ({phase})") from exc
        trip = {"operation": operation, "seconds": time.perf_counter() - start}
        self.round_trips.append({**trip, "failed_connects": failures} if failures else trip)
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
