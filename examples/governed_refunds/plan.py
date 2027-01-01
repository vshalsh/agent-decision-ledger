"""What an evaluation may plan: runs, prices, caps and limits, derived from files of this repository.

evaluate.py refuses a plan that differs before any model call. aggregate.py, and so the bundle
verifier, checks the plan in the evidence again, so that an edited plan.json is noticed.
"""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import unicodedata
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from .common import MAX_OUTPUT_TOKENS, Budget
from .conditions import CONDITIONS

PRICING = json.loads(Path(__file__).with_name("pricing.json").read_text(encoding="utf-8"))
CEILINGS = PRICING["max_model_calls_per_evaluation"]
MAX_RETRIES = 3
MAX_CALLS_PER_CASE = 12  # in a live evaluation, except where the condition has its own bound
TOKENS_PER_CALL = 6000  # only for the default token budget; generous for conversations of this size


def case_count(condition: str) -> int:
    return len(json.loads(CONDITIONS[condition].cases.read_text(encoding="utf-8"))["cases"])


def calls_per_case(condition: str, default: int) -> int:
    """The bound on model calls per case: the condition's own, or that of the evaluation."""
    return CONDITIONS[condition].max_calls or default


def own_bounds(conditions: list[str]) -> dict:
    """An entry for the plan's limits if a condition has its own bound. Plans without one are as before."""
    bounds = {name: CONDITIONS[name].max_calls for name in conditions if CONDITIONS[name].max_calls}
    return {"max_model_calls_per_case_in": bounds} if bounds else {}


def cells(conditions: list[str], repetitions: int, default_calls: int) -> list[dict]:
    """Repetition by repetition, so that an evaluation that stops early still covers each condition."""
    return [{"run": f"{name}-r{n}", "condition": name, "repetition": n,
             "worst_case_model_calls": case_count(name) * calls_per_case(name, default_calls)}
            for n in range(1, repetitions + 1) for name in conditions]


def endpoint_host(base_url: str) -> str:
    return (urlsplit(base_url).hostname or "").lower()


# Private, shared and link-local ranges. Listed, because ipaddress.is_private differs between Python versions.
LOCAL_NETWORKS = [ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16", "fc00::/7", "fe80::/10")]


def _address(host: str) -> Any:
    """The address a client connects to if ``host`` is a literal, or None if it is a name.

    Resolvers also accept the old forms of inet_aton: 127.1, 2130706433, 0x7f000001, 0177.0.0.1.
    """
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if not re.fullmatch(r"[0-9a-fx.]+", host):
            return None
        try:
            address = ipaddress.IPv4Address(socket.inet_aton(host))
        except (OSError, ValueError):
            return None
    return getattr(address, "ipv4_mapped", None) or address


def _plain(host: str) -> str:
    """As a client reads it: full-width characters folded, lower case, without the root's trailing dot."""
    return unicodedata.normalize("NFKC", host).replace("\u3002", ".").lower().removesuffix(".")


def is_loopback(host: str) -> bool:
    host = _plain(host)
    address = _address(host)
    if address is None:
        return host == "localhost" or host.endswith(".localhost")
    return address.is_loopback or address.is_unspecified


def not_live(host: str) -> Optional[str]:
    """Where the endpoint is if it cannot be a provider's: on this machine or in a private network. No name
    is looked up, so a name that leads there is not recognised; --require-live-endpoint covers that."""
    if is_loopback(host):
        return "on the same machine (loopback)"
    address = _address(_plain(host))
    if address is not None and any(address in network for network in LOCAL_NETWORKS):
        return "at a private or link-local address"
    return None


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
    expect("the bounds on calls per case are not those of the conditions",
           {k: v for k, v in limits.items() if k == "max_model_calls_per_case_in"} == own_bounds(names))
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
