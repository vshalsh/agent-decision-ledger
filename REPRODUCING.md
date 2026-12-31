# Reproducing the evidence

This file maps each claim the repository's evidence supports to the command that produces it,
the committed result, and what the claim does not show. `scripts/reproduce.py` reruns the
scripts and compares what they produce with the committed files, field by field.

## One command

In a container (Docker, network needed only for the build):

```sh
scripts/reproduce-in-container.sh                  # tier governed, unprivileged user
scripts/reproduce-in-container.sh all out-all      # tier all, root inside the container
```

Without a container, on Linux x86_64 with CPython 3.12:

```sh
python3.12 -m venv .venv
.venv/bin/pip install --require-hashes --only-binary :all: -r requirements/test.lock -r requirements/live.lock
.venv/bin/python scripts/reproduce.py --tier governed
sudo .venv/bin/python -B scripts/reproduce.py --tier all     # Linux, root
```

| Tier | Adds | Needs |
|---|---|---|
| `core` | integrity, five modes, refusals, kill -9, test suite without the governed-refunds tests | pytest |
| `privileged` | core + custodian and agent as two users | Linux, root |
| `governed` | core + seven scripted governed-refunds runs and their tests | the `live` extra, Python 3.11+ |
| `all` (about 20 min) | all of the above + the scripted run under three users + custody latency | Linux, root, the `live` extra |

`--kill9-trials N` shortens the kill -9 step; it then compares only the first N trials.
The output directory (`--out`, default `runs/reproduce-TIME`) gets `reproduction-report.json`,
`summary.txt` and every regenerated file and log.

**Exit code.** 0: every step of the tier ran and every compared field matched. 1: a field
differed, a check failed or a step crashed. 3: nothing differed, but a step was skipped, for
example for lack of root. A skipped step is never counted as passed.

**What is compared.** Everything, except the fields that `SPECS` in `scripts/reproduce.py`
names as machine-dependent, each with its reason: timings, environment blocks, ports, user ids,
and in the kill -9 trials the values that depend on when the signal lands. The report lists
those with both values.

### Known difference

`bench/governed/results/scripted_matrix.json` was generated at commit `900619a`. The later
commit `b96b27c` stopped sending a sampling temperature and made `run.json` say so. On the
current code `runs[*].model.temperature` is therefore `null` in all eight runs, where the
committed file has `0`. Nothing else that is compared differs. The committed file has been left
as it is, so the tiers `governed` and `all` **exit 1** until it is regenerated.

## Claims

Runtimes are from one run on a virtual machine with 2 shared CPUs. "Fixed" means the value must
be equal on every machine. "Varies" means a measurement of one machine. JSON paths are relative to the
result file named in the same row. Commands run from the repository root.

### Integrity of the ledger

Command: `python bench/reproduce_integrity.py .` · result: `bench/results/integrity.jsonl`
(one JSON document per line) · about 5 s · no privileges · all values fixed.

Until ticket L-009 only the numbers in `bench/README.md` were committed. The result file was
generated at `4ed5839`; `reproduce.py` checks new output against both.

| Claim | JSON path | Does not show |
|---|---|---|
| The simulated agent writes 264 entries with head `14d61bd1…0282`, and a separate hash routine agrees | line 1: `original_entries`, `head`, `independent_original` | anything about a real agent; the workload is synthetic |
| 528 of 528 single-bit mutations (two per entry, fixed seed) are detected and located at the right entry, by ADL and by the separate routine | line 1: `mutations`, `detected`, `localized`, `independent_localized`, `reasons` | that every possible change is detected: this is a sample of one-bit changes without rehashing |
| Deleting entry 100, swapping entries 100 and 101, and cutting the last newline break the chain at entry 100, 100 and 264 | lines 2, 3, 6: `chain` | who made the change |
| Deleting the last 64 entries, emptying the file, and rehashing the chain after an edit all **pass** a chain-only check, and are rejected only against a recorded head | lines 4, 5, 7: `chain.ok`, `anchored.status` | protection without a head kept outside the agent's reach |
| The HTML report shows the same 264 rows as the ledger | line 8: `rows`, `exact_rows`, `kinds` | that the recorded content is true |

### Checkpoints: 13 scenarios in five modes

Command: `python bench/custody/five_modes.py` · result: `bench/custody/results/five_modes.json`
· about 6 s · no privileges · all values fixed except `environment`.

| Claim | JSON path | Does not show |
|---|---|---|
| All 13 scenarios give the expected decision in all five modes | `results[*].observed`, `results[*].match`, `rows_not_matching_expectation` | other attacks than these 13 |
| Modes 1 to 4 equal the earlier four-mode experiment at `35a8262` | `reference_four_modes_differences` (against `bench/custody/reference/four_modes_35a8262.json`) | |
| After a cut to 150 entries, replaying the older authentic checkpoint is accepted by `hmac_prefix` and rejected by `custodian_enforced` | `results[11]` (`truncate_150_replay_old_checkpoint`) | freshness if the custodian's own state is rolled back |
| Changes after the last commitment are accepted, also by the custodian | `results[3]`, `results[6]` (`truncate_250`, `rewrite_from_220`) | |

### Custody

| Claim | Command | Result and JSON path | Runtime | Privileges | Values | Does not show |
|---|---|---|---|---|---|---|
| 15 of 15 commits that do not extend the latest commitment are refused with the stated code, and journal and commitment stay unchanged | `python bench/custody/refusals.py` | `bench/custody/results/refusals.json`: `attempts`, `refused_with_state_unchanged`, `results[*].observed` | 1 s | none | fixed | that committed records are true |
| Running as another user, the agent is denied 17 of 17 operations on the custodian's state, code and process, while its commit over HTTP succeeds | `sudo python bench/custody/privsep.py` | `bench/custody/results/privsep.json`: `operations_denied`, `denials[*].errno`, `commit_over_http_succeeded` | 1 s | root, Linux | fixed; user ids and Python version vary | separate administration: root on the machine can do all of it. Only these 17 operations were tried |
| In 50 trials of SIGKILL during a burst of commits, no acknowledged commit was lost | `python bench/custody/kill9.py` | `bench/custody/results/kill9.json`: `lost_acknowledged_commits_total`, `results[*].lost_acknowledged`; kill points `results[*].killed_after_ack` | 50 s | none | the zeros and the kill points are fixed. `acknowledged_commits_total` (5,529 in the committed run) **varies** | power loss, kernel crash or disk failure; only the process is killed |
| Commit latency depends mainly on the size of the delta when posted directly, while full verification grows with the ledger | `python bench/custody/latency.py` | `bench/custody/results/latency.json`: `results[*].deltas[*].direct_post`, `.client_commit_file`, `results[*].full_verify_local` | 2 to 3 min | none | sizes and byte counts are fixed, **all times vary** and are never compared | networks, other storage, concurrent clients. `client_commit_file` also reads the whole file, so it grows too |

`tests/test_custody.py` covers restart, journal tampering and the protocol. The committed log
`bench/custody/results/pytest_test_custody.txt` (90 passed, as root) is compared test by test.
`pytest_full_suite.txt` records totals at the older commits it names, on four Python versions. The suite
has grown since, so those totals are not compared.

### Scripted governed refunds

Command: `sudo python -B bench/governed/scripted_matrix.py -o FILE` (without `-o` it overwrites
the committed file) · result: `bench/governed/results/scripted_matrix.json` · about 85 s · needs
the `live` extra; root only for the last run. Counts, refusals and outcomes are fixed; `timings` in
seconds and milliseconds, ports and user ids vary.

**No language model is involved.** The "model" is a lookup table.

| Claim | JSON path | Does not show |
|---|---|---|
| All eight runs reconcile, with 431 to 509 records checked and 0 mismatches each | `runs[*].reconcile.records_checked`, `.mismatches`, `.pass` | behaviour of a language model |
| The gateway refuses what policy or approvals do not allow, and only permitted refunds reach the synthetic business system | `runs[*].gateway_refusals_by_reason`, `runs[*].business_refunds`, `runs[*].approver_denials` | that a refund was justified |
| In each run the reconciler notices six kinds of tampering with copies of the output | `runs[*].reconcile.self_check` | that it notices every alteration; see `test_known_limit_*` in `tests/test_governed_refunds.py` |
| With three users, the agent's user is denied 32 of 32 operations on the services | `runs[7].isolation.check` | separate machines or administrators |

### Grounding verifiers

Deterministic checks, described in the README under "Grounding & traceability". No result file is
committed for the first two; the claim is that the tests pass.

| Verifier | Command | Runtime | Privileges | Does not show |
|---|---|---|---|---|
| Chain recompute, by a separate implementation, with 60 random one-byte mutations located | `python -m pytest tests/test_grounding.py::test_chain_recompute` | seconds | none | truth of the content |
| Report fidelity: rows, counts and citations in the HTML equal the ledger | `python -m pytest tests/test_grounding.py::test_report_counts_match_ledger` | seconds | none | truth of the content |
| Checkpoint custodian | see "Custody" above | | | |
| Action-log reconciliation | see "Scripted governed refunds" above, and `python -m pytest tests/test_governed_refunds.py` (about 13 min) | | root for some tests; they are skipped without it | what the `test_known_limit_*` tests pin |

### Stated in the README without a script

The README mentions 48,936 mutations of a 26-entry ledger made during development. No script or
output of that run is in the repository, so it cannot be reproduced from here. The 528
mutations above can.

## Live model evaluation

**One live run exists. Its evidence cannot be reconciled again.**

| | |
|---|---|
| Run | [Actions run 52939132081](https://github.com/vshalsh/agent-decision-ledger/actions/runs/52939132081), 2026-12-31, commit `4ed5839` |
| Model | Claude Sonnet 5.6 (`claude-sonnet-5-6`) |
| Shown in the job log | 12 cases, 43 model calls, 5 refunds; 339 records reconciled, 0 mismatches; ledger of 153 entries; 32 operations denied to the agent's user |

The run used `--discard-keys`. The reconciler needs the run's HMAC keys, so nobody can repeat its
result from the uploaded artifact. What remains is the job log and the artifact, which GitHub
deletes after its retention period (the artifact on 2027-03-31). Neither is archived in this repository,
and `scripts/reproduce.py` does not cover the run.

Measured by that run (`totals` in the artifact's `run.json`; started 2026-12-31T09:24:26Z, model
returned `claude-sonnet-5-6`). These figures come from a single run and are as reported by the agent process; no
independent measurement exists.

| Quantity | Value |
|---|---|
| Model calls / HTTP attempts | 43 / 43 |
| Input / output tokens | 76,601 / 8,138 |
| Ledger entries / refunds | 153 / 5 |
| Seconds summed over 12 cases: model | 75.392 |
| ledger append | 0.717 |
| gateway round trips | 0.093 |
| custody commit | 0.047 |
| approval | 0.004 |
| case total | 76.366 |

It is one run of twelve synthetic tickets on one model. It says nothing about how often a model
behaves in some way. A repeat would give other numbers, because the model's answers vary.

Ticket L-007 fixes this for later runs: it produces a bundle that can be verified again. Its place is
[evidence/live/](evidence/README.md); this section will then name the bundle and the command.

## Performance benchmarks (reserved for L-008)

Nothing here yet. Ticket L-008 will add scripts and results under `bench/perf/`. To add them to
the reproduction: one entry in `SPECS` that lists every timing field, one step in `STEPS`, and
a table here with the same columns. Until then the only performance evidence is the custody
latency above and the scripted timings, which are not a benchmark.

## The locked environment

`requirements/test.lock` and `requirements/live.lock` pin every direct and transitive
dependency of the two extras with SHA-256 hashes, for Linux x86_64 and CPython 3.12. The library
itself has no dependencies. The committed results were produced with CPython 3.13.18 and without the
lock files. The top-level package versions recorded in the matrix are compared and match.

To regenerate them, with [uv](https://docs.astral.sh/uv/) (0.11.32 was used), run the command at the top
of each file, `live.lock` first, because `test.lock` takes shared versions from it. uv keeps the
versions already in the file; add `--upgrade` to move to newer ones. Then install both into a new
virtual environment and run tier `all`.

The container's base image is pinned by tag only. [docs/RELEASE.md](docs/RELEASE.md) has the step
that adds the digest, and the steps for an archived release with a DOI.
