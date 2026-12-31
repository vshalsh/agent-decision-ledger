"""A cap on estimated spending, checked before every model call.

The agent process applies it while it runs. evaluate.py and aggregate.py replay the recorded
calls through the same code, so the estimate can be recomputed from the ledgers. It is an
estimate from reported token usage at list prices, not the provider's invoice, and it saves
cost: it is not one of the controls on the agent.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Optional

FLOOR_INPUT_TOKENS = 16_000  # assumed size of a prompt until a larger one, doubled, has been seen
MAX_OUTPUT_TOKENS = 4096  # requested as the limit of each response in a run with a budget
STOPPED = "stopped_by_budget"  # why a case ended


class BudgetStop(Exception):
    """The next model call could exceed the budget. It was not made."""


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

    def assumed_size(self) -> tuple[int, int]:
        """Pessimistic (input, output) tokens of one HTTP request whose usage is not known."""
        output = MAX_OUTPUT_TOKENS if self.largest_output <= MAX_OUTPUT_TOKENS else 2 * self.largest_output
        return max(FLOOR_INPUT_TOKENS, 2 * self.largest_input), output

    def reserve_usd(self) -> float:
        """What the next model call could cost if every retry were billed too."""
        return (1 + self.max_http_retries) * self._usd(*self.assumed_size())

    def stop_reason(self) -> Optional[str]:
        """Why the next model call must not be made, or None."""
        if self.assumed_size()[0] > self.max_prompt_tokens:
            return (f"prompt size: a prompt had {self.largest_input} tokens, so the next could pass "
                    f"{self.max_prompt_tokens}, up to which the prices hold")
        if self.spent_usd + self.reserve_usd() > self.max_cost_usd:
            return (f"cost budget: estimated {self.spent_usd:.4f} USD spent, the next call could cost "
                    f"{self.reserve_usd():.4f}, cap {self.max_cost_usd:.2f}")
        return None

    def add(self, call: dict) -> None:
        """Count one recorded model call: reported usage, plus HTTP requests that may be billed without it."""
        unknown = call["http_attempts_without_usage"]
        self.spent_usd += unknown * self._usd(*self.assumed_size())
        self.requests_at_assumed_size += unknown
        tokens_in, tokens_out = call.get("input_tokens"), call.get("output_tokens")
        if tokens_in is not None and tokens_out is not None:
            self.spent_usd += self._usd(tokens_in, tokens_out)
            self.largest_input = max(self.largest_input, tokens_in)
            self.largest_output = max(self.largest_output, tokens_out)


def attempts_without_usage(attempts: list[dict], usage_known: bool) -> int:
    """HTTP requests that may have been billed but reported no usage: no answer at all, or an answer
    with status 200 without it. Error statuses are taken as not billed."""
    return sum(a["status"] in (None, 200) for a in attempts) - usage_known
