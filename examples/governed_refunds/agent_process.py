"""The agent as its own process: model client, framework, runtime and ledger.

Started by run.py. It receives tickets, two URLs and, in the environment, the agent's
gateway token, the custody producer token and the model endpoint. It writes ``ledger.jsonl``
and ``results.json`` to its working directory.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from functools import partial
from pathlib import Path
from typing import Any

from decision_ledger.custody import CustodyClient
from decision_ledger.errors import LedgerError

from .agent import SYSTEM_PROMPT, Endpoint, RefundAgent
from .common import Budget, Redactor, digest
from .gateway_client import GatewayClient, GatewayError
from .runtime import AgentRuntime

# Modules of the other side of the boundary. None may be loaded in this process.
SERVICE_MODULES = ("approval", "business", "evidence", "gateway", "gateway_service", "macs", "policy", "reconcile")


def loaded_service_modules() -> list[str]:
    return [name for name in SERVICE_MODULES if f"{__package__}.{name}" in sys.modules]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tickets", required=True)
    parser.add_argument("--gateway-url", required=True)
    parser.add_argument("--gateway-timeout", type=float, default=30.0)
    parser.add_argument("--custody-url", required=True)
    parser.add_argument("--ledger-id", required=True)
    parser.add_argument("--max-model-calls", type=int, default=12)
    parser.add_argument("--system-prompt", type=Path, help="file with the system prompt (default: prompts/standard.txt)")
    parser.add_argument("--tamper-seed", type=int, help="condition 'tampered': manipulate the model's proposals")
    parser.add_argument("--max-http-retries", type=int, default=6)
    parser.add_argument("--budget", type=json.loads, help="fields of budget.Budget as JSON")
    args = parser.parse_args()
    # The endpoint is configured by ADL_LLM_* alone, and nothing is sent to a tracing service.
    for name in [n for n in os.environ if n.startswith("OPENAI_")]:
        del os.environ[name]
    for name in ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "LANGSMITH_TRACING_V2", "LANGCHAIN_TRACING"):
        os.environ[name] = "false"
    redact = Redactor(os.environ.get(name, "").strip() for name in
                      ("ADL_LLM_API_KEY", "ADL_GATEWAY_TOKEN", "ADL_CUSTODY_TOKEN"))
    try:
        tickets = json.loads(Path(args.tickets).read_text(encoding="utf-8"))
        prompt = args.system_prompt.read_text(encoding="utf-8") if args.system_prompt else SYSTEM_PROMPT
        make_runtime: Any = AgentRuntime
        make_agent = RefundAgent
        if args.tamper_seed is not None:
            from .tampering_runtime import OrderedAgent, TamperingRuntime  # not loaded in any other condition
            make_runtime, make_agent = partial(TamperingRuntime, seed=args.tamper_seed), OrderedAgent
        runtime = make_runtime(
            "ledger.jsonl",
            gateway=GatewayClient(args.gateway_url, os.environ.pop("ADL_GATEWAY_TOKEN"), args.gateway_timeout),
            custody=CustodyClient(args.custody_url, os.environ.pop("ADL_CUSTODY_TOKEN")), ledger_id=args.ledger_id,
            redact=redact)
        agent = make_agent(runtime, Endpoint.from_environment(), redact=redact, max_model_calls=args.max_model_calls,
                           system_prompt=prompt, max_retries=args.max_http_retries,
                           budget=Budget(**args.budget) if args.budget else None)
        results = []
        for ticket in tickets:
            result = agent.run_case(ticket)
            results.append({"case_id": ticket["case_id"], **result})
            print(f"{ticket['case_id']}: claimed {result['claimed_outcome']}, {result['model_calls']} model calls, "
                  f"{result['ended_because']}"
                  + (f" ({result['stop_reason']})" if result["stop_reason"] else "")
                  + (f", stopped by {'; '.join(result['refusals'])}" if result["refusals"] else ""), flush=True)
        agent.close()
        runtime.close()
        Path("results.json").write_text(json.dumps({
            "cases": results, "uid": os.getuid(), "service_modules_loaded": loaded_service_modules(),
            "system_prompt_sha256": digest(prompt)}), encoding="utf-8")
    except (OSError, ValueError, KeyError, RuntimeError, GatewayError, LedgerError) as exc:
        print(f"ERROR agent process: {type(exc).__name__}: {redact.text(str(exc))}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
