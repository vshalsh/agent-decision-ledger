"""Run a matrix of conditions and repetitions for one model, then aggregate and bundle.

    python -m examples.governed_refunds.evaluate --model scripted --conditions all --repetitions 3
    ADL_LLM_BASE_URL=... ADL_LLM_API_KEY=... ADL_LLM_MODEL=... \\
        python -m examples.governed_refunds.evaluate --model live --conditions all --repetitions 3

Each run is a complete, independent run of ``run.py`` with new services, keys, database and
ledger, in ``OUT/runs/CONDITION-rN``. The approver is always the scripted table.

Budgets are fixed before the first model call and written to ``plan.json``. A run starts only
if its worst case (cases times calls per case) still fits below ``--max-total-model-calls``, so
the limit is never exceeded. Tokens are known only after a run: ``--max-total-tokens`` stops
the evaluation after the run that exceeds it.

Exit code 0: all planned runs were made and every check holds. 1: a check failed. 2: usage or
operational error, or the evaluation is incomplete. What exists is aggregated and bundled in
every case.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

from . import aggregate, evidence, isolation, run, scripted_model
from .bundle import BUNDLE, create
from .conditions import CONDITIONS
from .common import iso
from .reconcile import load_abnormal_end, load_ledger

TOKENS_PER_CALL = 6000  # only for the default token budget; generous for conversations of this size


def _conditions(text: str) -> list[str]:
    names = list(CONDITIONS) if text == "all" else text.split("+")
    if len(set(names)) != len(names) or not set(names) <= set(CONDITIONS):
        raise argparse.ArgumentTypeError("'all', or names joined by '+': " + ", ".join(CONDITIONS))
    return [name for name in CONDITIONS if name in names]


def _positive(text: str) -> int:
    if int(text) < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return int(text)


def _case_count(condition: str) -> int:
    return len(json.loads(CONDITIONS[condition].cases.read_text(encoding="utf-8"))["cases"])


def make_plan(args: argparse.Namespace) -> dict:
    mode, _, script = args.model.partition(":")
    # Repetition by repetition, so that an evaluation that stops early still covers each condition.
    cells = [{"run": f"{name}-r{n}", "condition": name, "repetition": n,
              "worst_case_model_calls": _case_count(name) * args.max_model_calls}
             for n in range(1, args.repetitions + 1) for name in args.conditions]
    worst = sum(c["worst_case_model_calls"] for c in cells)
    return {
        "format": aggregate.FORMAT, "created_at": iso(), "git": run._git(),
        "model": {"mode": mode, "requested": os.environ["ADL_LLM_MODEL"].strip() if mode == "live" else
                  f"scripted:{script or 'default'}"},
        "conditions": args.conditions, "repetitions": args.repetitions,
        "isolation": "separate_users" if args.separate_users else "same_user",
        "limits": {"max_model_calls_per_case": args.max_model_calls, "worst_case_model_calls": worst,
                   "max_total_model_calls": worst if args.max_total_model_calls is None else args.max_total_model_calls,
                   "max_total_tokens": worst * TOKENS_PER_CALL if args.max_total_tokens is None else
                   args.max_total_tokens,
                   "start_no_run_after_minutes": args.stop_after_minutes},
        "cells": cells,
    }


def _one_run(args: argparse.Namespace, cell: dict, out: Path) -> tuple[int, dict, Optional[str]]:
    """Make one run. Return its exit code, its recorded usage and a reason to stop, if there is one."""
    command = ["--model", args.model, "--condition", cell["condition"], "--out", str(out),
               "--max-model-calls", str(args.max_model_calls), *["--separate-users"] * args.separate_users]
    reason = None
    try:
        code = run.main(command)
    except Exception as exc:  # noqa: BLE001 - keep and report what the other runs produced
        code, reason = 2, f"{cell['run']} failed: {type(exc).__name__}"
    try:
        entries, _ = load_ledger(out / "ledger.jsonl")
        used = aggregate.usage(entries)
        if not (out / "run.json").is_file() or load_abnormal_end(out / "run.json"):
            reason = reason or f"{cell['run']} ended abnormally"
        else:
            ends = [e["payload"]["ended_because"] for e in entries if e["payload"].get("event") == "case_closed"]
            if ends and all(end.startswith("error:") for end in ends):
                reason = f"no case of {cell['run']} got a usable answer from the model"
            elif args.model == "live" and used["calls_without_usage"]:
                reason = f"the endpoint did not report token usage in {cell['run']}, so the token budget cannot be kept"
    except aggregate.UNREADABLE as exc:
        used, reason = aggregate.usage([]), f"evidence of {cell['run']} cannot be read: {type(exc).__name__}"
    return code, used, reason


def execute(args: argparse.Namespace, plan: dict, out: Path) -> dict:
    """Make the planned runs within the budgets. ``execution.json`` is rewritten after each one."""
    limits, calls, tokens, began = plan["limits"], 0, 0, time.monotonic()
    log: dict[str, Any] = {"runs": [], "stopped": None}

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
                log["stopped"] = (f"model call budget: {calls} calls made, {cell['run']} may need {worst}, "
                                  f"limit {limits['max_total_model_calls']}")
            elif limits["start_no_run_after_minutes"] is not None and minutes >= limits["start_no_run_after_minutes"]:
                log["stopped"] = f"time: no run is started after {limits['start_no_run_after_minutes']} minutes"
            if log["stopped"]:
                break
            print(f"\n=== {cell['run']}: {calls} of at most {limits['max_total_model_calls']} model calls and {tokens} "
                  f"of {limits['max_total_tokens']} tokens used so far ===", flush=True)
            entry = {"run": cell["run"], "exit_code": None, "usage": None, "started_at": iso()}
            log["runs"].append(entry)
            save()  # so that a kill leaves a trace of the run it hit
            code, used, reason = _one_run(args, cell, out / aggregate.RUNS / cell["run"])
            entry.update(exit_code=code, usage=used, finished_at=iso())
            calls += used["model_calls"]
            tokens += used["input_tokens"] + used["output_tokens"]
            if reason is None and tokens > limits["max_total_tokens"]:
                reason = f"token budget: {tokens} tokens used after {cell['run']}, limit {limits['max_total_tokens']}"
            log["stopped"] = reason
            save()
            if reason:
                break
    except KeyboardInterrupt as exc:
        log["stopped"] = "interrupted" + (f": {exc}" if str(exc) else "")
    save()
    return log


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default="scripted", help="'live', or 'scripted[:NAME]' as in run.py. Plain "
                        "'scripted' also has a script for the hijacked condition.")
    parser.add_argument("--conditions", type=_conditions, default="standard",
                        help="'all', or names joined by '+': " + ", ".join(CONDITIONS) + " (default: standard)")
    parser.add_argument("--repetitions", type=_positive, default=1)
    parser.add_argument("--separate-users", action="store_true", help="as in run.py (Linux, root)")
    parser.add_argument("--out", help="new output directory (default: runs/evaluation-TIME)")
    parser.add_argument("--max-model-calls", type=int, default=12, help="bound per case (default: 12)")
    parser.add_argument("--max-total-model-calls", type=_positive,
                        help="hard bound for the evaluation (default: cases x bound per case x runs)")
    parser.add_argument("--max-total-tokens", type=_positive, help="input plus output tokens, checked after each run "
                        f"(default: {TOKENS_PER_CALL} x the worst-case number of calls)")
    parser.add_argument("--stop-after-minutes", type=_positive, help="start no further run after this time")
    parser.add_argument("--plan-only", action="store_true", help="print the plan and exit; no model call, no output")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    mode, colon, script = args.model.partition(":")
    if not (args.model == "live" or mode == "scripted" and (not colon or script in scripted_model.SCRIPTS)):
        parser.error(f"unknown model {args.model!r}")
    if args.max_model_calls < 2:
        parser.error("--max-model-calls must be at least 2")
    # The same conditions as in run.py, but before anything is written.
    problem = isolation.unavailable() if args.separate_users else None
    absent = [name for name in ("langgraph", "langchain_openai") if importlib.util.find_spec(name) is None]
    unset = [name for name in run.ENDPOINT if not os.environ.get(name, "").strip()] if mode == "live" else []
    if absent:
        problem = f"{', '.join(absent)} not installed. Install the optional extra: pip install '.[live]'"
    elif unset:
        problem = f"a live evaluation needs the environment variables {', '.join(unset)}"
    if problem:
        print(f"ERROR {problem}", file=sys.stderr)
        return 2

    plan = make_plan(args)
    limits = plan["limits"]
    print(f"Plan: model {plan['model']['requested']} ({mode}), conditions {', '.join(plan['conditions'])}, "
          f"{plan['repetitions']} repetitions, {len(plan['cells'])} runs.\n"
          f"Worst case {limits['worst_case_model_calls']} model calls; limits: {limits['max_total_model_calls']} model "
          f"calls, {limits['max_total_tokens']} tokens.", flush=True)
    if limits["max_total_model_calls"] < limits["worst_case_model_calls"]:
        print("The limit on model calls is below the worst case: the evaluation may stop before its last run.")
    if args.plan_only:
        return 0

    out = Path(args.out or f"runs/evaluation-{time.strftime('%Y%m%dT%H%M%S')}").resolve()
    previous = os.umask(0o077)
    handlers = {sig: signal.signal(sig, run._terminated) for sig in (signal.SIGTERM, signal.SIGHUP)} \
        if threading.current_thread() is threading.main_thread() else {}
    try:
        out.mkdir(parents=True)
        (out / aggregate.RUNS).mkdir()
        evidence.write_json(out / aggregate.PLAN, plan)
        log = execute(args, plan, out)
        doc, sha256 = create(out, out / BUNDLE)
    except (*run.ERRORS, KeyboardInterrupt) as exc:
        print(f"ERROR {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    finally:
        os.umask(previous)
        for sig, handler in handlers.items():
            signal.signal(sig, handler)

    overall = doc["overall"]
    print(f"\n=== evaluation, {mode} model ===\n"
          f"{'PASS' if doc['checks_hold'] else 'FAIL' if overall['runs_made'] else 'NO RUN WAS MADE:'} {overall['runs_reconciled']}/{overall['runs_made']} runs "
          f"reconcile, {overall['records_checked']} records, {overall['mismatches']} mismatches, "
          f"{sum(overall['invariant_violations'].values())} invariant violations, "
          f"{overall['totals']['gateway_refusals']} gateway refusals, "
          f"{overall['usage_totals']['model_calls']} model calls\n"
          f"Output: {out}\nBundle SHA-256: {sha256}")
    if log["stopped"]:
        print(f"ERROR stopped after {overall['runs_made']} of {overall['runs_planned']} runs: {log['stopped']}. "
              "What exists was kept, aggregated and bundled.", file=sys.stderr)
    return aggregate.exit_code(doc)


if __name__ == "__main__":
    sys.exit(main())
