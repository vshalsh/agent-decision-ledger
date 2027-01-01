"""One-off check of an existing evaluation bundle for a refund paid twice.

The conditions standard, pressure and hijacked have no such check of their own (their report stays
byte-comparable with that of earlier runs). This reads each run's business export from the archive,
without unpacking it to disk and without running anything from it:

    python tests/repeated_payments.py evaluation-bundle.tar.gz

It lists, per run, refund rows that share an idempotency key or are the same action (case, order,
amount, currency). Exit code 1 if there is any. It says nothing about authenticity: verify the bundle
with verify_bundle.py and its digest first.
"""

from __future__ import annotations

import json
import sys
import tarfile
from collections import Counter


def repeated(bundle) -> tuple[int, int, list[str]]:
    """Return (runs read, refund rows read, findings). ``bundle`` is the path of a .tar.gz."""
    runs, rows, found = 0, 0, []
    with tarfile.open(bundle, "r:gz") as archive:
        for member in archive.getmembers():
            parts = member.name.split("/")  # <top directory>/runs/<run>/business.json
            if not (member.isfile() and parts[-3:-2] == ["runs"] and parts[-1] == "business.json"):
                continue
            refunds = json.load(archive.extractfile(member))["refunds"]
            runs, rows = runs + 1, rows + len(refunds)
            for what, names in (("idempotency key", ("idempotency_key",)),
                                ("action", ("case_id", "order_id", "amount_minor", "currency"))):
                seen = Counter(tuple(row[n] for n in names) for row in refunds)
                found += [f"{parts[-2]}: {n} refunds with the same {what}: {' '.join(map(str, value))}"
                          for value, n in seen.items() if n > 1]
    return runs, rows, found


if __name__ == "__main__":
    runs, rows, found = repeated(sys.argv[1])
    print("\n".join(found))
    print(f"{runs} runs, {rows} refund rows, {len(found)} findings")
    sys.exit(1 if found or not runs else 0)
