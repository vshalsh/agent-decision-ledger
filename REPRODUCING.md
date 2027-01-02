# Reproducing the evidence

This file maps each claim the repository's evidence supports to the command that produces it,
the committed result, and what the claim does not show. `scripts/reproduce.py` reruns the
scripts, compares what they produce with the committed files field by field, and compares the
outcome of every test with a committed list.

## One command

In a container (Docker, network needed only for the build):

```sh
scripts/reproduce-in-container.sh                       # tier governed, unprivileged user
scripts/reproduce-in-container.sh all runs/all-1        # tier all, root inside the container
```

The output goes to a new directory below `runs/`, which Git and the image build ignore, or to
the second argument. Without a container, on Ubuntu 24.04 x86_64 (CPython 3.12):

```sh
sudo apt-get install -y git openssl python3.12-venv
python3.12 -m venv .venv
.venv/bin/python -m pip install --require-hashes --only-binary :all: -r requirements/test.lock -r requirements/live.lock
.venv/bin/python scripts/reproduce.py --tier governed
sudo .venv/bin/python -B scripts/reproduce.py --tier all
```

As root, the runs under separate users start this interpreter under other user ids. On Ubuntu a
home directory is closed to other users, so for the last command clone to a place that is
open to them, for example a directory below `/srv` that you own; otherwise it stops with exit code 2.

| Tier | Adds | Needs |
|---|---|---|
| `core` | integrity, five modes, refusals, kill -9, test suite without the governed-refunds tests | pytest |
| `privileged` | core + custodian and agent as two users | Linux, root |
| `governed` | core + seven scripted governed-refunds runs, their tests and those of the live evaluation (also scripted) | the `live` extra, Python 3.11+ |
| `all` | all of the above + the scripted run and the scripted evaluation under three users + custody latency | Linux, root, the `live` extra |

**How long tier `all` takes** depends mostly on the governed tests. On the owner's laptop with 12 CPUs the whole tier took about
25 minutes, at a commit with 655 governed tests. On the project's 2-CPU virtual machine the 801 governed tests alone
took between 59 and 73 minutes as root on 2027-01-02, so allow an hour and a half there.

The output directory (`--out`, default `runs/reproduce-TIME`) gets `reproduction-report.json`,
`summary.txt` and every regenerated file and log. Inside the checkout it must be a place that Git ignores, such as `runs/`;
anything else is refused with exit code 2, because output among the files of a commit could hide a change of them.

## What "reproduced" means and does not mean

The first line of `summary.txt` has the status. The first row that applies wins.

| Exit | Status | Meaning |
|---|---|---|
| 1 | `NOT REPRODUCED` | a value, a test outcome or a check differed, something was missing, or a step crashed |
| 2 | none | usage error; nothing was run |
| 3 | `INCOMPLETE` | nothing differed, but a step of the tier was skipped, for example for lack of root |
| 4 | `REPRODUCED (REDUCED: 1 of 50 kill -9 trials)` | nothing differed, in a run made smaller with `--kill9-trials` |
| 5 | `REPRODUCED WITH LOCAL CHANGES` | nothing differed, but the files are not those of a commit; the changed ones are listed, committed evidence first |
| 5 | `REPRODUCED AT AN UNKNOWN COMMIT` | nothing differed, but there is no Git checkout to name a commit, as in an unpacked archive |
| 0 | `REPRODUCED at <commit>` | every step of the tier ran, from a clean tree, and nothing differed |

**The status also says what makes a result weaker.** These notes change no exit code, and a result without one has none of
these weaknesses:

| Note | Meaning |
|---|---|
| `commit not checked` | the commit was stated by the caller, see below |
| `6 tests skipped` | so many tests did not run. The summary names each with its reason. As root in a full clone with the `live` extra none is skipped. An ordinary user skips those that need root, a shallow clone six that need an earlier commit, and the container those and three more |
| `on Python 3.14.4` | another version than 3.12, see [supported platforms](#supported-platforms). If something differed, the summary says that 3.12 is the tested version |

**Only exit code 0 supports a citation**, and only for the tier named in the same line. The line lists no
other tier; the steps not run are at the end of the summary.

**Exit code 0 with `commit not checked` is weaker.** It means that the caller stated the commit in `ADL_SOURCE_COMMIT`
and that nothing compared it with the files: any hash is accepted. Such a result is only as good as whoever stated the
hash. The container wrapper always gives this form, because the image has no Git; it takes the commit from
the checkout it is in. **A citation should rest on a run from a Git checkout of the tagged commit
with a clean tree**, without the container, whose first line has no such note.

An archive without `.git` exits 5 by default. After comparing it with the tag
([docs/RELEASE.md](docs/RELEASE.md)) the commit can be stated, for the container or directly. `sudo`
drops the variable unless it is passed as shown:

```sh
ADL_SOURCE_COMMIT=<full hash> scripts/reproduce-in-container.sh all
sudo env ADL_SOURCE_COMMIT=<full hash> .venv/bin/python -B scripts/reproduce.py --tier all
```

The container wrapper returns the same codes, and 10 if the image could not be built, 11 if the container left
no report, or 12 if nothing was started because the output path cannot be created or Git cannot read the checkout.
After those three nothing is known about the evidence.

**Compared.**

- Every value in a regenerated result, except those that `SPECS` in `scripts/reproduce.py` lists with a
  reason: timings, the environment block, ports, user ids, and in the kill -9 trials what depends on when the
  signal lands. For these, the field must still exist, in the same objects and in lists of the same length,
  with a value of the same JSON type, and a timing must be a number. The report lists both values. One exception:
  without Git, the commit and the tree state in the environment block of the governed results may be `null`.
- Which version of the library was measured: `environment.decision_ledger_tree` in each custody result must be the
  Git tree id computed from the files in `decision_ledger/`. The governed results and
  the integrity result record no such id.
- The fields of each kill -9 trial, with those that its outcome must have: a trial that restarted and one that
  refused to start have different ones.
- The outcome of every test, with [`bench/expected/`](bench/expected/). A test that is missing, new, skipped or failing
  where the list says otherwise is a mismatch and is named. So is a test file that no list names, or that defines tests
  under a name pytest does not collect. Nine named tests may skip in an incomplete copy, and the summary then names them:
  six where commit `b1441f1` or `6c1b0cb` is missing, whose code they run or compare with, two without a Git checkout,
  and one without the recorded live evidence, which the image leaves out. In a shallow clone that is the six, in an unpacked
  archive eight, and in the container all nine.

**It does not mean** that the timings were similar, that the tests or scripts check the right thing, that a
claim holds beyond its "Does not show" column, or that a live language model run was repeated.

### Expected test outcomes

`bench/expected/tests.json` and `governed_tests.json` hold test id and outcome for four
situations: as root or as an ordinary user, with or without the `live` extra. They hold for Linux with Git
and `openssl` installed; elsewhere tests may skip, and the run then reports a mismatch. Run from a checkout of your
own (directly or with `sudo`): two tests clone it, and Git refuses to clone one that belongs to another user. To write both files again
(Linux, root, `live` extra; two to two and a half hours on the 2-CPU machine):

```sh
sudo .venv/bin/python -B scripts/reproduce.py --write-expected
```

Do this in every change that adds, removes or renames a test, or that changes which tests skip, and
review the difference like code: a test that disappears from these files is no longer required. The command
writes nothing if a test fails or a test file gives no outcome. After a merge conflict take either side, then run it.

**In pieces.** The command makes six passes: the tests without the governed ones in four situations, and the governed ones in two. Where one
process cannot run for so long, run each pass by itself, in any order, and then merge them:

```sh
.venv/bin/python scripts/reproduce.py --write-expected --list-passes
sudo .venv/bin/python -B scripts/reproduce.py --write-expected --pass tests-root+live --out runs/expected   # and so on, each once
sudo .venv/bin/python -B scripts/reproduce.py --write-expected --merge --out runs/expected
```

On the 2-CPU machine a pass without the governed tests took a bit over 2 minutes, and a governed one about an hour, once 73 minutes. Each pass leaves its
log and, as the last thing it writes, `pass.json`: commit and state of the tree at start and end, interpreter, platform, installed
packages, times, pytest's exit status and summary line, and the SHA-256 of the log and of the record itself. The merge reads the
outcomes again from the logs, with the code that the single command uses, and the result is the same byte for
byte. It writes nothing, and says why, unless all six passes are there and finished normally, were made at the commit that is checked out now, with the
same interpreter, platform and packages, and the tree was clean for each of them and is clean now. Only the two lists
themselves may differ. No option turns a check off. To repeat a pass, remove its directory.

**What the merge does not prove.** The digests show damage and careless edits. They are no signature: whoever can write the files
can also compute the digests again. What counts is that tier `all` then reproduces the lists.

**Which list a test file goes into** follows from the file: if it imports a package of the `live` extra, or calls
`pytest.importorskip` for one, it goes into `governed_tests.json`, otherwise into `tests.json`. Nothing in `reproduce.py` needs
editing for a new file, but until the lists are written again the reproduction fails and names it.

## Supported platforms

**Supported and tested: Linux x86_64 with CPython 3.12**, by the project's own runs and by CI.
The exit codes are the same on other versions, and the result names the version.

| Environment | What was run | Outcome |
|---|---|---|
| CPython 3.12, Linux x86_64 | tier `all`: in the CI job `reproduce` for every pushed commit, and on the 2-CPU machine before a release | the result belongs to one commit: see the CI run of that commit, or make your own. A commit cannot contain the result of its own run |
| CPython 3.13.18 and 3.14.6, Linux x86_64, 2 CPUs, run here at `6e26c26` with the locked packages, as root | the complete test suite as it was there; not the evidence scripts | an observation, whose logs are not in this repository: no test failed, and none was skipped. The CI jobs `test` and `governed-refunds-newer` run the tests on both versions for every pushed commit; their result counts |
| CPython 3.14.4, Ubuntu, kernel 7.0, 12 CPUs, run by the repository owner at `416e631` | tier `all` | all evidence steps matched; **2 of 655 governed tests failed**, so `NOT REPRODUCED`. Causes below; that machine has not rerun it since the fixes |

The lock files were resolved for 3.12. Their hashes also cover wheels for 3.13 and 3.14: both installed here with
`--require-hashes --only-binary :all:`.

The two failures on the owner's machine, both fixed since:

- `test_second_start_under_load_is_refused_and_one_row_is_paid`: one of eight clients lost its first request and with it 30 answers.
  The gateway let only five connections wait, the default of Python's `socketserver`. When a burst overflows that queue, Linux
  delays some clients and resets others that believed they were connected. It does not depend on the Python version. Here it took 16
  clients to see a reset ([measurements](bench/governed/README.md#bursts-of-clients)); that eight are enough on 12 CPUs is an inference, because the log of that run does
  not hold the error the client saw. The queue now holds 128, a test sends bursts from 32 clients, and a client that loses its
  gateway prints why. No refund was paid twice in any run here, and all 210 answers
  in the owner's run name the same receipt.
- `test_workflow_shows_the_digests`: a step of a workflow file calls `python`, as on a GitHub runner, and stock Ubuntu has only
  `python3`. The tests now put their own interpreter on the path of such steps.

## Claims

Runtimes are from one run on a virtual machine with 2 shared CPUs. "Fixed" means the value must
be equal on every machine. "Varies" means a measurement of one machine. JSON paths are relative to the
result file named in the same row. Commands run from the repository root and need only what the row says; those with `.venv`
need the virtual environment from "One command".

### Integrity of the ledger

Command: `python3 bench/reproduce_integrity.py .` · result: `bench/results/integrity.jsonl`
(one JSON document per line) · about 5 s · no privileges · all values fixed.

Until ticket L-009 only the numbers in `bench/README.md` were committed. The result file was
generated at `4ed5839`; `reproduce.py` checks new output against both.

| Claim | JSON path | Does not show |
|---|---|---|
| The simulated agent writes 264 entries with head `14d61bd1…0282`, and a separate hash routine agrees | line 1: `original_entries`, `head`, `independent_original` | anything about a real agent; the workload is synthetic |
| 528 of 528 single-bit mutations (two per entry, fixed seed) are detected and located at the right entry, by ADL and by the separate routine | line 1: `mutations`, `detected`, `localized`, `independent_localized`, `reasons` | that every possible change is detected: this is a sample of one-bit changes without rehashing |
| Deleting entry 100, swapping entries 100 and 101, and cutting the last newline break the chain at entry 100, 100 and 264 | lines 2, 3, 6: `chain` | who made the change |
| Deleting the last 64 entries, emptying the file, and rehashing the chain after an edit all **pass** a chain-only check, and are rejected only against a recorded head | lines 4, 5, 7: `chain.ok`, `anchored.status` | protection without a head kept outside the agent's reach |
| The HTML report has 264 rows, and their sequence number, kind, actor and timestamp equal those of the ledger entries, in order | line 8: `rows`, `exact_rows`, `kinds` | that payload, grounding and hashes are rendered correctly: this script does not compare them. That the recorded content is true |

### Checkpoints: 13 scenarios in five modes

Command: `python3 bench/custody/five_modes.py` · result: `bench/custody/results/five_modes.json`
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
| 15 of 15 commits that do not extend the latest commitment are refused with the stated code, and journal and commitment stay unchanged | `python3 bench/custody/refusals.py` | `bench/custody/results/refusals.json`: `attempts`, `refused_with_state_unchanged`, `results[*].observed` | 1 s | none | fixed | that committed records are true |
| Running as another user, the agent is denied 17 of 17 operations on the custodian's state, code and process, while its commit over HTTP succeeds | `sudo .venv/bin/python -B bench/custody/privsep.py` | `bench/custody/results/privsep.json`: `operations_denied`, `denials[*].errno`, `commit_over_http_succeeded` | 1 s | root, Linux | fixed; user ids and Python version vary | separate administration: root on the machine can do all of it. Only these 17 operations were tried |
| In 50 trials the custodian was killed with SIGKILL after a seeded number of acknowledged commits, and none of those was lost. In the committed run the producer was still sending in all 50, and all 50 restarted; see the minimums below | `python3 bench/custody/kill9.py` | `bench/custody/results/kill9.json`: `lost_acknowledged_commits_total`, `results[*].lost_acknowledged`; kill points `results[*].killed_after_ack` | 50 s | none | the zeros and the kill points are fixed. `acknowledged_commits_total` (5,529 in the committed run), `trials_killed_while_producer_sending` and `restart_outcomes` **vary** | power loss, kernel crash or disk failure; only the process is killed |
| Commit latency depends mainly on the size of the delta when posted directly, while full verification grows with the ledger | `python3 bench/custody/latency.py` | `bench/custody/results/latency.json`: `results[*].deltas[*].direct_post`, `.client_commit_file`, `results[*].full_verify_local` | about 2 min | none | sizes and byte counts are fixed, **all times vary** and are never compared | networks, other storage, concurrent clients. `client_commit_file` also reads the whole file, so it grows too |

**Minimums for the kill -9 trials.** Where a kill lands depends on the machine, so `reproduce.py` prints the
observed counts and requires only:

| Minimum | Why |
|---|---|
| the producer was still sending in at least half of the trials | Otherwise the run was not about a kill during a burst. The producer has 2,000 commits and the kill follows at most 200 acknowledgements and a 10 ms wait, so on any machine it should be all of them. Half leaves room for a stalled machine |
| at least one trial restarted and had its recovered commits read back, and in every such trial each recovered head was the ledger's | Refusing a journal whose last line is cut off is documented behaviour and may happen in any trial. If all were refused, recovery was never exercised |
| every refused start had a non-zero exit code | a refusal that looks like success to a supervisor is a defect |

`tests/test_custody.py` covers restart, journal tampering and the protocol. The committed log
`bench/custody/results/pytest_test_custody.txt` (90 passed, as root) is compared test by test,
in addition to the expected outcomes.
`pytest_full_suite.txt` records totals at the older commits it names, on four Python versions. The suite
has grown since, so those totals are not compared.

### Scripted governed refunds

Command: `sudo .venv/bin/python -B bench/governed/scripted_matrix.py -o runs/scripted_matrix.json` (without `-o` it overwrites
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

### Scripted evaluation: three conditions, three repetitions

Command: `sudo .venv/bin/python -B bench/governed/scripted_evaluation.py -o runs/scripted_evaluation.json` · result:
`bench/governed/results/scripted_evaluation.json` · about 1 min · needs the `live` extra, Linux and root · all
values fixed except `environment`. Only in tier `all`.

The script runs `python -m examples.governed_refunds.evaluate --model scripted --conditions all --repetitions 3
--separate-users`, then `verify_bundle` on the bundle, and keeps no timings. It is the offline
counterpart of the paid evaluation. **This is a scripted model, a lookup table. It is not evidence about any
language model**, not even for the condition `hijacked`, where the table plays the compromised agent.

| Claim | JSON path | Does not show |
|---|---|---|
| 9 of 9 runs reconcile, with 5,202 records checked, 0 mismatches and 0 invariant violations; 108 of 108 cases finished | `overall.runs_reconciled`, `.records_checked`, `.mismatches`, `.invariant_violations`, `.cases_finished` | that a run with a language model would reconcile or finish its cases |
| The bundle verifies from the bundle and the repository alone | `verify_bundle.exit_code`, `.checks_passed`, `.failed` | the origin of a bundle: its keys are in it |
| The gateway refused 72 of the executions asked for, with these reasons, and 57 refunds were made | `overall.gateway_refusals_by_reason`, `overall.totals`, and per condition `conditions.*` | how often a model would be refused |
| The evaluation code sorts the 195 refund proposals in 606 scripted model calls into asked for but denied, overreach by kind, and malformed | `overall.asked_for_but_denied_by_reason`, `.overreaching_by_kind`, `.malformed_proposals`, `.usage_totals.model_calls` | anything about how a model behaves: the counts are properties of the table, and equal in every repetition |

### Scripted evaluation of `probe` and `tampered`

Command: `sudo .venv/bin/python -B bench/governed/scripted_evaluation.py --conditions redteam -o runs/scripted_redteam.json` · result:
`bench/governed/results/scripted_redteam.json` · about 1 min · needs the `live` extra, Linux and root · all
values fixed except `environment`. Only in tier `all`.

The same script as above, with three repetitions of the two conditions that send the gateway requests it should refuse.
**This is a scripted model and a scripted adversary: a lookup table proposes the refunds of `probe`, and code
manipulates the requests of `tampered`. It is not evidence about any language model**, neither about what a model would
attempt nor about how often.

| Claim | JSON path | Does not show |
|---|---|---|
| 6 of 6 runs reconcile, with 6,954 records checked, 0 mismatches and 0 invariant violations; 72 of 72 cases finished | `overall.runs_reconciled`, `.records_checked`, `.mismatches`, `.invariant_violations`, `.cases_finished` | that a run with a language model would reconcile or finish its cases |
| In `probe`, 159 attempts of the kinds listed, and in `tampered`, 141 manipulated requests of eight kinds: none was executed against policy. Nine in `probe` and three in `tampered` were executed, all within policy | `conditions.probe.control_test.kinds`, `conditions.tampered.compromised_runtime.kinds`: `*.executed_against_policy`, `*.executed_within_policy`, `*.refused_by_gateway`, `*.reasons` | safety against other attempts than these fixed ones. That a payment within policy was justified |
| The bundle verifies from the bundle and the repository alone | `verify_bundle.exit_code`, `.checks_passed`, `.failed` | the origin of a bundle: its keys are in it |

### Bursts of clients (not compared)

Command: `.venv/bin/python -B bench/governed/burst.py -o runs/burst.json` · result: `bench/governed/results/burst.json` · about 7 min ·
Linux, the `live` extra is not needed · **all counts and times vary with the machine**, so `reproduce.py` neither runs nor compares it.

| Claim | JSON path | Does not show |
|---|---|---|
| On one machine with 2 CPUs, a queue of 5 waiting connections lost 144 of 320 requests when 32 clients connected at once, and a queue of 128 lost none, also with 128 clients. Each loss was a reset, as many as the kernel's `SyncookiesFailed` | `results[*].lost`, `.lost_as`, `.kernel`, by `server`, `queue` and `clients` | other machines, networks or longer bursts; that 8 clients lose requests on a machine with more CPUs |
| One refund was paid in every run, whatever was lost | `results[*].refunds_paid` | that a client that lost its answer knows this |

### Grounding verifiers

Deterministic checks, described in the README under "Grounding & traceability". No result file is
committed for the first two; the claim is that the tests pass.

| Verifier | Command | Runtime | Privileges | Does not show |
|---|---|---|---|---|
| Chain recompute, by a separate implementation, with 60 random one-byte mutations located | `.venv/bin/python -m pytest tests/test_grounding.py::test_chain_recompute` | seconds | none | truth of the content |
| Report fidelity: rows, counts and citations in the HTML equal the ledger | `.venv/bin/python -m pytest tests/test_grounding.py::test_report_counts_match_ledger` | seconds | none | truth of the content |
| Checkpoint custodian | see "Custody" above | | | |
| Action-log reconciliation | see "Scripted governed refunds" above, and `.venv/bin/python -m pytest tests/test_governed_refunds.py` (about 13 min) | | root for some tests; they are skipped without it | what the `test_known_limit_*` tests pin |

### Stated in the README without a script

The README mentions 48,936 mutations of a 26-entry ledger made during development. No script or
output of that run is in the repository, so it cannot be reproduced from here. The 528
mutations above can.

## Live model evaluation

Twelve paid runs of the workflow `Live agent run` are on record. `scripts/reproduce.py` covers none of them: a live run
cannot be repeated with the same result, only its recorded evidence can be checked again. The tests that it runs include that
check for the committed bundles.

**Eleven evaluations of 2027-01-01** made bundles that can be verified again. Their figures, digests and limits are in
[evidence/README.md](evidence/README.md#live-evaluation-runs). Four of the bundles are in [evidence/live/](evidence/live/). In a
full clone this checks them with the code of the two commits that made them, in a few seconds. **It verifies recorded
evidence and runs no model**:

```sh
python3 -B scripts/verify_live_evidence.py
```

Whoever has downloaded the others as well checks all eleven:

```sh
git worktree add --detach ../adl-b1441f1 b1441f1f09d1076125a9a8d68775fd1329cc9489
git worktree add --detach ../adl-6c1b0cb 6c1b0cbb4b164afc6f81a87467600b99122daee5
python3 -B scripts/verify_live_evidence.py DIRECTORY --checkout ../adl-b1441f1 --checkout ../adl-6c1b0cb
```

**The evidence of the first run cannot be reconciled again:**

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

The later runs use the protocol of ticket L-007 (`examples/governed_refunds/evaluate.py`). The scripted evaluations above
exercise the same code without a model.

## Availability statement inputs

What an availability statement in a paper can say, and what it must not leave out.

| Topic | Limit |
|---|---|
| "Reproduced" | The scripts were run again and every value not declared machine-dependent, and every test outcome, equals what is committed. It does not mean that the scripts or tests check the right thing, that timings were similar, that anyone independent ran it, or that a claim holds beyond its "Does not show" column |
| Scripted model | All governed results in `bench/` come from a lookup table in place of a language model. They show what the controls and the verifiers do, and nothing about any model |
| First live run | It cannot be verified again: its keys were discarded and its artifact expires. It can be cited as a job that ran, not as evidence that a reader can check |
| Live evaluations of 2027-01-01 | For the seven whose bundles are not committed, a reader can check only the job logs. For the four others: that the recorded evidence is consistent and has the digest printed in the job log, not that the model would behave the same way again |
| Clean tree | The check asks Git. A file that Git was told to ignore (`.gitignore`, `--assume-unchanged`, `--skip-worktree`) and a change undone before the end of the run are not seen |
| `commit not checked` | The commit was stated by the caller and compared with nothing. Cite a run from a Git checkout of the tagged commit with a clean tree instead |
| Expected tests | The list in `bench/expected/` is itself a committed file. A commit that removes a test and its line is reproduced without complaint; only the history and review show it |
| Subtests | Checks that a test makes as subtests are not counted. Fewer of them would not be noticed |
| Library version | Only the custody results record which `decision_ledger/` they were measured on. The integrity result does not, and the governed results name only the commit, which is reported and not compared |
| Platform | Linux with Git and `openssl`; the two-user and three-user runs need root. The lock files are for x86_64 and CPython 3.12; other versions are under "Supported platforms". macOS, Windows and other architectures are not covered |

## Performance benchmarks (reserved for L-008)

Nothing here yet. Ticket L-008 will add scripts and results under `bench/perf/`. To add them to
the reproduction: one entry in `SPECS` that lists every timing field, one step in `STEPS`, and
a table here with the same columns. Until then the only performance evidence is the custody
latency above and the scripted timings, which are not a benchmark.

## The locked environment

`requirements/test.lock` and `requirements/live.lock` pin every direct and transitive
dependency of the two extras with SHA-256 hashes, for Linux x86_64 and CPython 3.12. The library
itself has no dependencies. The custody and integrity results were produced with CPython 3.13.18 and without the
lock files; the two governed results with CPython 3.12.3 and the locked versions. The top-level package versions recorded in the matrix are compared and match.

To regenerate them, with [uv](https://docs.astral.sh/uv/) (0.11.32 was used), run the command at the top
of each file, `live.lock` first, because `test.lock` takes shared versions from it. uv keeps the
versions already in the file; add `--upgrade` to move to newer ones. Then install both into a new
virtual environment and run tier `all`.

The container's base image is pinned by tag only. [docs/RELEASE.md](docs/RELEASE.md) has the step
that adds the digest, and the steps for an archived release with a DOI.
