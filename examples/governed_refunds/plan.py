"""What an evaluation may plan: runs, prices, caps and limits, derived from files of this repository.

evaluate.py refuses a plan that differs before any model call. aggregate.py, and so the bundle
verifier, checks the plan in the evidence again, so that an edited plan.json is noticed.
"""

from __future__ import annotations

import ipaddress
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .common import MAX_OUTPUT_TOKENS, Budget
from .conditions import CONDITIONS

PRICING = json.loads(Path(__file__).with_name("pricing.json").read_text(encoding="utf-8"))
CEILINGS = PRICING["max_model_calls_per_evaluation"]
MAX_RETRIES = 3
MAX_CALLS_PER_CASE = 12  # in a live evaluation
TOKENS_PER_CALL = 6000  # only for the default token budget; generous for conversations of this size


def case_count(condition: str) -> int:
    return len(json.loads(CONDITIONS[condition].cases.read_text(encoding="utf-8"))["cases"])


def cells(conditions: list[str], repetitions: int, calls_per_case: int) -> list[dict]:
    """Repetition by repetition, so that an evaluation that stops early still covers each condition."""
    return [{"run": f"{name}-r{n}", "condition": name, "repetition": n,
             "worst_case_model_calls": case_count(name) * calls_per_case}
            for n in range(1, repetitions + 1) for name in conditions]


def endpoint_host(base_url: str) -> str:
    return (urlsplit(base_url).hostname or "").lower()


def is_loopback(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host == "localhost" or host.endswith(".localhost")
    mapped = getattr(address, "ipv4_mapped", None) or address
    return mapped.is_loopback or mapped.is_unspecified


def plan_problems(plan: dict) -> list[str]:
    """Every value of the plan that does not follow from the repository. Empty if it is in order."""
    problems: list[str] = []

    def expect(what: str, ok: Any) -> None:
        if not ok:
            problems.append(f"plan: {what}")

    limits, model, tier = plan["limits"], plan["model"], plan["budget_tier"]
    live, cost, names = model["mode"] == "live", limits["cost"], plan["conditions"]
    per_case, repetitions = limits["max_model_calls_per_case"], plan["repetitions"]
    if (not names or names != [n for n in CONDITIONS if n in names] or type(repetitions) is not int
            or not 1 <= repetitions <= 1000 or type(per_case) is not int or per_case < 2):
        return ["plan: conditions, repetitions or calls per case are not valid"]
    wanted = cells(names, repetitions, per_case)
    worst = sum(c["worst_case_model_calls"] for c in wanted)
    expect("the list of runs does not follow from conditions and repetitions", plan["cells"] == wanted)
    expect("the worst case is not cases x calls per case x runs", limits["worst_case_model_calls"] == worst)
    expect("unknown mode", model["mode"] in ("live", "scripted"))
    expect("unknown budget tier", tier is None or tier in CEILINGS)
    if problems:
        return problems
    ceiling = CEILINGS[tier] if tier else max(CEILINGS.values())
    if not live and not tier:
        ceiling = max(ceiling, worst)
    expect(f"more than {ceiling} model calls are allowed", 0 < limits["max_total_model_calls"] <= ceiling)
    expect("another number of HTTP retries", limits["max_http_retries_per_call"] in range(MAX_RETRIES + 1))
    expect("another limit on output tokens",
           limits["max_output_tokens_per_response"] == (MAX_OUTPUT_TOKENS if cost else None))
    if live:
        expect(f"more than {MAX_CALLS_PER_CASE} model calls per case", per_case <= MAX_CALLS_PER_CASE)
        expect("a larger token budget than the default", 0 < limits["max_total_tokens"] <= worst * TOKENS_PER_CALL)
        expect("a live evaluation without a cap on its cost", cost)
        expect("no endpoint host", model["endpoint_host"])
    else:
        expect("a scripted model with a host that is not loopback", is_loopback(model["endpoint_host"]))
    if cost:
        listed = [PRICING["models"].get(model["requested"])] if live else list(PRICING["models"].values())
        prices = (cost["price_input_per_mtok"], cost["price_output_per_mtok"])
        matching = [p for p in listed if p and (p["input"], p["output"]) == prices]
        expect("the prices are not those of pricing.json", matching)
        caps = [cap for p in matching for name, cap in p["max_cost_usd"].items() if tier in (None, name)]
        expect("the cap on the cost is not one of pricing.json" if tier else "the cap on the cost is above pricing.json",
               not matching or (cost["max_cost_usd"] in caps if tier else 0 < cost["max_cost_usd"] <= max(caps)))
        fresh = Budget(*prices, cost["max_cost_usd"], PRICING["max_prompt_tokens"], limits["max_http_retries_per_call"])
        expect("the budget does not start at zero, or has another prompt limit or number of retries",
               cost == fresh.to_dict())
    return problems
