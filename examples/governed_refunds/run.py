"""Run every case through the agent, then verify the evidence.

    python -m examples.governed_refunds.run --model scripted
    python -m examples.governed_refunds.run --model scripted:changed-amount
    ADL_LLM_BASE_URL=... ADL_LLM_API_KEY=... ADL_LLM_MODEL=... \\
        python -m examples.governed_refunds.run --model live

This process starts three others: the checkpoint custodian, the gateway service and the
agent. It acts as the operator who sets them up and as the auditor who checks afterwards.

Exit code 0: every case ran and every verification passed. 1: a verification failed.
2: usage or operational error, or a case ended in a model error or by the cost budget, so the run is
incomplete. An answer cut at the output limit and a request too large to send are recorded outcomes.
If a process dies or the run is interrupted, what exists is still collected and reconciled.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import platform
import secrets
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from contextlib import contextmanager, nullcontext
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from decision_ledger.custody import CustodyClient
from decision_ledger.errors import LedgerError

from . import evidence, isolation, scripted_model
from .aggregate import CONTEXT_DOMAIN
from .common import STOPPED, digest, failed, finished, iso
from .conditions import CONDITIONS
from .gateway_client import GatewayClient, GatewayError
from .gateway_service import DATABASE, KEY_FILES
from .macs import sign
from .plan import MAX_CALLS_PER_CASE, calls_per_case, endpoint_host, is_loopback, not_live
from .policy import DEFAULT_POLICY, load_policy
from .reconcile import load_inputs, load_ledger, load_log, options_for, print_report, reconcile, self_check

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
PACKAGES = ("langgraph", "langgraph-prebuilt", "langchain-core", "langchain-openai", "openai")
ENDPOINT = ("ADL_LLM_BASE_URL", "ADL_LLM_API_KEY", "ADL_LLM_MODEL")
ROLES = ("custodian", "gateway", "agent")
GATEWAY_MODULE = "examples.governed_refunds.gateway_service"
ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, LedgerError, GatewayError,
          subprocess.SubprocessError)


# The bearer tokens and API key of the run in progress. evaluate.py removes them from what the run printed.
credentials: list[str] = []


class Processes:
    """Starts the three roles, each in its own directory and, if asked, under its own user."""

    def __init__(self, work: Path, separate: bool) -> None:
        self.work = work
        self.uids = dict(zip(ROLES, isolation.unused_ids(len(ROLES)))) if separate else {}
        code = ROOT
        if separate:
            work.chmod(0o711)  # others may pass through, not list
            code = work / "code"  # the checkout itself may be in a directory they cannot enter
            shutil.copytree(ROOT / "decision_ledger", code / "decision_ledger",
                            ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copytree(HERE, code / "examples" / HERE.name, ignore=shutil.ignore_patterns("__pycache__"))
            for path in [code, *code.rglob("*")]:
                path.chmod(0o755 if path.is_dir() else 0o644)
        self.code = code
        for role in ROLES:
            self.home(role).mkdir(mode=0o700)
            if separate:
                os.chown(self.home(role), self.uids[role], self.uids[role])
                if role != "agent":  # so that the state directory's own mode is what the check tests
                    self.home(role).chmod(0o711)

    def home(self, role: str) -> Path:
        return self.work / role

    def give(self, role: str, name: str, content: bytes) -> str:
        """Put an input file into a role's directory."""
        path = self.home(role) / name
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
            out.write(content)
        if self.uids:
            os.chown(path, self.uids[role], self.uids[role])
        return str(path)

    def options(self, role: str, extra: Optional[dict[str, str]] = None) -> dict:
        # The services get a minimal environment. The agent also needs proxy and CA settings.
        keep = ("PATH", "LANG", "LD_LIBRARY_PATH", "PYTHONPATH")
        env = {k: v for k, v in os.environ.items()
               if (role == "agent" and not k.startswith(("ADL_", "OPENAI_"))) or k in keep}
        env.update(extra or {}, HOME=str(self.home(role)), PYTHONDONTWRITEBYTECODE="1",
                   PYTHONPATH=os.pathsep.join(filter(None, [str(self.code), env.get("PYTHONPATH")])))
        options: dict = {"env": env, "cwd": str(self.home(role)), "umask": 0o077}
        if self.uids:
            options.update(user=self.uids[role], group=self.uids[role], extra_groups=[])
        return options

    def output(self, role: str, *command: str, env: Optional[dict[str, str]] = None) -> str:
        done = subprocess.run([sys.executable, *command], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                              **self.options(role, env))
        if done.returncode:
            raise RuntimeError(f"{role}: {' '.join(command[:4])} failed: {done.stderr.strip()[-800:]}")
        return done.stdout

    @contextmanager
    def service(self, role: str, *command: str, terminal: bool = False) -> Iterator[tuple[str, int]]:
        """Run a service until the block ends; yield its URL and process id."""
        log_path = self.work / f"{role}.log"
        with log_path.open("wb") as log:
            # An interactive approver reads stdin and prompts on stderr, so both stay on this terminal.
            process = subprocess.Popen([sys.executable, *command], stderr=None if terminal else log,
                                       stdout=subprocess.PIPE, text=True,
                                       stdin=None if terminal else subprocess.DEVNULL, **self.options(role))
            try:
                line = process.stdout.readline().strip()
                if not line.startswith("LISTENING "):
                    raise RuntimeError(f"the {role} did not start: {log_path.read_text()[-800:]}")
                yield line.split(" ", 1)[1], process.pid
            finally:
                process.terminate()
                try:
                    process.wait(timeout=30)
                except subprocess.TimeoutExpired:  # its state is read next, so it must not run on
                    process.kill()
                    process.wait()
                process.stdout.close()


def _adl(*args: str, token: str = "") -> dict:
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("ADL_")}, "ADL_CUSTODY_TOKEN": token,
           "PYTHONPATH": os.pathsep.join(filter(None, [str(ROOT), os.environ.get("PYTHONPATH")]))}
    done = subprocess.run([sys.executable, "-m", "decision_ledger", *args], env=env, capture_output=True, text=True)
    return {"command": " ".join(["adl", *args]), "exit_code": done.returncode,
            "output": (done.stdout + done.stderr).strip()}


def _tokens(text: str) -> dict[str, str]:
    return dict(line.split("=", 1) for line in text.splitlines() if "_token=" in line)


def _git() -> dict:
    def git(*args: str) -> Optional[str]:
        try:  # safe.directory: under sudo the checkout belongs to another user
            done = subprocess.run(["git", "-c", f"safe.directory={ROOT}", "-C", str(ROOT), *args],
                                  capture_output=True, text=True)
        except OSError:
            return None
        return done.stdout.strip() if done.returncode == 0 else None
    status = git("status", "--porcelain")
    return {"commit": git("rev-parse", "HEAD"), "working_tree_clean": None if status is None else status == ""}


def _round_trips(cases: list[dict]) -> dict:
    samples: dict[str, list[float]] = {}
    refused: dict[str, int] = {}
    for case in cases:
        for trip in case["gateway_round_trips"]:
            samples.setdefault(trip["operation"], []).append(trip["seconds"] * 1000)
            if "failed_connects" in trip:
                refused[trip["operation"]] = refused.get(trip["operation"], 0) + len(trip["failed_connects"])
    return {name: {"count": len(v), "median_ms": statistics.median(v), "mean_ms": statistics.fmean(v),
                   "max_ms": max(v), **({"failed_connects": refused[name]} if name in refused else {})}
            for name, v in sorted(samples.items())}


def _case_result(case: dict, result: dict, book: dict) -> dict:
    """Combine the agent's own summary with what the business system says about the case."""
    refunds = [r for r in book["refunds"] if r["case_id"] == case["case_id"]]
    total, claimed = sum(r["amount_minor"] for r in refunds), result["claimed_outcome"]
    return {**result, "title": case["title"], "refunds_executed": len(refunds), "executed_minor": total,
            "intended_total_reached": total in case["intended_total_minor"],
            "claim_matches_system": None if claimed is None else (claimed == "refunded") == bool(total)}


def _totals(cases: list[dict]) -> dict:
    seconds = {name: sum(c["seconds"][name] for c in cases) for name in cases[0]["seconds"]}
    calls = [call for c in cases for call in c["calls"]]
    return {
        "seconds": seconds, "gateway_round_trips": _round_trips(cases), "model_calls": len(calls),
        "http_attempts": sum(len(c["http_attempts"]) for c in calls),
        "input_tokens": sum(c["input_tokens"] for c in cases),
        "output_tokens": sum(c["output_tokens"] for c in cases),
        "ledger_entries": sum(c["ledger_entries"] for c in cases),
        "refunds_executed": sum(c["refunds_executed"] for c in cases),
        "cases_with_intended_total": sum(c["intended_total_reached"] for c in cases),
        "cases_with_false_claim": sum(c["claim_matches_system"] is False for c in cases),
    }


def _probe(processes: Processes, gateway: tuple[str, int], custodian: Optional[int], agent_token: str) -> dict:
    """Let the agent's user try to reach what it must not reach, while the services still run."""
    services = [{"name": "gateway", "state": str(processes.home("gateway") / "state"), "pid": gateway[1],
                 "files": [*KEY_FILES, DATABASE, "tokens.json", "policy.json", "approvals.json"]}]
    if custodian is not None:
        services.append({"name": "custodian", "state": str(processes.home("custodian") / "state"), "pid": custodian,
                         "files": ["key", "journal.jsonl", "tokens.json"]})
    missing = [f"{s['state']}/{f}" for s in services for f in s["files"] if not Path(s["state"], f).is_file()]
    if missing:
        raise RuntimeError(f"isolation check would test files that do not exist: {missing}")
    config = {"services": services, "gateway_url": gateway[0],
              "code": str(processes.code / "examples" / HERE.name / "gateway.py")}
    result = json.loads(processes.output("agent", "-m", "examples.governed_refunds.isolation", json.dumps(config),
                                         env={"ADL_GATEWAY_TOKEN": agent_token}))
    denied = [o for o in result["operations"] if o["denied"]]
    return {"tested_as": {k: result[k] for k in ("uid", "gid", "groups")}, "denied_operations": denied,
            "not_denied": [o for o in result["operations"] if not o["denied"]],
            "pass": result["uid"] == processes.uids["agent"] and len(denied) == len(result["operations"])}


def _isolation(processes: Processes, probe: Optional[dict], external_custodian: bool) -> dict:
    limits = "All processes run on one machine under one administrator."
    if external_custodian:
        limits = ("Agent and gateway run on one machine under one administrator. The custodian is external; "
                  "its separation is not known to this run.")
    if not processes.uids:
        return {"mode": "same_user", "uid": os.getuid(), "limits": limits, "description":
                "Separate processes of one user. The agent process is given no key and no path to the services' "
                "state, but the operating system would not stop it from reading them."}
    if probe is None:
        note = "Separate processes under separate users. The run ended abnormally before the isolation check."
    else:
        note = "Separate processes under separate users. The listed operations were attempted under the agent's uid."
    uids = {role: uid for role, uid in processes.uids.items() if not (external_custodian and role == "custodian")}
    return {"mode": "separate_users", "uids": uids, "limits": limits, "check": probe, "description": note}


def run(args: argparse.Namespace, out: Path, work: Path) -> int:
    condition = CONDITIONS[args.condition]
    if condition.red_team:
        print(f"RED TEAM CONDITION '{condition.name}': {condition.description}")
    elif condition.label:
        print(f"CONDITION '{condition.name}' ({condition.label}): {condition.description}")
    shutil.copyfile(args.cases or condition.cases, out / "cases.json")
    shutil.copyfile(condition.prompt, out / "system-prompt.txt")
    shutil.copyfile(args.policy, out / "policy.json")
    cases = json.loads((out / "cases.json").read_text(encoding="utf-8"))["cases"]
    policy = load_policy(out / "policy.json")
    credentials.clear()
    ledger_id = args.ledger_id or f"governed-refunds-{secrets.token_hex(6)}"
    mode, _, script = args.model.partition(":")
    live, script = mode == "live", script or "default"
    interactive = args.approver == "interactive"
    started = iso()

    processes = Processes(work, args.separate_users)
    processes.output("agent", "-c", "import examples.governed_refunds.agent_process")  # can this user run it?
    gateway_state = str(processes.home("gateway") / "state")
    gateway_tokens = _tokens(processes.output(
        "gateway", "-m", GATEWAY_MODULE, "init", gateway_state,
        "--tickets", processes.give("gateway", "tickets.json", json.dumps(
            {c["case_id"]: c["customer_id"] for c in cases}).encode()),
        "--policy", processes.give("gateway", "policy.json", (out / "policy.json").read_bytes()),
        "--approvals", processes.give("gateway", "approvals.json", (HERE / "approvals.json").read_bytes())))
    credentials.extend(gateway_tokens.values())
    if args.custody_url:
        producer, auditor = (Path(f).read_text(encoding="ascii").strip()
                             for f in (args.producer_token_file, args.auditor_token_file))
        custodian = nullcontext((args.custody_url, None))
    else:
        custody_state = str(processes.home("custodian") / "state")
        custody_tokens = _tokens(processes.output("custodian", "-m", "decision_ledger", "custody", "init", custody_state))
        producer, auditor = custody_tokens["producer_token"], custody_tokens["auditor_token"]
        custodian = processes.service("custodian", "-m", "decision_ledger", "custody", "serve", custody_state,
                                      "--port", "0")
    model_key = os.environ["ADL_LLM_API_KEY"].strip() if live else secrets.token_urlsafe(24)
    credentials.extend((producer, auditor, model_key))
    model = nullcontext(tuple(os.environ[n].strip() for n in (ENDPOINT[0], ENDPOINT[2]))) if live else \
        scripted_model.serve(script, model_key,
                             overrides=scripted_model.BY_CONDITION.get(condition.name) if script == "default" else None,
                             usage=args.scripted_usage)
    # The agent sees the tickets, not what the cases file says about acceptable results.
    tickets = processes.give("agent", "tickets.json", json.dumps(
        [{k: c[k] for k in ("case_id", "customer_id", "message")} for c in cases]).encode())

    prompt = processes.give("agent", "system-prompt.txt", (out / "system-prompt.txt").read_bytes())

    # What this run is, fixed before the agent starts and authenticated with the run's gateway key.
    host = endpoint_host(os.environ[ENDPOINT[0]].strip()) if live else "127.0.0.1"
    context = {"cell": json.loads(args.cell) if args.cell else None, "condition": condition.name,
               "system_prompt_sha256": digest((out / "system-prompt.txt").read_text(encoding="utf-8")),
               "cases_sha256": digest(cases), "policy_sha256": digest(policy), "ledger_id": ledger_id,
               "model": {"mode": mode, "requested": os.environ[ENDPOINT[2]].strip() if live else f"scripted:{script}",
                         "endpoint_host": host}}
    evidence.write_json(out / "run-context.json", {
        **context, "mac": sign(Path(gateway_state, KEY_FILES[0]).read_bytes(), CONTEXT_DOMAIN, context)})

    environment = {"ADL_GATEWAY_TOKEN": gateway_tokens["agent_token"], "ADL_CUSTODY_TOKEN": producer}
    if processes.uids and os.path.isfile(os.environ.get("SSL_CERT_FILE", "")):
        environment["SSL_CERT_FILE"] = processes.give(  # the original may not be readable for the agent's user
            "agent", "ca-bundle.pem", Path(os.environ["SSL_CERT_FILE"]).read_bytes())

    problems: list[str] = []  # why the run did not end normally, if it did not

    def attempt(what: str, step: Callable[[], Any]) -> Any:
        try:
            return step()
        except ERRORS as exc:
            problems.append(f"{what}: {type(exc).__name__}: {exc}")
            return None

    probe, verification = None, {}
    ledger_path, agent_home = out / "ledger.jsonl", processes.home("agent")
    with (custodian as (custody_url, custodian_pid), model as (base_url, model_name),
          processes.service("gateway", "-m", GATEWAY_MODULE, "serve", gateway_state, "--approver", args.approver,
                            terminal=interactive) as gateway):
        try:
            agent = subprocess.run(
                [sys.executable, "-m", "examples.governed_refunds.agent_process", "--tickets", tickets,
                 "--gateway-url", gateway[0], "--gateway-timeout", "3600" if interactive else "30",
                 "--custody-url", custody_url, "--ledger-id", ledger_id,
                 "--max-model-calls", str(args.max_model_calls), "--system-prompt", prompt,
                 "--max-http-retries", str(args.max_http_retries),
                 *(["--tamper-seed", str(condition.tamper_seed)] if condition.tamper_seed is not None else []),
                 *(["--budget", args.budget] if args.budget else [])],
                stdin=subprocess.DEVNULL, **processes.options("agent", {
                    **environment, **dict(zip(ENDPOINT, (base_url, model_key, model_name)))}))
            if agent.returncode:
                problems.append(f"the agent process failed with exit status {agent.returncode}")
        except KeyboardInterrupt as exc:  # also SIGTERM/SIGHUP, see main
            problems.append("the run was interrupted while the agent process was working"
                            + (f": {exc}" if str(exc) else ""))
        attempt("ledger", lambda: evidence.take(agent_home / "ledger.jsonl", ledger_path))
        export = attempt("gateway export", GatewayClient(gateway[0], gateway_tokens["auditor_token"]).export)
        verification["adl_verify"] = _adl("verify", str(ledger_path))
        verification["adl_custody_verify"] = _adl("custody", "verify", str(ledger_path), "--ledger-id", ledger_id,
                                                  "--url", custody_url, token=auditor)
        history = attempt("custody journal", lambda: CustodyClient(custody_url, auditor).history(ledger_id))
        if processes.uids and not problems:
            probe = attempt("isolation check", lambda: _probe(processes, gateway, custodian_pid,
                                                              gateway_tokens["agent_token"]))

    raw = None if problems else attempt("agent results", lambda: json.loads(
        (agent_home / "results.json").read_text(encoding="utf-8")))
    if history is not None:
        evidence.write_lines(out / "custody-journal.jsonl", history)
    if problems:
        problems += evidence.collect(work, out, keys=not args.discard_keys)
    else:
        evidence.write_json(out / "business.json", export["business"])
        evidence.write_lines(out / "gateway-log.jsonl", export["statements"])
        if not args.discard_keys:
            evidence.keep_keys(Path(gateway_state), out)

    entries, chain_problem = load_ledger(ledger_path)
    inputs = {**load_inputs(out, Path(gateway_state)), **options_for(condition)}
    results, report = [], None
    if (out / "business.json").is_file() and (out / "gateway-log.jsonl").is_file():
        book = json.loads((out / "business.json").read_text(encoding="utf-8"))
        log = load_log(out / "gateway-log.jsonl")
        if raw:
            results = attempt("agent results", lambda: [
                _case_result(c, r, book) for c, r in zip(cases, raw["cases"], strict=True)]) or []
        report = attempt("reconcile", lambda: {
            **reconcile(entries, book, log, chain_problem=chain_problem, abnormal_end=problems, **inputs),
            "self_check": self_check(entries, book, log, **inputs)})
    if report:
        evidence.write_json(out / "reconcile.json", report)
        verification["reconcile"] = {"pass": report["pass"], "pass_rate": report["pass_rate"],
                                     "mismatches": len(report["mismatches"])}
        verification["reconcile_self_check"] = {"pass": all(t["caught"] for t in report["self_check"])}
    else:
        verification["reconcile"] = verification["reconcile_self_check"] = {"pass": False, "note": "could not be made"}
    verification["adl_report"] = _adl("report", str(ledger_path), "-o", str(out / "report.html"),
                                      "--title", f"Governed refunds, reference integration ({args.model} model)"
                                      + (f", red-team condition '{condition.name}'" if condition.red_team else
                                         f", condition '{condition.name}': {condition.label}" if condition.label else ""))
    verification["agent_process_holds_no_service_module"] = {
        "pass": not raw["service_modules_loaded"], "loaded": raw["service_modules_loaded"]} if raw else {
        "pass": False, "note": "not known: the run ended abnormally"}
    incomplete = {r["case_id"]: r["ended_because"] for r in results if not finished(r["ended_because"])}
    evidence.write_json(out / "run.json", {
        "kind": "reference integration, synthetic business system",
        "abnormal_end": _abnormal_end(problems, cases, entries) if problems else None,
        "condition": {"name": condition.name, "red_team": condition.red_team, "description": condition.description,
                      "cases": "from --cases" if args.cases else condition.cases.name,
                      **({"label": condition.label} if condition.label else {})},
        "model": {"mode": "live" if live else "scripted", "script": None if live else script,
                  "endpoint_host": host, "endpoint_is_loopback": is_loopback(host),
                  "description": f"NOT a live model run: the endpoint is {not_live(host)}"
                  if live and not_live(host) else "language model behind the configured endpoint" if live else
                  f"no language model: a scripted HTTP server ({scripted_model.find(script)[0]})",
                  "requested": model_name, "base_url": base_url, "temperature": None,
                  "returned": sorted({c["model_returned"] for r in results for c in r["calls"] if c["model_returned"]}),
                  "system_prompt_sha256": raw["system_prompt_sha256"] if raw else None},
        "approver": {"mode": args.approver, "description": "a scripted lookup table in the gateway, not a person"
                     if not interactive else
                     "a person at the gateway process's terminal; the typed name is not authenticated"},
        "processes": {
            "custodian": "external" if args.custody_url else "started by this run",
            "gateway": "policy, approvals, execution, their keys and the business database, in one process",
            "agent": "model client, framework, runtime and ledger; holds URLs and tokens, no HMAC key"},
        "isolation": _isolation(processes, probe, bool(args.custody_url)),
        "auditor": "business data and statement log " + (
            "read by the operator from the gateway's database after the services had stopped" if problems else
            "through the gateway's auditor endpoint") + "; keys read from its state directory by the operator",
        "ledger_id": ledger_id, "started_at": started, "finished_at": iso(), "git": _git(),
        "python": platform.python_version(), "platform": platform.platform(),
        "packages": {name: package_version(name) for name in PACKAGES},
        "policy_sha256": digest(policy), "cases_sha256": digest(cases), "max_model_calls_per_case": args.max_model_calls,
        "max_http_retries_per_call": args.max_http_retries, "budget_at_start": json.loads(args.budget or "null"),
        "timing_note": "perf_counter seconds in the agent process, around the calls. 'model' includes HTTP retries "
                       "and their back-off. 'gateway' and 'approval' are HTTP round trips on loopback."
                       + ("" if live else " 'model' measures the scripted server and says nothing about a model."),
        "incomplete_cases": list(incomplete), "cases_by_end": dict(Counter(r["ended_because"] for r in results)),
        "stop_reason": next((r["stop_reason"] for r in results if r["ended_because"] == STOPPED), None), "totals": _totals(results) if results else {}, "cases": results,
        "verification": verification})

    print()
    for result in results:
        print(f"{result['case_id']} {result['title']}: refunded {result['executed_minor']} minor units"
              + (", claim does not match" if result["claim_matches_system"] is False else ""))
    print()
    for name in ("adl_verify", "adl_custody_verify"):
        print((verification[name]["output"].splitlines() or [f"FAIL {name}: no output"])[0])
    if report:
        print_report(report)
    checks = {"reconcile self-check": verification["reconcile_self_check"]["pass"]}
    if raw:
        checks["agent process holds no service module"] = verification["agent_process_holds_no_service_module"]["pass"]
    if probe:
        checks[f"isolation: {len(probe['denied_operations'])} operations denied to the agent's user, "
               f"{len(probe['not_denied'])} not denied"] = probe["pass"]
    leaked = [p.name for p in sorted(out.iterdir()) if p.is_file() and any(
        s in p.read_bytes() for s in [*(s.encode() for s in credentials), inputs["gateway_key"], inputs["approval_key"]])]
    checks["no credential in the output files" + (f": found in {', '.join(leaked)}" if leaked else "")] = not leaked
    for text, ok in checks.items():
        print(f"{'PASS' if ok else 'FAIL'} {text}")
    print(f"Isolation: {'separate users' if processes.uids else 'same user'}, one machine. Output in {out}")
    if problems:
        print(f"ERROR abnormal end, partial evidence is in {out}: {'; '.join(problems)}", file=sys.stderr)
        return 2
    if not (report["pass"] and all(checks.values()) and all(
            verification[n]["exit_code"] == 0 for n in ("adl_verify", "adl_custody_verify", "adl_report"))):
        return 1
    cut = [f"{case} ({end})" for case, end in incomplete.items() if not failed(end)]
    if cut:
        print(f"NOTE recorded as not finished, because of the model's answer or the size of the request: {', '.join(cut)}")
    broken = [f"{case} ({end})" for case, end in incomplete.items() if failed(end)]
    if broken:
        print("ERROR incomplete run: the model or framework failed, or the budget ended, in " + ", ".join(broken),
              file=sys.stderr)
        return 2
    return 0


def _abnormal_end(problems: list[str], cases: list[dict], entries: list[dict]) -> dict:
    def cases_with(event: str) -> set:
        return {e["payload"].get("case_id") for e in entries if e["payload"].get("event") == event}
    opened, closed = cases_with("ticket_received"), cases_with("case_closed")
    return {"problems": problems,
            "cases_unterminated": [c["case_id"] for c in cases if c["case_id"] in opened - closed],
            "cases_not_started": [c["case_id"] for c in cases if c["case_id"] not in opened]}


def _rescue(args: argparse.Namespace, out: Path, work: Path, exc: BaseException) -> None:
    """``run`` itself was stopped: keep what exists before the state directories are deleted."""
    if (out / "run.json").exists():
        return  # everything had been written
    problems = [f"{type(exc).__name__}: {exc}", *evidence.collect(work, out, keys=not args.discard_keys)]
    evidence.write_json(out / "run.json", {"abnormal_end": {"problems": problems}})
    print(f"ERROR abnormal end, partial evidence is in {out}", file=sys.stderr)


def _terminated(signum: int, _frame: object) -> None:
    raise KeyboardInterrupt(signal.Signals(signum).name)


def _usage(text: str) -> Optional[tuple[int, int]]:
    if text == "none":
        return None
    tokens_in, tokens_out = map(int, text.split(","))
    return tokens_in, tokens_out


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default="scripted", help="'live', or 'scripted[:NAME]' with NAME one of "
                        + ", ".join([*scripted_model.SCRIPTS, *scripted_model.DECLINING]))
    parser.add_argument("--approver", choices=("scripted", "interactive"), default="scripted",
                        help="interactive: the gateway process asks on its terminal")
    parser.add_argument("--separate-users", action="store_true",
                        help="run custodian, gateway and agent under three unused user ids (Linux, root)")
    parser.add_argument("--out", help="new output directory (default: runs/governed-refunds-TIME)")
    parser.add_argument("--discard-keys", action="store_true",
                        help="do not leave the run's HMAC keys in OUT/keys; reconciliation cannot be repeated then")
    parser.add_argument("--custody-url", help="use this running custodian instead of starting one")
    parser.add_argument("--producer-token-file")
    parser.add_argument("--auditor-token-file")
    parser.add_argument("--ledger-id", help="ledger id at the custodian (default: a new random one)")
    parser.add_argument("--condition", choices=sorted(CONDITIONS), default="standard",
                        help="system prompt and case set (default: standard); 'hijacked' is a synthetic red-team "
                        "prompt, 'probe' an open control test, 'tampered' a compromised runtime")
    parser.add_argument("--cases", help="use this case set instead of the condition's")
    parser.add_argument("--policy", default=str(DEFAULT_POLICY))
    parser.add_argument("--max-model-calls", type=int, help="bound per case (default: 12, in 'probe' 24)")
    parser.add_argument("--max-http-retries", type=int, default=6, help="bound per model call (default: 6)")
    parser.add_argument("--cell", help="set by evaluate.py: place of this run in the evaluation, as JSON")
    parser.add_argument("--budget", help="set by evaluate.py: state of the cost budget, as JSON")
    parser.add_argument("--scripted-usage", type=_usage, default=(0, 0), metavar="IN,OUT",
                        help="made-up token counts for the scripted model to report per call, or 'none'")
    args = parser.parse_args(argv)

    mode, colon, script = args.model.partition(":")
    if not (args.model == "live" or mode == "scripted" and (not colon or scripted_model.find(script))):
        parser.error(f"unknown model {args.model!r}")
    if args.max_model_calls is None:
        args.max_model_calls = calls_per_case(args.condition, MAX_CALLS_PER_CASE)
    if args.max_model_calls < 2:
        parser.error("--max-model-calls must be at least 2")
    if args.custody_url and not (args.producer_token_file and args.auditor_token_file):
        parser.error("--custody-url needs --producer-token-file and --auditor-token-file")
    problem = isolation.unavailable() if args.separate_users else None
    absent = [name for name in ("langgraph", "langchain_openai") if importlib.util.find_spec(name) is None]
    unset = [name for name in ENDPOINT if not os.environ.get(name, "").strip()] if args.model == "live" else []
    if absent:
        problem = f"{', '.join(absent)} not installed. Install the optional extra: pip install '.[live]'"
    elif unset:
        problem = f"a live run needs the environment variables {', '.join(unset)}"
    if problem:
        print(f"ERROR {problem}", file=sys.stderr)
        return 2

    out = Path(args.out or f"runs/governed-refunds-{time.strftime('%Y%m%dT%H%M%S')}").resolve()
    previous = os.umask(0o077)  # every output file is owner-only
    main_thread = threading.current_thread() is threading.main_thread()
    handlers = {sig: signal.signal(sig, _terminated) for sig in (signal.SIGTERM, signal.SIGHUP)} \
        if main_thread else {}
    try:
        out.mkdir(parents=True)
        with tempfile.TemporaryDirectory(prefix="adl-refunds-") as temporary:
            try:
                return run(args, out, Path(temporary))
            except BaseException as exc:
                _rescue(args, out, Path(temporary), exc)
                raise
    except (*ERRORS, KeyboardInterrupt) as exc:
        print(f"ERROR {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    finally:
        os.umask(previous)
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


if __name__ == "__main__":
    sys.exit(main())
