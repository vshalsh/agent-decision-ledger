# Custody evidence

Scripts behind the checkpoint custodian claims. Standard library only; each writes one JSON
document to stdout, and the committed outputs are in `results/`. All inputs are synthetic.

Run from the repository root, at a clean checkout:

```sh
export PYTHONDONTWRITEBYTECODE=1
python bench/custody/five_modes.py > bench/custody/results/five_modes.json
python bench/custody/refusals.py   > bench/custody/results/refusals.json
sudo python3 bench/custody/privsep.py > bench/custody/results/privsep.json   # Linux, root
python bench/custody/kill9.py      > bench/custody/results/kill9.json        # 50 trials, seed 1
python bench/custody/latency.py    > bench/custody/results/latency.json      # about 2 minutes here
```

These commands overwrite the committed results. To rerun and compare without touching them, use
`scripts/reproduce.py` ([REPRODUCING.md](../../REPRODUCING.md)).

Each exits non-zero if a check it makes fails (`latency.py` makes no timing check).

| Script | What it does |
|---|---|
| `five_modes.py` | The 13 checkpoint scenarios in five modes on the 264-record demo ledger. Modes 1-4 must equal `reference/four_modes_35a8262.json`, the results of the earlier four-mode experiment |
| `refusals.py` | Rollback-then-regrow, fork, gap, stale-base and rewrite commits against a real custodian, with status, code and unchanged state |
| `privsep.py` | Custodian and agent under two unused numeric uids; every denied operation with its errno, and a commit over HTTP |
| `kill9.py` | SIGKILL during a burst of one-record commits, then restart |
| `latency.py` | Full verification, `commit_file` and a bare commit POST by ledger and delta size |
| `container_check.py` | Commit, verify and replay against a custodian elsewhere; CI runs it against the image from `Dockerfile` |

Two further files are test logs rather than script output:
`results/pytest_test_custody.txt` (`python -m pytest tests/test_custody.py -v -rs`, which
covers restart and journal tampering) and `results/pytest_full_suite.txt` (the last line of
`python -m pytest -q -rs` under each of CPython 3.10 to 3.13). Both ran as root on Linux. The custody log is from commit `d862343`; the per-version
full-suite lines are from `83b6ee7`, with a CPython 3.13 rerun at `d862343` appended.
macOS was not run locally; it runs in CI.

## Reading the fifth mode

In `five_modes.py`, ledger-alteration rows are decided by `CustodyClient.verify_file`.
Rows about a supplied checkpoint require it to be authentic and fresh
(`check-checkpoint`) and the ledger to hold its head at its count. The custodian is given
the experiment's public fixture key so that it can judge the reference checkpoints.

The `wrong_key` row needs a note. In the other modes the verifier holds the wrong key. A
custodian-mode verifier holds no key, so the mismatch is expressed from the other side: the
checkpoint offered is MACed under the wrong key. Offered the genuine checkpoint with the
intact ledger, mode 5 accepts; that is recorded in the row as
`accept_with_genuine_checkpoint`.

Mode 5 accepts `truncate_250` and `rewrite_from_220`: both touch only entries after the
commitment at 200, which the custodian does not protect.

## Environment of the committed results

Each result file carries its own `environment` block. The committed set was produced on
2026-12-31 with: Intel Xeon processor at 2.10 GHz, 2 logical CPUs, a KVM virtual machine;
Ubuntu 24.04.5 LTS, kernel 6.18.44, ext4; CPython 3.13.18; commit `d862343`.

Latency was measured on this one shared virtual machine over loopback, with one sequential
client, five repetitions and a warm page cache. It says nothing about network deployments,
other storage, or concurrent load. `direct_post` is a round trip timed by the client, not a
timer inside the custodian.

`kill9.py` kills the process only. It is not a power-loss test. The container image and the
CI container steps have not been run locally (no Docker daemon); see the CI run.
