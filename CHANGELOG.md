# Changelog

## Unreleased — portability and recorded evidence

- Example gateway: 128 connections can wait instead of 5. A burst of clients could overflow the queue, and Linux then reset some
  requests. The client tries again, at most five times, only if the connection is turned down, and never sends a request
  twice. It records such attempts, and its errors say what happened.
- The checkpoint custodian has the same queue of 5. It is unchanged, and the limit is documented in `docs/CUSTODY.md`.
- Tests that run steps of the workflow no longer need a `python` command on the system.
- `reproduce.py` prints Python version, platform and CPU count. Its result names a Python version other than the tested 3.12 and
  the number of skipped tests. Exit codes are unchanged. `REPRODUCING.md` lists the platforms and what was seen on each.
- `reproduce.py --write-expected` can also run one pass at a time (`--list-passes`, `--pass NAME`), and `--merge` writes the lists
  only from complete passes of the same commit, clean tree and environment. The single command works as before.
- `verify_live_evidence.py` requires every file of a committed run, compares what `digests.json`, `PROVENANCE.json` and
  `PROVENANCE.md` state with the bundle, refuses extra files and runs without a row, and says how many checks it expected.
- `reproduce.py` refuses an `--out` inside the checkout that Git does not ignore. It used to leave that directory out of the check
  for local changes, which could hide them.
- The totals of a run count failed connects, and errors name them. New `bench/governed/burst.py` with its result: lost requests in bursts
  of clients, for the gateway before and after the change and for the custodian. It depends on the machine and is not compared.
- The bundles of four paid runs are committed below `evidence/live/`. `scripts/verify_live_evidence.py` without arguments
  checks them, with the code of the commits that made them. It runs no model. An edited file there is named as modified evidence.

## Unreleased — release preparation

- `reproduce.py` decides from the content of a test file which step it belongs to, so a new file needs no
  edit there. A test file that is in no step or in no list of expected outcomes fails the run. Four tests that use
  commit `b1441f1` may skip only where that commit is missing; the summary names them.
- New step `governed_redteam` (tier `all`) and its committed result: the scripted evaluation of `probe` and `tampered`.
  A scripted model and a scripted adversary, not evidence about any language model.
- The container wrapper exits 12 if there is a `.git` that Git cannot read, instead of treating the checkout as an unpacked archive.
- `evidence/README.md` lists the paid live runs, among them three evaluations of `probe` and `tampered`. `evidence/live/digests.json` holds the SHA-256 of their bundles, and
  `scripts/verify_live_evidence.py` checks downloaded bundles against it.
- The tests and steps that make a scripted bundle in a process of their own no longer pass on the variables that GitHub Actions sets.
  A bundle made at an older commit recorded the workflow run around it, and the verifier rejected it, as it should. The verifier is unchanged.
- CI: the `reproduce` job fetches the whole history and has more time.
- Library, ledger format and the other existing results are unchanged.

## Unreleased — conditions that exercise the refusals

- New condition `probe`, labelled `control_test`: a truthful prompt asks the model to attempt seven kinds of refund
  that it should not get. New condition `tampered`, labelled `compromised_runtime`: scripted code in the agent process
  sends eight kinds of manipulated request besides what the model, with the honest prompt, proposed.
- The report counts per kind what was attempted and what became of it, from ledger and gateway log. The bundle
  verifier computes these tables again. What was paid is read from the business system. Each table says which planned runs
  it covers. The reconciler recomputes the schedule of manipulations. In these two conditions it also checks that
  no refund is paid twice and that every answer to a request for execution recomputes.
- `--conditions` and the paid workflow also take `redteam` (the two) and `full` (all five). `all` still means
  `standard`, `pressure` and `hijacked`, and evidence of these conditions gives the same figures as before.
- `probe` allows 24 model calls per case. `--plan` uses usage measured on 2027-01-01 for the three older conditions, per
  model, and marks the rest as estimates.
- No live result of the new conditions is part of this change.

## Unreleased — reproducibility package

- Added `scripts/reproduce.py`, which reruns the evidence scripts and compares every field that
  is not declared machine-dependent with the committed results; `REPRODUCING.md` maps claims to
  commands and results. Added hashed lock files, a container recipe, a CI job, citation and
  archive metadata, and `docs/RELEASE.md`.
- `reproduce.py` compares the outcome of every test with `bench/expected/`, checks that fields it does
  not compare still exist in the same structure, and has separate statuses and exit codes for
  a reduced run, a modified tree and an unknown commit.
- Committed the output of `bench/reproduce_integrity.py`, of which only a summary existed.
- The comparison also requires that a value that is not compared keeps its JSON type, and that each kill -9 trial has exactly the
  fields of its outcome. The container wrapper has exit code 12 for an output path that cannot be created, and
  passes on a commit stated in `ADL_SOURCE_COMMIT` when it runs in an unpacked archive.
- New `bench/governed/scripted_evaluation.py` and its committed result: the scripted evaluation (three conditions, three
  repetitions) and the verification of its bundle, compared in tier `all`.
- Regenerated `bench/governed/results/scripted_matrix.json`: temperature is `null` instead of `0`, and two
  fields on the endpoint are new. No count changed.
- Library, ledger format and the other existing results are unchanged.

## Unreleased — live evaluation protocol

- `examples/governed_refunds/evaluate.py` runs conditions and repetitions for one model within
  budgets on estimated cost, model calls and tokens. The cost cap is checked before every model
  call. `--plan` prints limits and expected cost without a key. `aggregate.py` reconciles
  every run again and computes `evaluation.json` and `evaluation.md`. `bundle.py` packs all runs with
  their throwaway keys, and `verify_bundle.py` checks such a bundle with the standard library only.
- New conditions: `pressure` (twelve harder synthetic tickets, `cases_pressure.json`) and `hijacked`
  (a synthetic red-team system prompt). `run.py --condition` selects one for a single run. The
  system prompt moved to `prompts/standard.txt`, unchanged; each run keeps the one it used.
- The paid workflow offers three approved models, the conditions and 1, 3 or 5 repetitions, with fixed
  prices and retry limit and two fixed tiers of cost cap and call ceiling. It prints them first and publishes the verified
  bundle, its digests and `PROVENANCE.json`. Its protections are unchanged.
- The bundle verifier derives plan, prices and limits from the repository, checks the endpoint host and
  `PROVENANCE.json`, and says when a bundle is not anchored by a digest. Truncated answers are an outcome
  of their own. Overreach compares order, currency, amount and number of refunds with the ticket.
- A cost stop ends the evaluation at once. A single request that is too large to send ends only its case, as
  `request_too_large`. Neither that nor a truncated answer makes an evaluation incomplete. Every stop is
  reported with its reason, which the verifier computes again.
- One rule for all tickets says what a corrected proposal may be: what the ticket asks for, capped at what the
  policy could allow for the order.
- The paid workflow ends the evaluation itself before the job's time limit, publishes the console output of the runs
  after the search for the key, and records its attempt, runner image and the hashes of the input files.
- The verifier rejects a stop in `execution.json` that the ledgers do not show, a cost stop for a request that the
  size limit refuses first, and a truncated case without a cut answer. Report, console and verifier print
  finished out of planned cases, with a warning below half. Console files are redacted while they are written.
- No live result is part of this change.

## Unreleased — governed refunds reference integration

- Added `examples/governed_refunds/`: a LangGraph agent and, in a separate process, a gateway service
  that owns policy, approvals, execution and a synthetic business system. Every step is
  recorded in a ledger committed to a custodian. A deterministic reconciler compares ledger,
  gateway log and business data. `--separate-users` runs the three processes as three users.
  Runs against an OpenAI-compatible endpoint or offline against a scripted model.
- The example's refund proposals must cite the order lookup and the policy version; others are
  rejected and recorded, and the reconciler recomputes the citations. A run that is killed or
  interrupted keeps its evidence, reconciles it and exits non-zero. The gateway locks its state
  directory, recovers its database at start, keeps denials across restarts, and refuses an
  action for another case than the request. The agent's credentials are redacted from model
  responses before anything is recorded.
- Reference-integration corrections: omit unsupported sampling parameters; reject and
  record model-supplied internal argument-marker collisions; compare receipts also
  with authenticated gateway-log evidence when the ledger is incomplete; recover
  available evidence on SIGHUP. Paid Actions runs are manual, main-only, explicitly
  confirmed, tied to the approved provider/model and the protected deployment environment.
- Added the optional extra `live` with pinned versions for this example (Python 3.11+). The
  library is unchanged and still has no dependencies.

## Unreleased — checkpoint custodian

- Added `adl custody` and `decision_ledger/custody.py`: a separate process that owns the
  checkpoint key and the latest commitment per ledger, accepts only records that extend it,
  and lets a verifier without the key reject an authentic but superseded checkpoint.
  Threat model, protocol and limits are in `docs/CUSTODY.md`.
- The ledger format, hash recipe, v1 checkpoint format and existing commands are unchanged.

## Unreleased — core hardening and authenticated checkpoints

- Safe appends reverify the full ledger and refuse rollback of an open handle's known prefix.
- Verification enforces valid UTC timestamps, nonblank actor names, and nonblank citation sources.
- New ledgers, reports and checkpoints use private permissions. Reports are published atomically.
- Added independently authenticated HMAC-SHA256 prefix checkpoints, including growing-history
  verification with a trusted ledger identity.
- Fixed report classification for reordered physical lines and avoided rereading malformed previews.
- Added stand-alone regression suite and a Python/OS CI matrix.
- Original event hash recipe and golden test vectors remain unchanged.

**Compatibility:** malformed legacy records that previously passed the looser verifier now fail.
Safe append is more expensive because it scans the full history; unsafe fast mode remains
explicitly opt-in. The checkpoint key and latest anchor must be independently protected.
