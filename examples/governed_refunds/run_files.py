"""The files of a run directory, as far as an evaluation bundle holds them."""

from __future__ import annotations

from .evidence import KEYS_README

NOT_BUNDLED = ("report.html",)
RUN_FILES = frozenset((
    "business.json", "cases.json", "custody-journal.jsonl", "gateway-log.jsonl", "keys/README", "keys/approval.key",
    "keys/gateway.key", "ledger.jsonl", "policy.json", "reconcile.json", "run-context.json", "run.json",
    "system-prompt.txt"))
# Kept only if the business database could not be read after an abnormal end.
RESCUED = frozenset(("gateway-database/business.sqlite", "gateway-database/business.sqlite-journal"))


def member_problems(files: dict[str, bytes], planned: list[str]) -> list[str]:
    """``files`` are those below runs/, by name relative to it. Missing files of a run that ended
    abnormally are not reported here: such a run fails anyway."""
    problems = []
    for name in sorted(files):
        run, _, rest = name.partition("/")
        if run not in planned or rest not in RUN_FILES | RESCUED:
            problems.append(f"unexpected file runs/{name}")
        elif rest == "keys/README" and files[name] != KEYS_README.encode("ascii"):
            problems.append(f"runs/{name} is not the text that run.py writes")
    for run in sorted({name.partition("/")[0] for name in files} & set(planned)):
        missing = RUN_FILES - {name.partition("/")[2] for name in files if name.startswith(run + "/")}
        if missing:
            problems.append(f"runs/{run} lacks {', '.join(sorted(missing))}")
    return problems
