"""Run a matrix of conditions and repetitions for one model, then aggregate and bundle.

    python -m examples.governed_refunds.evaluate --model scripted --conditions all --repetitions 3
    ADL_LLM_BASE_URL=... ADL_LLM_API_KEY=... ADL_LLM_MODEL=... \\
        python -m examples.governed_refunds.evaluate --model live --conditions all --repetitions 3 \\
        --price-input-per-mtok 2 --price-output-per-mtok 10 --max-cost-usd 9

Each run is a complete, independent run of ``run.py`` with new services, keys, database and
ledger, in ``OUT/runs/CONDITION-rN``. The approver is always the scripted table.

Budgets are fixed before the first model call and written to ``plan.json``. A run starts only
if its worst case (cases times calls per case) still fits below ``--max-total-model-calls``, so
the limit is never exceeded. Tokens are known only after a run: ``--max-total-tokens`` stops
the evaluation after the run that exceeds it.

``--max-cost-usd`` with the two prices, required for a live evaluation, is checked before every
model call, also within a run (see Budget in common.py). When it stops a run, no further call is
made anywhere. A single request that is too large to send ends only its case. ``--plan`` prints runs, limits and expected cost
and needs neither a key nor installed packages.

Exit code 0: all planned runs were made and every check holds. 1: a check failed. 2: usage or
operational error, or the evaluation is incomplete. What exists is aggregated and bundled in
every case.
"""

from __future__ import annotations

import argparse
import importlib.util
import contextlib
import json
import os
import secrets
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, BinaryIO, Iterator, Optional

from . import aggregate, evidence, isolation, provenance, run, scripted_model
from .bundle import BUNDLE, MANIFEST, create
from .conditions import CONDITIONS, GROUPS
from .common import (FLOOR_INPUT_TOKENS, MAX_OUTPUT_TOKENS, REQUEST_TOO_LARGE, STOPPED, TRUNCATED, Budget, Redactor, failed,
                     finished, iso)
from .plan import (CEILINGS, MAX_CALLS_PER_CASE, MAX_RETRIES, PRICING, TOKENS_PER_CALL, calls_per_case, case_count, cells,
                   endpoint_host, not_live, own_bounds, plan_problems)
from .reconcile import load_abnormal_end, load_ledger

MIN_API_KEY = 12  # the workflow checks the same
CONSOLE = "console"  # what the runs printed; not in the bundle


CHOICES = "; ".join(f"'{group}' ({', '.join(names)})" for group, names in GROUPS.items()) + "; or names joined by '+'"


def _conditions(text: str) -> list[str]:
    names = list(GROUPS.get(text) or text.split("+"))
    if len(set(names)) != len(names) or not set(names) <= set(CONDITIONS):
        raise argparse.ArgumentTypeError(CHOICES)
    return [name for name in CONDITIONS if name in names]


def _amount(text: str) -> float:
    if not 0 < float(text) < 1e6:  # also refuses nan
        raise argparse.ArgumentTypeError("must be a positive number")
    return float(text)


def _positive(text: str) -> int:
    if int(text) < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return int(text)


def make_plan(args: argparse.Namespace) -> dict:
    mode, _, script = args.model.partition(":")
    planned = cells(args.conditions, args.repetitions, args.max_model_calls)
    worst = sum(c["worst_case_model_calls"] for c in planned)
    ceiling = CEILINGS.get(args.budget_tier, max(CEILINGS.values()) if mode == "live" else worst)
    return {
        "format": aggregate.FORMAT, "evaluation_id": secrets.token_hex(16), "created_at": iso(), "git": run._git(),
        "model": {"mode": mode, "requested": os.environ["ADL_LLM_MODEL"].strip() if mode == "live" else
                  f"scripted:{script or 'default'}",
                  "endpoint_host": endpoint_host(os.environ["ADL_LLM_BASE_URL"].strip()) if mode == "live" else "127.0.0.1",
                  "made_up_usage_per_call": None if mode == "live" or not args.scripted_usage else list(args.scripted_usage)},
        "conditions": args.conditions, "repetitions": args.repetitions,
        "isolation": "separate_users" if args.separate_users else "same_user",
        "budget_tier": args.budget_tier,
        "limits": {"max_model_calls_per_case": args.max_model_calls, **own_bounds(args.conditions), "worst_case_model_calls": worst,
                   "max_total_model_calls": min(worst, ceiling) if args.max_total_model_calls is None else args.max_total_model_calls,
                   "max_total_tokens": worst * TOKENS_PER_CALL if args.max_total_tokens is None else
                   args.max_total_tokens,
                   "max_http_retries_per_call": args.max_http_retries,
                   "max_output_tokens_per_response": None if args.max_cost_usd is None else MAX_OUTPUT_TOKENS,
                   "start_no_run_after_minutes": args.stop_after_minutes,
                   "cost": None if args.max_cost_usd is None else Budget(
                       args.price_input_per_mtok, args.price_output_per_mtok, args.max_cost_usd,
                       args.max_prompt_tokens, args.max_http_retries).to_dict()},
        "cells": planned,
    }


def _write_redacted(source: BinaryIO, log: BinaryIO) -> None:
    """Copy lines from a pipe to ``log`` until all writers have closed it, without the credentials.

    Only redacted text reaches the disk, so a kill cannot leave a credential there. It can lose what is
    still in the pipe. The agent process redacts what it prints; a traceback of another part does not.
    """
    secrets_: set[str] = {os.environ.get("ADL_LLM_API_KEY", "").strip()}
    redact = Redactor(secrets_)
    with source, log:
        for line in source:  # whole lines: a credential cut in two would not be recognised
            if not secrets_.issuperset(run.credentials):
                secrets_.update(run.credentials)
                redact = Redactor(secrets_)
            with contextlib.suppress(OSError):  # disk full: read on, or the writers would block
                log.write(redact.text(line.decode("utf-8", "backslashreplace")).encode("utf-8"))


@contextlib.contextmanager
def _output_to(path: Path) -> Iterator[None]:
    """Send everything that a run and its processes print to a file, through ``_write_redacted``.

    It can hold text that the model wrote or an exception that quotes the endpoint. In the workflow
    this process's own output is public before the search for the API key.
    """
    path.parent.mkdir(exist_ok=True)
    target = path.open("ab", buffering=0)
    sys.stdout.flush()
    sys.stderr.flush()
    saved = os.dup(1), os.dup(2)
    source, sink = os.pipe()
    writer = threading.Thread(target=_write_redacted, args=(os.fdopen(source, "rb"), target), daemon=True)
    writer.start()
    try:
        with open(sink, "w", encoding="utf-8", errors="backslashreplace", buffering=1) as log:
            os.dup2(log.fileno(), 1)
            os.dup2(log.fileno(), 2)
            with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
                yield
    finally:
        for number, copy in zip((1, 2), saved):
            os.dup2(copy, number)
            os.close(copy)
        writer.join(timeout=30)  # ends when no process of the run holds the pipe any more


def _one_run(args: argparse.Namespace, plan: dict, cell: dict, out: Path, budget: Optional[Budget]
             ) -> tuple[int, dict, Optional[str]]:
    """Make one run. Return its exit code, its recorded usage and a reason to stop, if there is one.

    Its recorded calls are added to ``budget``, as the agent process did with its own copy.
    """
    command = ["--model", args.model, "--condition", cell["condition"], "--out", str(out),
               "--cell", json.dumps(aggregate.place(plan, cell)),
               "--max-model-calls", str(calls_per_case(cell["condition"], args.max_model_calls)), "--max-http-retries", str(args.max_http_retries),
               "--scripted-usage", ",".join(map(str, args.scripted_usage)) if args.scripted_usage else "none",
               *(["--budget", json.dumps(budget.to_dict())] if budget else []),
               *["--separate-users"] * args.separate_users]
    reason = None
    try:
        with _output_to(out.parent.parent / CONSOLE / f"{cell['run']}.log"):
            code = run.main(command)
    except Exception as exc:  # noqa: BLE001 - keep and report what the other runs produced
        code, reason = 2, f"{cell['run']} failed: {type(exc).__name__}"
    try:
        entries, _ = load_ledger(out / "ledger.jsonl")
        used = aggregate.usage(entries)
        for call in aggregate.model_calls(entries) if budget else []:
            budget.add(call)
        if not (out / "run.json").is_file() or load_abnormal_end(out / "run.json"):
            reason = reason or f"{cell['run']} ended abnormally"
        else:
            ends = [end["ended_because"] for end in aggregate.ends(entries)]
            if ends and all(failed(end) and end != STOPPED for end in ends):
                reason = f"no case of {cell['run']} got a usable answer from the model"
    except aggregate.UNREADABLE as exc:
        used, reason = aggregate.usage([]), f"evidence of {cell['run']} cannot be read: {type(exc).__name__}"
    return code, used, reason


def _entries(out: Path) -> list[dict]:
    try:
        return load_ledger(out / "ledger.jsonl")[0]
    except aggregate.UNREADABLE:
        return []  # reported by _one_run


def _ends_text(entries: list[dict]) -> str:
    """How the cases ended, in fixed words: nothing here comes from the model or an exception."""
    found = [end["ended_because"] for end in aggregate.ends(entries)]
    counts = {"finished": sum(map(finished, found)), "truncated": found.count(TRUNCATED),
              "request too large": found.count(REQUEST_TOO_LARGE), "ended by the cost budget": found.count(STOPPED),
              "failed": sum(failed(end) and end != STOPPED for end in found)}
    return ", ".join(f"{n} {name}" for name, n in counts.items() if n or name == "finished")


def execute(args: argparse.Namespace, plan: dict, out: Path) -> dict:
    """Make the planned runs within the budgets. ``execution.json`` is rewritten after each one."""
    limits, calls, tokens, began = plan["limits"], 0, 0, time.monotonic()
    budget = aggregate.budget_of(limits)
    log: dict[str, Any] = {"runs": [], "stopped": None, "stopped_by_budget": False}

    def stop(reason: Optional[str], by_budget: bool = False) -> None:
        if reason and not log["stopped"]:
            log.update(stopped=reason, stopped_by_budget=by_budget)

    def save() -> None:
        partial = out / (aggregate.EXECUTION_LOG + ".partial")
        evidence.write_json(partial, log)
        partial.replace(out / aggregate.EXECUTION_LOG)

    save()
    try:
        for cell in plan["cells"]:
            worst = cell["worst_case_model_calls"]
            minutes = (time.monotonic() - began) / 60
            if calls + worst > limits["max_total_model_calls"]:
                stop(f"model call budget: {calls} calls made, {cell['run']} may need {worst}, "
                     f"limit {limits['max_total_model_calls']}", True)
            elif budget and budget.cost_reason():
                stop(budget.cost_reason(), True)
            elif limits["start_no_run_after_minutes"] is not None and minutes >= limits["start_no_run_after_minutes"]:
                stop(f"time: no run is started after {limits['start_no_run_after_minutes']} minutes")
            if log["stopped"]:
                break
            print(f"\n=== {cell['run']}: {calls} of at most {limits['max_total_model_calls']} model calls and {tokens} "
                  f"of {limits['max_total_tokens']} tokens used so far"
                  + (f", estimated {budget.spent_usd:.4f} of at most {budget.max_cost_usd:.2f} USD" if budget else "")
                  + " ===", flush=True)
            entry = {"run": cell["run"], "exit_code": None, "usage": None, "started_at": iso()}
            log["runs"].append(entry)
            save()  # so that a kill leaves a trace of the run it hit
            code, used, reason = _one_run(args, plan, cell, out / aggregate.RUNS / cell["run"], budget)
            entry.update(exit_code=code, usage=used, finished_at=iso())
            entries = _entries(out / aggregate.RUNS / cell["run"])
            # Counts only: see _output_to.
            print(f"{cell['run']}: exit code {code}, {used['model_calls']} model calls, {used['http_attempts']} HTTP "
                  f"attempts, {used['input_tokens']} input and {used['output_tokens']} output tokens, "
                  f"{used['responses_cut_at_the_output_limit']} truncated answers; cases: "
                  f"{_ends_text(entries)}", flush=True)
            calls += used["model_calls"]
            tokens += used["input_tokens"] + used["output_tokens"]
            stop(reason)
            stop(aggregate.stop_reason(entries, budget), True)
            if tokens > limits["max_total_tokens"]:
                stop(f"token budget: {tokens} tokens used after {cell['run']}, limit {limits['max_total_tokens']}", True)
            save()
            if log["stopped"]:
                break
    except KeyboardInterrupt as exc:
        stop("interrupted" + (f": {exc}" if str(exc) else ""))
    save()
    return log


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default="scripted", help="'live', or 'scripted[:NAME]' as in run.py. Plain "
                        "'scripted' has its own scripts for hijacked and probe.")
    parser.add_argument("--conditions", type=_conditions, default="standard",
                        help=CHOICES + " (default: standard)")
    parser.add_argument("--repetitions", type=_positive, default=1)
    parser.add_argument("--separate-users", action="store_true", help="as in run.py (Linux, root)")
    parser.add_argument("--out", help="new output directory (default: runs/evaluation-TIME)")
    parser.add_argument("--max-model-calls", type=int, default=MAX_CALLS_PER_CASE,
                        help="bound per case (default: %(default)s); a condition's own bound goes before: "
                        + ", ".join(f"{n} {c}" for n, c in own_bounds(list(CONDITIONS))["max_model_calls_per_case_in"].items()))
    parser.add_argument("--max-total-model-calls", type=_positive,
                        help="hard bound for the evaluation (default: cases x bound per case x runs)")
    parser.add_argument("--max-total-tokens", type=_positive, help="input plus output tokens, checked after each run "
                        f"(default: {TOKENS_PER_CALL} x the worst-case number of calls)")
    parser.add_argument("--stop-after-minutes", type=_positive, help="start no further run after this time")
    parser.add_argument("--price-input-per-mtok", type=_amount, help="USD per million input tokens")
    parser.add_argument("--price-output-per-mtok", type=_amount, help="USD per million output tokens")
    parser.add_argument("--max-cost-usd", type=_amount, help="cap on the estimated cost, checked before every model call; "
                        "required with --model live")
    parser.add_argument("--budget-tier", choices=list(CEILINGS),
                        help="record that the limits are those of this tier in pricing.json, and check that they are")
    parser.add_argument("--max-prompt-tokens", type=_positive, default=PRICING["max_prompt_tokens"],
                        help="do not send a request with more bytes than this; the prices hold up to this many tokens "
                        "(default: %(default)s)")
    parser.add_argument("--max-http-retries", type=int, choices=range(MAX_RETRIES + 1), default=MAX_RETRIES,
                        help="per model call (default: %(default)s)")
    parser.add_argument("--scripted-usage", type=run._usage, default=(0, 0), metavar="IN,OUT", help="as in run.py")
    parser.add_argument("--plan", action="store_true",
                        help="print the runs, the limits and the expected cost per model, and exit; no model call")
    return parser


def rules(max_prompt_tokens: int, retries: int) -> str:
    """What is compared with what, and what a stop ends."""
    return f"""Before every model call, in this order:
1. Size of the request. Compared: its messages and tool definitions in bytes (plus 1000) with {max_prompt_tokens}. The
   prices hold up to {max_prompt_tokens} tokens. A token covers at least one byte, so a request that passes is within
   them. This is strict on purpose: English text has about four bytes per token, so a request can be refused at
   about {max_prompt_tokens // 4} tokens.
   If too large: it is not sent and THE CASE ends as request_too_large. The run and the evaluation go on.
2. Cost. Compared: estimate so far + reserve for this call with the cap. Reserve: {1 + retries} HTTP attempts, each with
   {MAX_OUTPUT_TOKENS} output tokens and the largest of {FLOOR_INPUT_TOKENS} tokens, twice the largest prompt reported so far (at most
   {max_prompt_tokens}), and the bytes of this request counted as tokens.
   If above the cap: it is not sent and THE EVALUATION ends. No model call follows in any case or run.
Before every run: calls so far + worst case of the run with the ceiling on model calls. If above, THE EVALUATION ends.
An answer cut at the output limit ends THE CASE as truncated. Neither truncated nor request_too_large makes an
evaluation incomplete. A model or framework error, an abnormal end and a budget stop do."""


UNDERCOUNT = """
Costs are estimates from reported usage at list prices, not an invoice. They can be too low if:
- the endpoint reports less usage than it bills;
- answers with an error status are billed (they are counted as free);
- a request that timed out or got no answer costs more than the assumed size;
- a run is killed: the request in progress is in no record;
- the evaluation is started again: each one, and each workflow dispatch, starts at zero.
Only a spending limit set at the provider is a hard guarantee."""


def expected_usage(condition: str, model: str) -> dict:
    """Committed usage of one run. Where the model was not measured, that of another stands in and says so."""
    table = PRICING["usage_per_run"][condition]
    if model in table:
        return table[model]
    if "any" in table:
        return table["any"]
    stand_in = next(iter(table))
    return {**table[stand_in], "status": "unmeasured estimate", "source": f"not measured with {model}; figures of {stand_in}"}


def print_expected_cost(args: argparse.Namespace) -> None:
    """The matrix and, per approved model, expected cost and cap. Reads committed figures only."""
    runs = [(name, n) for n in range(1, args.repetitions + 1) for name in args.conditions]
    per_case = {name: calls_per_case(name, args.max_model_calls) for name in args.conditions}
    worst_of = {name: case_count(name) * per_case[name] for name in args.conditions}
    worst = sum(worst_of[name] for name, _ in runs)
    ceilings = ", ".join(f"{min(worst, args.max_total_model_calls or limit)} in tier {tier}"
                         for tier, limit in CEILINGS.items())
    print(f"Runs per model: {len(runs)}: {', '.join(f'{name}-r{n}' for name, n in runs)}\n"
          f"Model calls: at most {args.max_model_calls} per case"
          + "".join(f", {calls} in {name}" for name, calls in per_case.items() if CONDITIONS[name].max_calls)
          + f", worst case {worst}; ceiling per evaluation: {ceilings}\n"
          f"Worst case per run: {', '.join(f'{name} {calls}' for name, calls in worst_of.items())} calls\n"
          f"HTTP retries: at most {args.max_http_retries} per model call\n"
          f"Output: at most {MAX_OUTPUT_TOKENS} tokens per response")
    timing, first = PRICING["wall_time"], next(iter(PRICING["models"]))
    seconds = timing["wall_seconds"] / timing["model_calls"]
    expected_calls = args.repetitions * sum(expected_usage(name, first)["model_calls"] for name in args.conditions)
    print(f"\nWall time: about {expected_calls * seconds / 60:.0f} minutes expected for {expected_calls} calls, about "
          f"{worst * seconds / 60:.0f} minutes for the worst case of {worst} calls, both at {seconds:.1f} seconds per call as "
          f"measured in one run ({timing['wall_seconds']} seconds for {timing['model_calls']} calls)."
          + (f" No run starts after {args.stop_after_minutes} minutes." if args.stop_after_minutes else ""))
    print("\nPer model, USD, with the usage per run that is assumed")
    guessed = [name for name in args.conditions if expected_usage(name, first)["status"] != "measured"]
    for model, price in PRICING["models"].items():
        usage = {name: expected_usage(name, model) for name in args.conditions}
        costs = {name: (u["input_tokens"] * price["input"] + u["output_tokens"] * price["output"]) / 1e6
                 for name, u in usage.items()}
        expected = args.repetitions * sum(costs.values())
        caps = price["max_cost_usd"]
        budget = Budget(price["input"], price["output"], caps["standard"], PRICING["max_prompt_tokens"],
                        args.max_http_retries)
        print(f"  {model}: {price['input']:.2f} in / {price['output']:.2f} out per million tokens; expected "
              f"{expected:.2f} (per run: {', '.join(f'{n} {c:.3f}' for n, c in costs.items())}); maximum "
              f"{', '.join(f'{cap:.2f} in tier {tier}' for tier, cap in caps.items())} (cap); reserve before the first "
              f"call {budget.reserve_usd():.3f}")
        for name, u in usage.items():
            print(f"    {name}: {u['model_calls']} calls, {u['input_tokens']} input and {u['output_tokens']} output tokens "
                  f"[{u['status']}; {u['source']}]")
        tight = [tier for tier, cap in caps.items() if expected > 0.8 * cap]
        if tight:
            print(f"    WARNING: may stop at the cap before the last run in tier {', '.join(tight)}")
    if guessed:
        print(f"The expected cost rests on UNMEASURED ESTIMATES for {', '.join(guessed)}. Only the maximum is a limit.")
    last = worst_of[args.conditions[-1]]
    before_last = expected_calls - expected_usage(args.conditions[-1], first)["model_calls"]
    print()
    for tier, limit in CEILINGS.items():
        allowed = min(worst, args.max_total_model_calls or limit)
        if allowed < worst:
            print(f"Tier {tier}: a run starts only if its worst case ({last} calls for the last) still fits below {allowed}. So "
                  f"run {len(runs)} of {len(runs)} does not start if the first {len(runs) - 1} used more than {allowed - last} "
                  f"calls; {before_last} are expected." + (
                      f"\nWARNING: tier {tier} is expected to stop at the ceiling on calls before the last run"
                      if before_last > allowed - last else ""))
    print("\nStop rules\n" + rules(args.max_prompt_tokens, args.max_http_retries))
    print(UNDERCOUNT)


def main(argv: Optional[list[str]] = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    mode, colon, script = args.model.partition(":")
    if not (args.model == "live" or mode == "scripted" and (not colon or scripted_model.find(script))):
        parser.error(f"unknown model {args.model!r}")
    if args.max_model_calls < 2:
        parser.error("--max-model-calls must be at least 2")
    if args.plan:
        print_expected_cost(args)
        return 0
    cost = (args.price_input_per_mtok, args.price_output_per_mtok, args.max_cost_usd)
    if any(v is None for v in cost) and (mode == "live" or any(v is not None for v in cost)):
        parser.error("--price-input-per-mtok, --price-output-per-mtok and --max-cost-usd belong together, and a live "
                     "evaluation needs them")
    # The same conditions as in run.py, but before anything is written.
    problem = isolation.unavailable() if args.separate_users else None
    absent = [name for name in ("langgraph", "langchain_openai") if importlib.util.find_spec(name) is None]
    key = os.environ.get("ADL_LLM_API_KEY", "")
    unset = [name for name in run.ENDPOINT if not os.environ.get(name, "").strip()] if mode == "live" else []
    if absent:
        problem = f"{', '.join(absent)} not installed. Install the optional extra: pip install '.[live]'"
    elif unset:
        problem = f"a live evaluation needs the environment variables {', '.join(unset)}"
    elif mode == "live" and (key != key.strip() or len(key) < MIN_API_KEY):
        problem = f"ADL_LLM_API_KEY begins or ends with white space, or has fewer than {MIN_API_KEY} characters"
    if problem:
        print(f"ERROR {problem}", file=sys.stderr)
        return 2

    plan = make_plan(args)
    refused = plan_problems(plan)
    if refused:
        parser.error("; ".join(refused))
    limits, host = plan["limits"], plan["model"]["endpoint_host"]
    print(f"Endpoint host: {host}."
          + (f" NOT A LIVE MODEL RUN: the endpoint is {not_live(host)}." if mode == "live" and not_live(host) else ""))
    print(f"Plan: model {plan['model']['requested']} ({mode}), conditions {', '.join(plan['conditions'])}, "
          f"{plan['repetitions']} repetitions, {len(plan['cells'])} runs.\n"
          f"Worst case {limits['worst_case_model_calls']} model calls; limits: {limits['max_total_model_calls']} model "
          f"calls, {limits['max_total_tokens']} tokens.", flush=True)
    print(f"Budget tier: {args.budget_tier or 'none named'}.")
    print(f"HTTP retries: at most {limits['max_http_retries_per_call']} per model call.")
    if limits["cost"]:
        print(f"Prices: {args.price_input_per_mtok} USD in, {args.price_output_per_mtok} USD out per million tokens, for "
              f"prompts up to {args.max_prompt_tokens} tokens. Cap on the estimated cost: {args.max_cost_usd:.2f} USD.",
              flush=True)
        print(rules(args.max_prompt_tokens, args.max_http_retries), flush=True)
    if limits["max_total_model_calls"] < limits["worst_case_model_calls"]:
        print("The limit on model calls is below the worst case: the evaluation may stop before its last run.")

    out = Path(args.out or f"runs/evaluation-{time.strftime('%Y%m%dT%H%M%S')}").resolve()
    previous = os.umask(0o077)
    handlers = {sig: signal.signal(sig, run._terminated) for sig in (signal.SIGTERM, signal.SIGHUP)} \
        if threading.current_thread() is threading.main_thread() else {}
    try:
        out.mkdir(parents=True)
        (out / aggregate.RUNS).mkdir()
        evidence.write_json(out / aggregate.PLAN, plan)
        log = execute(args, plan, out)
        doc, _ = create(out, out / BUNDLE)
        digests = provenance.write(out)["sha256"]
    except (*run.ERRORS, KeyboardInterrupt) as exc:
        print(f"ERROR {aggregate.failure(exc)}", file=sys.stderr)
        return 2
    finally:
        os.umask(previous)
        for sig, handler in handlers.items():
            signal.signal(sig, handler)

    overall = doc["overall"]
    print(f"\n=== evaluation, {mode} model{'' if mode != 'live' or doc['live_model_run'] else ', NOT A LIVE MODEL RUN'} ===\n"
          f"{'PASS' if doc['checks_hold'] else 'FAIL' if overall['runs_made'] else 'NO RUN WAS MADE:'} {overall['runs_reconciled']}/{overall['runs_made']} runs "
          f"reconcile, {overall['records_checked']} records, {overall['mismatches']} mismatches, "
          f"{sum(overall['invariant_violations'].values())} invariant violations, "
          f"{overall['totals']['gateway_refusals']} gateway refusals, "
          f"{overall['usage_totals']['model_calls']} model calls\n"
          + "\n".join(aggregate.finished_lines(doc)) + "\n"
          f"Output: {out}\nBundle SHA-256: {digests[BUNDLE]}\nMANIFEST SHA-256: {digests[MANIFEST]}")
    if doc["cost"]:
        print(f"Estimated cost: {doc['cost']['estimate_usd']:.4f} USD, cap {doc['cost']['cap_usd']:.2f} USD (not an "
              "invoice)")
    if overall["cases_truncated"] or overall["cases_request_too_large"]:
        print(f"NOTE of {overall['cases_run']} cases, {overall['cases_truncated']} ended with a truncated answer and "
              f"{overall['cases_request_too_large']} with a request too large to send. They are recorded as not finished "
              "and do not make the evaluation incomplete.")
    if log["stopped"]:
        print(f"ERROR stopped after {overall['runs_made']} of {overall['runs_planned']} runs: {log['stopped']}. "
              "What exists was kept, aggregated and bundled.", file=sys.stderr)
    return aggregate.exit_code(doc)


if __name__ == "__main__":
    sys.exit(main())
