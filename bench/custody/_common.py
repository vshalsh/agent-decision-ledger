"""Shared helpers for the custody evidence scripts (stdlib only)."""
from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

ENV = dict(os.environ, PYTHONPATH=str(REPO), PYTHONDONTWRITEBYTECODE="1")


def _git(*args: str) -> str:
    try:
        return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True,
                              check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def environment() -> dict:
    """Where and on what a result was produced. No host names or user names."""
    cpu = platform.processor() or platform.machine()
    try:
        with open("/proc/cpuinfo", encoding="utf-8") as stream:
            cpu = next(line.split(":", 1)[1].strip() for line in stream if line.startswith("model name"))
    except (OSError, StopIteration):
        pass
    os_name = platform.platform()
    try:
        with open("/etc/os-release", encoding="utf-8") as stream:
            release = dict(line.rstrip("\n").split("=", 1) for line in stream if "=" in line)
        os_name = f"{release['PRETTY_NAME'].strip(chr(34))}; {os_name}"
    except (OSError, KeyError):
        pass
    return {
        "cpu": cpu,
        "logical_cpus": os.cpu_count(),
        "os": os_name,
        "python": platform.python_version(),
        "commit": _git("rev-parse", "HEAD"),
        "decision_ledger_tree": _git("rev-parse", "HEAD:decision_ledger"),
        "decision_ledger_modified": bool(_git("status", "--porcelain", "--", "decision_ledger")),
        "bench_or_tests_modified": bool(_git("status", "--porcelain", "--", "bench/custody/*.py", "tests")),
    }


def init(state: Path) -> dict:
    from decision_ledger.custody import init_state
    return init_state(state)


@contextmanager
def custodian(state: Path, log: Path):
    """Run ``adl custody serve STATE --port 0`` as a real subprocess; yield its URL."""
    with open(log, "ab") as err:
        process = subprocess.Popen(
            [sys.executable, "-m", "decision_ledger", "custody", "serve", str(state), "--port", "0"],
            stdout=subprocess.PIPE, stderr=err, env=ENV, cwd=str(state.parent), text=True)
    try:
        line = process.stdout.readline()
        if not line.startswith("LISTENING "):
            raise RuntimeError(f"custodian did not start: {Path(log).read_text()[-500:]}")
        yield line.split()[1]
    finally:
        process.terminate()
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        process.stdout.close()


# Built once: build_opener() loads the system CA store, which would otherwise be timed.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def post(url: str, token: str, ledger_id: str, action: str, body) -> tuple[int, dict]:
    """One raw POST, bypassing the client's own checks, so the server's answer is what is seen."""
    quoted = urllib.parse.quote(ledger_id, safe="")
    data = body if isinstance(body, bytes) else json.dumps(body).encode("ascii")
    request = urllib.request.Request(
        f"{url}/v1/ledgers/{quoted}/{action}", data=data,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with _OPENER.open(request, timeout=60) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, json.loads(exc.read())


@contextmanager
def scratch(prefix: str):
    path = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def emit(document: dict) -> None:
    json.dump(document, sys.stdout, indent=2, sort_keys=False)
    sys.stdout.write("\n")
