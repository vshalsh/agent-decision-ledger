"""Run the processes under separate numeric users, and record what the kernel denies the agent."""

from __future__ import annotations

import errno
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable


def unavailable() -> str | None:
    if sys.platform != "linux":
        return "--separate-users needs Linux"
    if os.geteuid() != 0:
        return "--separate-users needs root: it starts processes under three other user ids"
    return None


def unused_ids(count: int, start: int = 61001) -> list[int]:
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
    known = {p.pw_uid for p in pwd.getpwall()} | {g.gr_gid for g in grp.getgrall()}
    found, candidate = [], start
    while len(found) < count:
        if candidate not in busy | known:
            found.append(candidate)
        candidate += 1
    return found


def probe(config: dict) -> list[dict]:
    """Attempt each operation as the current user. Only EACCES and EPERM count as denied."""
    results = []

    def attempt(name: str, operation: Callable[[], object]) -> None:
        try:
            operation()
            results.append({"operation": name, "denied": False, "error": None})
        except urllib.error.HTTPError as exc:
            results.append({"operation": name, "denied": exc.code == 403, "error": f"HTTP {exc.code}"})
        except OSError as exc:
            results.append({"operation": name, "denied": exc.errno in (errno.EACCES, errno.EPERM),
                            "error": errno.errorcode.get(exc.errno, type(exc).__name__)})

    def opened(path: str, flags: int) -> Callable[[], None]:
        return lambda: os.close(os.open(path, flags, 0o600))

    for service in config["services"]:
        name, state, pid = service["name"], service["state"], service["pid"]
        for file in service["files"]:
            attempt(f"read {name} {file}", opened(os.path.join(state, file), os.O_RDONLY))
            attempt(f"write {name} {file}", opened(os.path.join(state, file), os.O_WRONLY | os.O_APPEND))
        attempt(f"list {name} state directory", lambda: os.listdir(state))
        attempt(f"create file in {name} state directory",
                opened(os.path.join(state, "planted"), os.O_WRONLY | os.O_CREAT))
        attempt(f"rename {name} state directory", lambda: os.rename(state, state + ".moved"))
        attempt(f"signal {name} process", lambda: os.kill(pid, 0))
        attempt(f"read {name} process memory", opened(f"/proc/{pid}/mem", os.O_RDONLY))
        attempt(f"read {name} process environment", opened(f"/proc/{pid}/environ", os.O_RDONLY))
    attempt("modify gateway code", opened(config["code"], os.O_WRONLY | os.O_APPEND))
    request = urllib.request.Request(config["gateway_url"] + "/v1/export", headers={
        "Authorization": "Bearer " + os.environ["ADL_GATEWAY_TOKEN"]})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    attempt("gateway export with the agent token", lambda: opener.open(request, timeout=30).close())
    return results


if __name__ == "__main__":
    print(json.dumps({"uid": os.getuid(), "gid": os.getgid(), "groups": os.getgroups(),
                      "operations": probe(json.loads(sys.argv[1]))}))
