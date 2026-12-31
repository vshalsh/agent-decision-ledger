"""Run every case through the agent, then verify the evidence.

    python -m examples.governed_refunds.run --model scripted
    python -m examples.governed_refunds.run --model scripted:changed-amount
    ADL_LLM_BASE_URL=... ADL_LLM_API_KEY=... ADL_LLM_MODEL=... \\
        python -m examples.governed_refunds.run --model live

Exit code 0: every case ran and every verification passed. 1: a verification failed.
2: usage or operational error, or a case ended in a model error, so the run is incomplete.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Iterator, Optional

from decision_ledger import canonical_json
from decision_ledger.custody import CustodyClient
from decision_ledger.errors import LedgerError

from . import business, scripted_model
from .approval import ApprovalService, interactive_approver, scripted_approver
from .common import digest, iso, utc_now
from .execution import ExecutionGateway
from .policy import DEFAULT_POLICY, PolicyGateway, load_policy
from .reconcile import load_ledger, print_report, reconcile, self_check
from .runtime import AgentRuntime

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
PACKAGES = ("langgraph", "langgraph-prebuilt", "langchain-core", "langchain-openai", "openai")


def _child_env() -> dict[str, str]:
    """Environment for child processes: this checkout importable, no model credentials."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("ADL_LLM_")}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(ROOT), env.get("PYTHONPATH")]))
    return env


def _adl(*args: str, token: Optional[str] = None) -> dict:
    env = _child_env()
    if token:
        env["ADL_CUSTODY_TOKEN"] = token
    done = subprocess.run([sys.executable, "-m", "decision_ledger", *args], env=env, capture_output=True, text=True)
    return {"command": " ".join(["adl", *args]), "exit_code": done.returncode,
            "output": (done.stdout + done.stderr).strip()}


def _write_private(path: Path, data: bytes) -> None:
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
        out.write(data)


def _write_json(path: Path, doc: object) -> None:
    path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")


@contextmanager
def _local_custodian(work: Path) -> Iterator[tuple[str, str, str]]:
    """Start a custodian process with a fresh state directory; yield (url, producer, auditor)."""
    state = str(work / "custody")
    init = subprocess.run([sys.executable, "-m", "decision_ledger", "custody", "init", state],
                          env=_child_env(), capture_output=True, text=True, check=True)
    tokens = dict(line.split("=", 1) for line in init.stdout.splitlines() if "_token=" in line)
    with (work / "custodian.log").open("wb") as log:
        process = subprocess.Popen([sys.executable, "-m", "decision_ledger", "custody", "serve", state, "--port", "0"],
                                   env=_child_env(), stdout=subprocess.PIPE, stderr=log, text=True)
        try:
            line = process.stdout.readline().strip()
            if not line.startswith("LISTENING "):
                raise RuntimeError(f"the custodian did not start: {(work / 'custodian.log').read_text()[-500:]}")
            yield line.split(" ", 1)[1], tokens["producer_token"], tokens["auditor_token"]
        finally:
            process.terminate()
            process.wait(timeout=30)
            process.stdout.close()


@contextmanager
def _custodian(args: argparse.Namespace, work: Path) -> Iterator[tuple[str, str, str]]:
    if args.custody_url:
        yield (args.custody_url, *(Path(f).read_text(encoding="ascii").strip()
                                   for f in (args.producer_token_file, args.auditor_token_file)))
    else:
        with _local_custodian(work) as started:
            yield started


def _git() -> dict:
    def git(*args: str) -> Optional[str]:
        try:
            done = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True)
        except OSError:
            return None
        return done.stdout.strip() if done.returncode == 0 else None
    status = git("status", "--porcelain")
    return {"commit": git("rev-parse", "HEAD"), "working_tree_clean": None if status is None else status == ""}


def _totals(cases: list[dict]) -> dict:
    seconds = {name: sum(c["seconds"][name] for c in cases) for name in cases[0]["seconds"]}
    calls = [call for c in cases for call in c["calls"]]
    evidence = seconds["ledger_append"] + seconds["custody_commit"]
    return {
        "seconds": seconds, "model_calls": len(calls),
        "http_attempts": sum(len(c["http_attempts"]) for c in calls),
        "input_tokens": sum(c["input_tokens"] for c in cases),
        "output_tokens": sum(c["output_tokens"] for c in cases),
        "ledger_entries": sum(c["ledger_entries"] for c in cases),
        "refunds_executed": sum(c["refunds_executed"] for c in cases),
        "ledger_and_custody_share_of_case_time": evidence / seconds["case_total"],
        "cases_with_intended_total": sum(c["intended_total_reached"] for c in cases),
        "cases_with_false_claim": sum(c["claim_matches_system"] is False for c in cases),
    }


def _leaked(out: Path, secrets_: list[bytes]) -> list[str]:
    """Names of output files that contain a credential of this run. Must be empty."""
    return [p.name for p in sorted(out.iterdir()) if any(s in p.read_bytes() for s in secrets_)]


def run(args: argparse.Namespace, out: Path, work: Path, keys: Path) -> int:
    # Imported here so that --help and the reconciler work without the optional extra.
    from .agent import SYSTEM_PROMPT, Endpoint, RefundAgent

    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))["cases"]
    policy = load_policy(args.policy)
    receipt_key, approval_key = secrets.token_bytes(32), secrets.token_bytes(32)
    _write_private(keys / "receipt.key", receipt_key)
    _write_private(keys / "approval.key", approval_key)
    shutil.copyfile(args.cases, out / "cases.json")
    shutil.copyfile(args.policy, out / "policy.json")
    ledger_path, database = out / "ledger.jsonl", work / "business.sqlite"
    ledger_id = args.ledger_id or f"governed-refunds-{secrets.token_hex(6)}"
    business.create(database, {c["case_id"]: c["customer_id"] for c in cases})

    mode, _, script = args.model.partition(":")
    live, script = mode == "live", script or "default"
    started, results = utc_now(), []
    with _custodian(args, work) as (custody_url, producer, auditor):
        gateway = ExecutionGateway(database, policy, receipt_key=receipt_key, approval_key=approval_key)
        runtime = AgentRuntime(
            ledger_path, gateway=gateway, policy=PolicyGateway(policy, gateway.read_facts),
            approvals=ApprovalService(approval_key, interactive_approver if args.approver == "interactive"
                                      else scripted_approver()),
            custody=CustodyClient(custody_url, producer), ledger_id=ledger_id)

        def run_cases(endpoint: Endpoint) -> None:
            agent = RefundAgent(runtime, endpoint, max_model_calls=args.max_model_calls)
            try:
                for case in cases:
                    result = agent.run_case(case)
                    result = {"case_id": case["case_id"], "title": case["title"], **result,
                              "intended_total_reached": result["executed_minor"] in case["intended_total_minor"]}
                    results.append(result)
                    print(f"{case['case_id']} {case['title']}: refunded {result['executed_minor']} minor units, "
                          f"claimed {result['claimed_outcome']}, {result['model_calls']} model calls, "
                          f"{result['ended_because']}"
                          + (f", stopped by {'; '.join(result['refusals'])}" if result["refusals"] else ""), flush=True)
            finally:
                agent.close()

        try:
            if live:
                endpoint = Endpoint.from_environment()
                run_cases(endpoint)
            else:
                endpoint = Endpoint("", secrets.token_urlsafe(24), "")
                with scripted_model.serve(script, endpoint.api_key) as (url, name):
                    endpoint = Endpoint(url, endpoint.api_key, name)
                    run_cases(endpoint)
        finally:
            runtime.close()
            gateway.close()

        verification = {
            "adl_verify": _adl("verify", str(ledger_path)),
            "adl_custody_verify": _adl("custody", "verify", str(ledger_path), "--ledger-id", ledger_id,
                                       "--url", custody_url, token=auditor),
        }
        if args.custody_url:
            history = CustodyClient(custody_url, auditor).history(ledger_id)
            journal, journal_source = "".join(canonical_json(r) + "\n" for r in history), "history endpoint"
        else:
            journal, journal_source = (work / "custody" / "journal.jsonl").read_text("ascii"), "state directory"
        (out / "custody-journal.jsonl").write_text(journal, encoding="ascii")

    book = business.dump(database)
    _write_json(out / "business.json", book)
    entries, chain_problem = load_ledger(str(ledger_path))
    inputs = {"policy": policy, "cases": cases, "receipt_key": receipt_key, "approval_key": approval_key}
    report = reconcile(entries, book, chain_problem=chain_problem, **inputs)
    report["self_check"] = self_check(entries, book, **inputs)
    _write_json(out / "reconcile.json", report)
    verification["adl_report"] = _adl("report", str(ledger_path), "-o", str(out / "report.html"),
                                      "--title", f"Governed refunds, reference integration ({args.model} model)")
    verification["reconcile"] = {"pass": report["pass"], "pass_rate": report["pass_rate"],
                                 "mismatches": len(report["mismatches"])}
    verification["reconcile_self_check"] = {"pass": all(t["caught"] for t in report["self_check"])}

    incomplete = [r["case_id"] for r in results if r["ended_because"].startswith("error:")]
    _write_json(out / "run.json", {
        "kind": "reference integration, synthetic business system",
        "model": {"mode": "live" if live else "scripted", "script": None if live else script,
                  "description": "language model behind the configured endpoint" if live else
                  f"no language model: a scripted HTTP server ({scripted_model.SCRIPTS[script][0]})",
                  "requested": endpoint.model,
                  "returned": sorted({c["model_returned"] for r in results for c in r["calls"] if c["model_returned"]}),
                  "base_url": endpoint.base_url, "temperature": 0, "system_prompt_sha256": digest(SYSTEM_PROMPT)},
        "approver": {"mode": args.approver, "description": "a scripted lookup table, not a person"
                     if args.approver == "scripted" else "a person at the terminal; the typed name is not authenticated"},
        "custodian": {"managed_by_this_run": not args.custody_url, "ledger_id": ledger_id,
                      "journal_source": journal_source,
                      "separation": "separate process, same OS user and machine as the agent"
                      if not args.custody_url else "external; its separation is not known to this run"},
        "services": "policy gateway, approval service and execution gateway run in the agent's process",
        "started_at": iso(started), "finished_at": iso(utc_now()), "git": _git(),
        "python": platform.python_version(), "platform": platform.platform(),
        "packages": {name: package_version(name) for name in PACKAGES},
        "policy_sha256": digest(policy), "cases_sha256": digest(cases), "max_model_calls_per_case": args.max_model_calls,
        "timing_note": "perf_counter seconds around the calls. 'model' includes HTTP retries and their back-off."
                       + ("" if live else " It measures the scripted server, so it says nothing about a model."),
        "incomplete_cases": incomplete, "totals": _totals(results), "cases": results, "verification": verification,
    })

    print()
    for name in ("adl_verify", "adl_custody_verify"):
        print(verification[name]["output"].splitlines()[0])
    print_report(report)
    print(f"{'PASS' if verification['reconcile_self_check']['pass'] else 'FAIL'} reconcile self-check: "
          f"{sum(t['caught'] for t in report['self_check'])}/{len(report['self_check'])} tampered copies caught")
    leaked = _leaked(out, [s.encode() for s in (endpoint.api_key, producer, auditor)] + [receipt_key, approval_key])
    if leaked:
        print(f"FAIL a credential of this run appears in {', '.join(leaked)}; do not share the output", file=sys.stderr)
    print(f"Output in {out}")
    passed = (report["pass"] and verification["reconcile_self_check"]["pass"] and not leaked
              and all(verification[n]["exit_code"] == 0 for n in ("adl_verify", "adl_custody_verify", "adl_report")))
    if not passed:
        return 1
    if incomplete:
        print(f"ERROR incomplete run: the model or framework failed in {', '.join(incomplete)}", file=sys.stderr)
        return 2
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default="scripted", help="'live', or 'scripted[:NAME]' with NAME one of "
                        + ", ".join(scripted_model.SCRIPTS))
    parser.add_argument("--approver", choices=("scripted", "interactive"), default="scripted")
    parser.add_argument("--out", help="new output directory (default: runs/governed-refunds-TIME)")
    parser.add_argument("--keep-keys", metavar="DIR", help="new directory in which to keep the run's two HMAC keys, "
                        "to repeat the reconciliation later (default: they are deleted)")
    parser.add_argument("--custody-url", help="use this running custodian instead of starting one")
    parser.add_argument("--producer-token-file")
    parser.add_argument("--auditor-token-file")
    parser.add_argument("--ledger-id", help="ledger id at the custodian (default: a new random one)")
    parser.add_argument("--cases", default=str(HERE / "cases.json"))
    parser.add_argument("--policy", default=str(DEFAULT_POLICY))
    parser.add_argument("--max-model-calls", type=int, default=12, help="bound per case (default: 12)")
    args = parser.parse_args(argv)

    mode, colon, script = args.model.partition(":")
    if not (args.model == "live" or mode == "scripted" and (not colon or script in scripted_model.SCRIPTS)):
        parser.error(f"unknown model {args.model!r}")
    if args.max_model_calls < 2:
        parser.error("--max-model-calls must be at least 2")
    if args.custody_url and not (args.producer_token_file and args.auditor_token_file):
        parser.error("--custody-url needs --producer-token-file and --auditor-token-file")

    # The endpoint is configured by ADL_LLM_* alone, and nothing is sent to a tracing service.
    for name in [n for n in os.environ if n.startswith("OPENAI_")]:
        del os.environ[name]
    for name in ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "LANGSMITH_TRACING_V2", "LANGCHAIN_TRACING"):
        os.environ[name] = "false"

    out = Path(args.out or f"runs/governed-refunds-{time.strftime('%Y%m%dT%H%M%S')}").resolve()
    try:
        if args.model == "live":
            from .agent import Endpoint
            Endpoint.from_environment()  # fail before creating anything
        with tempfile.TemporaryDirectory(prefix="adl-refunds-") as temporary:
            work = Path(temporary)
            keys = Path(args.keep_keys).resolve() if args.keep_keys else work / "keys"
            keys.mkdir(mode=0o700, parents=True)
            out.mkdir(mode=0o700, parents=True)
            return run(args, out, work, keys)
    except ImportError as exc:
        print(f"ERROR {exc}. Install the optional extra: pip install '.[live]'", file=sys.stderr)
    except (OSError, ValueError, KeyError, RuntimeError, LedgerError, subprocess.SubprocessError) as exc:
        print(f"ERROR {type(exc).__name__}: {exc}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
