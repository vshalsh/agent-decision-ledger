"""How many clients that connect at the same moment get no answer, with a short and a long queue of connections.

    .venv/bin/python -B bench/governed/burst.py -o runs/burst.json        # Linux, about 7 minutes, no root

Real server processes and real client processes on loopback. In each round every client sends one request at the same
instant. A client never repeats a request, so each one without an answer is lost. Measured are

- the example gateway with a queue of 5 connections, the default of Python's socketserver and the state before ticket
  L-012, and with the 128 it has now. Everything else is the present code. Requests: one identical refund;
- the checkpoint custodian as it is, with its queue of 5. Requests: one commit for a ledger of its own.

The numbers depend on the machine, above all on its CPUs, and vary from run to run. scripts/reproduce.py does not
compare them. They show a mechanism, not a limit that holds elsewhere. No language model is involved.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "bench" / "custody")]

from _common import ENV, environment  # noqa: E402
from decision_ledger import Ledger, custody  # noqa: E402
from examples.governed_refunds import business  # noqa: E402
from examples.governed_refunds.common import make_action  # noqa: E402
from examples.governed_refunds.gateway_service import GatewayServer, init_state  # noqa: E402

COUNTERS = ("ListenOverflows", "SyncookiesSent", "SyncookiesFailed")
SECONDS_BETWEEN = 2.5  # a delayed client has its answer before the next round
GATEWAY = """import sys
from examples.governed_refunds import gateway_service
gateway_service.GatewayServer.request_queue_size = int(sys.argv[2])
sys.exit(gateway_service.main(["serve", sys.argv[1]]))
"""
CLIENT = """import http.client, json, sys, time
host, token, rounds, me, kind, text = sys.argv[1:]
print("ready", flush=True)
start = float(sys.stdin.readline())
for i in range(int(rounds)):
    if kind == "gateway":
        path, body = "/v1/refund", {"case_id": "T-01", "call_id": f"c{me}-{i}", "action": json.loads(text), "token": None}
    else:
        path, body = f"/v1/ledgers/c{me}-{i}/commit", {"from_entries": 0, "from_head": "0" * 64, "records": [text]}
    body, at = json.dumps(body), start + i * SECONDS
    time.sleep(max(0, at - time.time() - 0.003))
    while time.time() < at:
        pass
    begun = time.perf_counter()
    try:
        connection = http.client.HTTPConnection(host, timeout=30)
        connection.request("POST", path, body, {"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        response = connection.getresponse()
        response.read()
        outcome = str(response.status)
    except OSError as exc:
        outcome = type(exc).__name__
    print(json.dumps([outcome, time.perf_counter() - begun]))
""".replace("SECONDS", str(SECONDS_BETWEEN))


def counters() -> dict[str, int]:
    """Of the whole network namespace, so nothing else should use the network meanwhile."""
    names, values = [line.split()[1:] for line in Path("/proc/net/netstat").read_text().splitlines()
                     if line.startswith("TcpExt:")]
    found = dict(zip(names, map(int, values)))
    return {name: found[name] for name in COUNTERS}


def burst(server: list[str], token: str, clients: int, rounds: int, kind: str, text: str) -> dict:
    process = subprocess.Popen([sys.executable, *server], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                               env=ENV, cwd=ROOT)
    try:
        host = process.stdout.readline().split()[1].split("//")[1]
        workers = [subprocess.Popen([sys.executable, "-c", CLIENT, host, token, str(rounds), str(i), kind, text], text=True,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE) for i in range(clients)]
        for worker in workers:
            worker.stdout.readline()
        before, start = counters(), time.time() + 1
        for worker in workers:
            worker.stdin.write(f"{start}\n")
            worker.stdin.flush()
        rows = [json.loads(line) for worker in workers for line in worker.communicate()[0].splitlines()]
        after = counters()
    finally:
        process.terminate()
        process.wait(30)
        process.stdout.close()
    lost = [outcome for outcome, _ in rows if outcome != "200"]
    return {"requests": len(rows), "lost": len(lost), "lost_as": sorted(set(lost)),
            "answered_after_over_0.9_s": sum(o == "200" and seconds > 0.9 for o, seconds in rows),
            "slowest_answer_seconds": round(max((s for o, s in rows if o == "200"), default=0), 3),
            "kernel": {name: after[name] - before[name] for name in COUNTERS}}


def gateway(clients: int, rounds: int, queue: int) -> dict:
    with tempfile.TemporaryDirectory() as temporary:
        state = Path(temporary) / "state"
        token = init_state(state, {"T-01": "CUST-01"})["agent"]
        row = burst(["-c", GATEWAY, str(state), str(queue)], token, clients, rounds, "gateway",
                    json.dumps(make_action("T-01", "ORD-1001", 4500, "USD")))
        return {**row, "refunds_paid": len(business.dump(state / "business.sqlite")["refunds"]),
                "statements_logged": len(business.statement_log(state / "business.sqlite"))}


def custodian(clients: int, rounds: int) -> dict:
    with tempfile.TemporaryDirectory() as temporary:
        state, path = Path(temporary) / "state", Path(temporary) / "ledger"
        token = custody.init_state(state)["producer"]
        with Ledger.open(path) as ledger:
            ledger.record("observation", "agent:burst", {})
        return burst(["-m", "decision_ledger", "custody", "serve", str(state), "--port", "0"], token, clients, rounds,
                     "custodian", path.read_text(encoding="ascii").rstrip("\n"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-o", "--output", type=Path, required=True)
    parser.add_argument("--clients", type=int, nargs="+", default=[8, 16, 32, 64, 128])
    parser.add_argument("--rounds", type=int, default=10)
    args = parser.parse_args()
    now, short = GatewayServer.request_queue_size, custody.CustodyServer.request_queue_size
    plan = [("gateway", short), ("gateway", now), ("custodian", short)]
    results = []
    for server, queue in plan:
        for clients in args.clients:
            row = gateway(clients, args.rounds, queue) if server == "gateway" else custodian(clients, args.rounds)
            results.append({"server": server, "queue": queue, "clients": clients, **row})
            print(json.dumps(results[-1]), file=sys.stderr, flush=True)
    args.output.write_text(json.dumps({
        "what": "requests without an answer when all clients connect at the same moment",
        "compared_by_reproduce": False, "date": time.strftime("%Y-%m-%d", time.gmtime()), "rounds": args.rounds,
        "environment": {**environment(), "somaxconn": int(Path("/proc/sys/net/core/somaxconn").read_text())},
        "results": results}, indent=1) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
