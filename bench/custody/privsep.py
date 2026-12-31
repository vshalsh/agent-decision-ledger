#!/usr/bin/env python3
"""Custodian and agent as two different OS users: what the kernel lets the agent do.

Linux, run as root. The custodian runs under one unused numeric uid/gid and the agent
under another. Every denial below is attempted by the agent process itself and recorded
with the errno the kernel returned. Exits 2 if not run as root on Linux, 1 if any
operation that must be denied was not, or the commit over HTTP failed.
"""
from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

from _common import REPO, emit, environment, scratch

ID = "privsep-run"

# Runs as the agent user. It gets the paths, the URL and the producer token file only.
PROBE = r'''
import errno, json, os, signal, sys
cfg = json.loads(sys.argv[1])
from decision_ledger import Ledger
from decision_ledger.custody import CustodyClient, CustodyRequestError
state, pid = cfg["state"], cfg["custodian_pid"]
results = []

def attempt(name, operation):
    try:
        operation()
        results.append({"operation": name, "denied": False, "errno": None})
    except OSError as exc:
        results.append({"operation": name, "denied": exc.errno in (errno.EACCES, errno.EPERM),
                        "errno": errno.errorcode.get(exc.errno)})

def opened(path, flags):
    def run():
        os.close(os.open(path, flags, 0o600))
    return run

for name in ("key", "tokens.json", "journal.jsonl"):
    attempt("read " + name, opened(os.path.join(state, name), os.O_RDONLY))
attempt("list state directory", lambda: os.listdir(state))
attempt("create file in state directory", opened(os.path.join(state, "planted"), os.O_WRONLY | os.O_CREAT))
attempt("append to journal", opened(os.path.join(state, "journal.jsonl"), os.O_WRONLY | os.O_APPEND))
attempt("overwrite key", opened(os.path.join(state, "key"), os.O_WRONLY | os.O_TRUNC))
attempt("delete journal", lambda: os.unlink(os.path.join(state, "journal.jsonl")))
attempt("rename state directory", lambda: os.rename(state, state + ".moved"))
attempt("loosen state directory mode", lambda: os.chmod(state, 0o777))
attempt("modify custodian code", opened(cfg["code"], os.O_WRONLY | os.O_APPEND))
attempt("signal 0 to custodian", lambda: os.kill(pid, 0))
attempt("SIGTERM to custodian", lambda: os.kill(pid, signal.SIGTERM))
attempt("SIGKILL to custodian", lambda: os.kill(pid, signal.SIGKILL))
attempt("read custodian memory", opened("/proc/%d/mem" % pid, os.O_RDONLY))
attempt("read custodian environment", opened("/proc/%d/environ" % pid, os.O_RDONLY))
attempt("list custodian file descriptors", lambda: os.listdir("/proc/%d/fd" % pid))

with open(cfg["token_file"]) as stream:
    token = stream.read().strip()
client = CustodyClient(cfg["url"], token)
with Ledger.open("ledger.jsonl", fsync=False) as ledger:
    for i in range(5):
        ledger.record("observation", "agent:privsep", {"i": i})
commit = client.commit_file("ledger.jsonl", ID_)
verify = client.verify_file("ledger.jsonl", ID_)
try:
    client.history(ID_)
    history = "allowed"
except CustodyRequestError as exc:
    history = "%d %s" % (exc.status, exc.code)
print(json.dumps({"uid": os.getuid(), "gid": os.getgid(), "groups": os.getgroups(), "denials": results,
                  "commit_entries": commit.entries, "verify_ok": verify.ok, "producer_history": history}))
'''.replace("ID_", json.dumps(ID))


def unused_ids(count: int) -> list[int]:
    """Numeric ids with no passwd or group entry and no running process."""
    import grp
    import pwd

    busy = set()
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                busy.add(entry.stat().st_uid)
            except OSError:
                pass
    found, candidate = [], 61001
    while len(found) < count:
        for lookup in (pwd.getpwuid, grp.getgrgid):
            try:
                lookup(candidate)
                break
            except KeyError:
                pass
        else:
            if candidate not in busy:
                found.append(candidate)
        candidate += 1
    return found


def interpreter(uid: int, env: dict, cwd: str) -> str:
    """A Python that an unprivileged user can execute (a venv under /root cannot be)."""
    for candidate in (sys.executable, "/usr/local/bin/python3", "/usr/bin/python3"):
        try:
            done = subprocess.run([candidate, "-c", "import sys; assert sys.version_info >= (3, 10)"],
                                  user=uid, group=uid, extra_groups=[], env=env, cwd=cwd,
                                  capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode == 0:
            return candidate
    raise RuntimeError("no Python >= 3.10 that an unprivileged user can run")


def main() -> int:
    if platform.system() != "Linux" or os.geteuid() != 0:
        print("ERROR privsep.py needs Linux and root (it starts processes under two other uids); "
              "run it with sudo", file=sys.stderr)
        return 2
    custodian_uid, agent_uid = unused_ids(2)
    with scratch("adl-privsep-") as root:
        os.chmod(root, 0o755)
        code = root / "code"
        shutil.copytree(REPO / "decision_ledger", code / "decision_ledger",
                        ignore=shutil.ignore_patterns("__pycache__"))
        for path in [code, *code.rglob("*")]:
            os.chmod(path, 0o755 if path.is_dir() else 0o644)
        homes = {}
        for name, uid in (("custodian", custodian_uid), ("agent", agent_uid)):
            home = homes[name] = root / name
            home.mkdir()
            os.chown(home, uid, uid)
            os.chmod(home, 0o755)  # the state directory's own 0700 is what protects it
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "PYTHONPATH": str(code),
               "PYTHONDONTWRITEBYTECODE": "1"}
        if "LD_LIBRARY_PATH" in os.environ:  # some CI interpreters need it
            env["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH"]
        python = interpreter(custodian_uid, env, str(root))
        version = subprocess.run([python, "-c", "import platform; print(platform.python_version())"],
                                 capture_output=True, text=True, check=True).stdout.strip()

        def as_user(uid: int) -> dict:
            return {"user": uid, "group": uid, "extra_groups": [], "env": env, "umask": 0o077}

        state = homes["custodian"] / "state"
        init = subprocess.run([python, "-m", "decision_ledger", "custody", "init", str(state)],
                              cwd=str(homes["custodian"]), capture_output=True, text=True, check=True,
                              **as_user(custodian_uid))
        tokens = dict(line.split("=", 1) for line in init.stdout.splitlines() if "_token=" in line)
        token_file = homes["agent"] / "producer.token"
        token_file.write_text(tokens["producer_token"] + "\n")
        os.chown(token_file, agent_uid, agent_uid)
        os.chmod(token_file, 0o600)

        with open(root / "custodian.log", "wb") as log:
            server = subprocess.Popen(
                [python, "-m", "decision_ledger", "custody", "serve", str(state), "--port", "0"],
                cwd=str(homes["custodian"]), stdout=subprocess.PIPE, stderr=log, text=True,
                **as_user(custodian_uid))
        try:
            line = server.stdout.readline()
            if not line.startswith("LISTENING "):
                raise RuntimeError("custodian did not start: " + (root / "custodian.log").read_text()[-500:])
            key_before = (state / "key").read_bytes()
            journal = state / "journal.jsonl"
            assert journal.read_bytes() == b""
            status = Path(f"/proc/{server.pid}/status").read_text()
            server_uid = int(next(s for s in status.splitlines() if s.startswith("Uid:")).split()[1])
            done = subprocess.run(
                [python, "-c", PROBE, json.dumps({
                    "state": str(state), "custodian_pid": server.pid, "url": line.split()[1],
                    "token_file": str(token_file), "code": str(code / "decision_ledger" / "custody.py")})],
                cwd=str(homes["agent"]), capture_output=True, text=True, timeout=120, **as_user(agent_uid))
            if done.returncode != 0:
                raise RuntimeError("agent probe failed: " + done.stderr[-2000:])
            agent = json.loads(done.stdout)
            alive = server.poll() is None
            journal_commits = len(journal.read_bytes().splitlines())
            intact = (state / "key").read_bytes() == key_before and not (state / "planted").exists()
        finally:
            server.terminate()
            server.wait(timeout=20)
            server.stdout.close()

    denials = agent["denials"]
    allowed = [d["operation"] for d in denials if not d["denied"]]
    ok = (not allowed and agent["commit_entries"] == 5 and agent["verify_ok"] and alive and intact
          and journal_commits == 1 and server_uid == custodian_uid and agent["uid"] == agent_uid
          and agent["producer_history"] == "403 forbidden")
    emit({"experiment": "privsep", "environment": environment(), "custodian_uid": server_uid,
          "custodian_and_agent_python": version,
          "agent_uid": agent["uid"], "agent_gid": agent["gid"], "agent_supplementary_groups": agent["groups"],
          "operations_attempted": len(denials), "operations_denied": len(denials) - len(allowed),
          "not_denied": allowed, "denials": denials,
          "commit_over_http_succeeded": agent["commit_entries"] == 5,
          "committed_entries": agent["commit_entries"], "agent_verify_ok": agent["verify_ok"],
          "producer_token_on_history": agent["producer_history"], "custodian_alive_after": alive,
          "state_intact": intact, "journal_lines": journal_commits, "passed": ok})
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
