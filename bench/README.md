# Synthetic integrity experiment

This script was used to prepare the manuscript draft, *Beyond Logging: A
Tamper-Evident Decision Ledger for Accountable Enterprise AI Agents*.

Run at a clean checkout of the revision you want to evaluate:

```sh
mkdir -p runs                                     # ignored by Git
python3 bench/reproduce_integrity.py . > runs/integrity.jsonl
```

It needs only the standard library, so the system's `python3` (3.10 or later) is enough. The committed output is `results/integrity.jsonl`, generated at `4ed5839`.
`scripts/reproduce.py` compares a new run with it and with the numbers below; see
[REPRODUCING.md](../REPRODUCING.md).

The script generates a deterministic simulated refund-support run, mutates one
non-terminating byte and the newline in each record (fixed seed 20261230),
compares ADL with a separate hash-recomputation routine, tests deletion,
reordering, truncation and replacement against a recorded original head, and
parses the HTML timeline. It only writes temporary files.

The alpha hardening regression run (Python 3.12, Linux) produced 264 original
events, 528/528 detected and localized mutations, a head of
`14d61bd13f4b0b416d11d0c2ea5ee1101165fcc1204387bb6388c494c0210282`,
and 264 matching HTML timeline rows. Stricter schema checks can change the
classification of a mutation without changing detection or localization.

These are synthetic integrity tests, not a production workload, live-model
evaluation, security certification, or performance benchmark. The authenticated
checkpoint tests are in `tests/test_hardening.py`.
