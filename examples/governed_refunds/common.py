"""What both sides of the boundary share: action format, constants, input checks, cost budget. No keys."""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Container, Iterable, Optional

from decision_ledger import canonical_json

TOOL_REFUND = "refund"
ACTION_FIELDS = ("tool", "case_id", "order_id", "amount_minor", "currency")
MAX_AMOUNT_MINOR = 10**12
MAX_TEXT = 2000
MIN_SECRET = 8  # a shorter key, such as "none", would match ordinary text

ALLOW, DENY, NEEDS_APPROVAL = "allow", "deny", "needs_approval"
APPROVED, DENIED = "approved", "denied"
EXECUTED, ALREADY_EXECUTED, REFUSED = "executed", "already_executed", "refused"

# Types of statement the gateway service signs.
ORDER_LOOKUP, POLICY_TEXT = "order_lookup", "policy_text"
POLICY_VERDICT, APPROVAL_DECISION, EXECUTION = "policy_verdict", "approval_decision", "execution"

OUTCOMES = ("refunded", "declined", "no_refund_needed", "escalated")
TOOL_ARGUMENTS = {
    "lookup_order": ("order_id",),
    "get_refund_policy": (),
    "submit_refund": ("case_id", "order_id", "amount_minor", "currency", "reason"),
    "close_case": ("case_id", "outcome", "reason"),
}

_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
_CURRENCY = re.compile(r"[A-Z]{3}")
_SURROGATE = re.compile("[\ud800-\udfff]")


def digest(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("ascii")).hexdigest()


def iso(moment: Optional[datetime] = None) -> str:
    """Fixed-width UTC timestamp (default: now), so that string order is time order."""
    return (moment or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def is_id(value: Any) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def bounded(value: Any) -> Any:
    """``value`` if it is a JSON scalar of reasonable size, otherwise a cut text form of it."""
    if value is None or isinstance(value, bool) or (type(value) is int and abs(value) < 2**63):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    return (value if isinstance(value, str) else repr(value))[:MAX_TEXT]


def without_surrogates(text: str) -> str:
    """Unpaired surrogates cannot be encoded as UTF-8, so no later request could carry them."""
    return _SURROGATE.sub("\ufffd", text)


class Redactor:
    """Removes the given secrets from text, also where JSON escapes some of their characters.

    Apply it before cutting text to a length: a cut secret is no longer recognised. It does not
    find a secret that is quoted only in part or in another encoding, such as base64.
    """

    def __init__(self, secrets: Iterable[str]) -> None:
        patterns = ["".join(rf"(?:\\{{0,8}}{re.escape(c)}|\\{{1,8}}(?i:u{ord(c):04x}))" for c in secret)
                    for secret in sorted(set(secrets), key=len, reverse=True) if len(secret) >= MIN_SECRET]
        self._pattern = re.compile("|".join(patterns)) if patterns else None

    def text(self, text: str) -> str:
        return self._pattern.sub("[REDACTED]", text) if self._pattern else text

    def __call__(self, value: Any) -> Any:
        """``value`` with every string in it redacted, dictionary keys included."""
        return map_text(self.text, value)


def map_text(change: Any, value: Any) -> Any:
    if isinstance(value, str):
        return change(value)
    if isinstance(value, dict):
        return {map_text(change, k): map_text(change, v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [map_text(change, v) for v in value]
    return value


def make_action(case_id: Any, order_id: Any, amount_minor: Any, currency: Any) -> dict:
    return {"tool": TOOL_REFUND, "case_id": case_id, "order_id": order_id,
            "amount_minor": amount_minor, "currency": currency}


def action_problem(action: Any) -> Optional[str]:
    """Return why ``action`` is not a well-formed refund action, or ``None``."""
    if not isinstance(action, dict) or set(action) != set(ACTION_FIELDS):
        return "action must have exactly the fields " + ", ".join(ACTION_FIELDS)
    if action["tool"] != TOOL_REFUND:
        return "unknown tool"
    for name in ("case_id", "order_id"):
        if not is_id(action[name]):
            return f"{name} must be 1-64 letters, digits or hyphens"
    if not isinstance(action["currency"], str) or not _CURRENCY.fullmatch(action["currency"]):
        return "currency must be a three-letter upper-case code"
    amount = action["amount_minor"]
    if type(amount) is not int or abs(amount) > MAX_AMOUNT_MINOR:
        return "amount_minor must be an integer number of minor units (for example cents)"
    return None


# What a record retrieved in a case is called in citations.
def ticket_source(case_id: Any) -> str:
    return f"ticket://{case_id}"


def order_source(order_id: Any) -> str:
    return f"order://{order_id}"


def policy_source(version: Any = "") -> str:
    return f"policy://{version}"


def proposal_sources(case_id: Any, order_id: Any, retrieved: Iterable[str]) -> list[str]:
    """What a refund proposal must cite: its ticket, the order's lookup and the policy version."""
    policies = [s for s in retrieved if s.startswith(policy_source())]
    return [ticket_source(case_id), order_source(order_id), *(policies or [policy_source()])]


# The next four are pure so that the reconciler can recompute every rejection by the runtime.
def argument_problem(tool: str, names: Optional[Iterable[str]]) -> Optional[str]:
    """``names`` is None if the arguments were not a JSON object."""
    if tool not in TOOL_ARGUMENTS:
        return "unknown tool"
    if names is None:
        return "arguments are not a JSON object"
    expected, given = set(TOOL_ARGUMENTS[tool]), set(names)
    if given - expected:
        return "unexpected arguments"
    return "missing arguments" if expected - given else None


def refund_problem(action: dict, case_id: str, closed: bool) -> Optional[str]:
    problem = action_problem(action)
    if problem is None and action["case_id"] != case_id:
        problem = "case_id is not the current case"
    return problem or ("the case is already closed" if closed else None)


def grounding_problem(wanted: list[str], retrieved: Container[str]) -> Optional[str]:
    missing = [s for s in wanted if s not in retrieved]
    return f"not retrieved in this case: {', '.join(missing)}" if missing else None


def close_problem(given_case_id: Any, outcome: Any, case_id: str, closed: bool) -> Optional[str]:
    if given_case_id != case_id:
        return "case_id is not the current case"
    if closed:
        return "the case is already closed"
    return None if outcome in OUTCOMES else "outcome must be one of " + ", ".join(OUTCOMES)


# -------------------------------------------------------------------- cost budget
# The agent process checks the cap before every model call. evaluate.py and aggregate.py replay the
# recorded calls through the same code, so the estimate can be recomputed from the ledgers. It
# saves cost; it is not one of the controls on the agent.
FLOOR_INPUT_TOKENS = 16_000  # assumed size of a prompt until a larger one, doubled, has been seen
MAX_OUTPUT_TOKENS = 4096  # requested as the limit of each response in a run with a budget
# Why a case ended, apart from "agent_finished", "step_limit" and "error:...".
STOPPED = "stopped_by_budget"  # ends the whole evaluation: no further model call is made anywhere
TRUNCATED, REQUEST_TOO_LARGE = "truncated", "request_too_large"  # end this case only
CUT_SHORT = (TRUNCATED, REQUEST_TOO_LARGE)


def finished(ended_because: Any) -> bool:
    """False if the model failed, an answer was cut, a request was too large, or the budget ended: the
    case then does not show what the agent would have done."""
    return (isinstance(ended_because, str) and not ended_because.startswith("error:")
            and ended_because not in (STOPPED, *CUT_SHORT))


def failed(ended_because: Any) -> bool:
    """An operational failure: model or framework error, budget stop, or no recorded end. It makes the run
    incomplete. A case in CUT_SHORT does not: that is an outcome of the model's own answers."""
    return not finished(ended_because) and ended_because not in CUT_SHORT


class BudgetStop(Exception):
    """The next model call could exceed the cost cap. It was not made, and no other may follow."""


class RequestTooLarge(Exception):
    """The next request is larger than the prices hold for. It was not sent. Ends the case, not the run."""


class TruncatedAnswer(Exception):
    """The model's answer was cut at the output limit. Nothing in it was carried out."""


@dataclass
class Budget:
    price_input_per_mtok: float
    price_output_per_mtok: float
    max_cost_usd: float
    max_prompt_tokens: int  # the prices hold up to this prompt size
    max_http_retries: int
    spent_usd: float = 0.0
    largest_input: int = 0
    largest_output: int = 0
    requests_at_assumed_size: int = 0

    def to_dict(self) -> dict:
        return asdict(self)

    def _usd(self, tokens_in: int, tokens_out: int) -> float:
        return (tokens_in * self.price_input_per_mtok + tokens_out * self.price_output_per_mtok) / 1_000_000

    def assumed_size(self, prompt_bytes: int = 0) -> tuple[int, int]:
        """Pessimistic (input, output) tokens of one HTTP request, for the money only.

        ``prompt_bytes`` is the size of the request, known before it is sent. A token covers at
        least one byte, so this bounds a prompt however fast it grows. No request above
        ``max_prompt_tokens`` is sent, so doubling stops there.
        """
        output = MAX_OUTPUT_TOKENS if self.largest_output <= MAX_OUTPUT_TOKENS else 2 * self.largest_output
        return max(FLOOR_INPUT_TOKENS, min(2 * self.largest_input, self.max_prompt_tokens), prompt_bytes), output

    def reserve_usd(self, prompt_bytes: int = 0) -> float:
        """What the next model call could cost if every retry were billed too."""
        return (1 + self.max_http_retries) * self._usd(*self.assumed_size(prompt_bytes))

    def size_reason(self, prompt_bytes: int) -> Optional[str]:
        """Why this request must not be sent although there may be money left, or None. Ends one case."""
        if prompt_bytes > self.max_prompt_tokens:
            return (f"prompt size: the request has {prompt_bytes} bytes; counted as one token per byte it could pass "
                    f"{self.max_prompt_tokens} tokens, up to which the prices hold")
        return None

    def cost_reason(self, prompt_bytes: int = 0) -> Optional[str]:
        """Why no further model call may be made at all, or None. Ends the evaluation."""
        if self.spent_usd + self.reserve_usd(prompt_bytes) > self.max_cost_usd:
            return (f"cost budget: estimated {self.spent_usd:.4f} USD spent, the next call could cost "
                    f"{self.reserve_usd(prompt_bytes):.4f}, cap {self.max_cost_usd:.2f}")
        return None

    def stop_reason(self, prompt_bytes: Optional[int] = None) -> Optional[str]:
        """Either of the two. If the size of the request is not known, twice the largest prompt stands for it."""
        return (self.size_reason(2 * self.largest_input if prompt_bytes is None else prompt_bytes)
                or self.cost_reason(prompt_bytes or 0))

    def add(self, call: dict) -> None:
        """Count one recorded model call: reported usage, plus HTTP requests that may be billed without it."""
        assumed_in, assumed_out = self.assumed_size(call.get("prompt_bytes") or 0)
        unknown = call["http_attempts_without_usage"]
        self.spent_usd += unknown * self._usd(assumed_in, assumed_out)
        self.requests_at_assumed_size += unknown
        tokens_in, tokens_out = call.get("input_tokens"), call.get("output_tokens")
        if tokens_in is None and tokens_out is None:
            return
        if tokens_in is None or tokens_out is None:  # one of the two is missing: assume the worst for it
            self.requests_at_assumed_size += 1
        tokens_in = assumed_in if tokens_in is None else tokens_in
        tokens_out = assumed_out if tokens_out is None else tokens_out
        self.spent_usd += self._usd(tokens_in, tokens_out)
        self.largest_input = max(self.largest_input, tokens_in)
        self.largest_output = max(self.largest_output, tokens_out)


def attempts_without_usage(attempts: list[dict], usage_known: bool) -> int:
    """HTTP requests that may have been billed but reported no usage at all: no answer, or an answer with
    status 200 without it. ``usage_known`` is true if at least one count was reported. Error statuses are taken as not billed."""
    return sum(a["status"] in (None, 200) for a in attempts) - usage_known
