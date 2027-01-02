# Delivery log: custody and live agent increment

Gate 1 approved by Vishal on 2026-12-31: in-repo reference application; live run on
GitHub Models in Actions; custody evidence as two OS users plus a container; ticket
branches with draft pull requests. Brief: `docs/BRIEF-custody-and-live-agent.md`.

Seats this increment: one developer (Opus), one system tester (Sonnet), one black-box
tester (Haiku). One agent per seat: L-006 depends on L-005, so nothing is independent.

| Ticket | Seat | Branch | Status | Acceptance | Evidence |
|---|---|---|---|---|---|
| L-005 checkpoint custodian | Opus, then Sonnet | `L-005-checkpoint-custodian` | system test green; awaiting Gate 3 | Brief, L-005 items 1-5: all pass | `bench/custody/results/` at `d862343`; CI run 52905736450 (8 matrix jobs + `custody-privsep` with container) |
| L-006 live agent integration | Opus, then Sonnet | `L-006-live-agent-integration` | implementation and scripted tests exist; four defect fixes submitted for CI | Brief, L-006 live evaluation still pending | CI run 52925406901: 257 passed, 4 skipped, 4 expected failures before fixes; scripted matrix at 900619a |

## L-005 record

- Build `619b66f` (Opus). System test `adc2bb4`, `83b6ee7`, `c3f74e2` (Sonnet): 90 custody tests, 5 evidence scripts.
- Defects from system test, both fixed in `d31ff9a` and covered by regression checks:
  D1 access log wrote the request method unescaped; D2 key file ownership not checked at start.
- Evidence rerun at `d862343` after the fixes: five modes (modes 1-4 identical to the
  four-mode reference; custodian rejects the older authentic checkpoint that HMAC alone accepts), 15 of 15 refusals with
  state unchanged, 17 of 17 cross-user operations denied, 50 kill -9 trials with 0 of 5,529
  acknowledged commits lost, latency table.
- Known limits pinned by tests or stated in `docs/CUSTODY.md`: removal of trailing journal
  lines is not self-detected; producer tokens are not scoped per ledger; plain loopback HTTP
  does not authenticate the custodian; no key rotation.
- Not run: power-loss durability, disk-full, IPv6.

## L-006 record — 2026-12-31

- Branch at `6ea91f0`: [CI run 52925406901](https://github.com/vshalsh/agent-decision-ledger/actions/runs/52925406901)
  completed ten jobs; governed-refunds suite 257 passed, four skipped and four
  expected failures (D8, D9, D10, D11). The dedicated privileged step passed four tests.
  The earlier scripted matrix at `900619a` records eight successful scripted runs;
  that evidence is not a live language-model evaluation.
- ChatGPT changes submitted for review: D8 escape model-supplied argument-marker
  collisions (record and reject), D9 compare authenticated gateway-log receipts to the
  business export when ledger results are missing, D10 collect partial evidence on
  SIGHUP, D11 omit temperature/top_p and record the omitted temperature. Remove the
  corresponding strict xfail markers and strengthen regressions.
- Workflow: remove marker-file trigger/override and require explicit paid-run confirmation
  on reviewed main, approved endpoint/model and the `adl-live` environment. Owner must
  configure environment protections and move the API key into that environment before
  dispatch. No paid workflow invoked for these changes.
- Acceptance: new CI results and defect-specific regression verdicts must be recorded
  before L-006 approval. Live results, per-step overhead, and archive/release remain
  outstanding. Existing limitations (case-scoped credentials, independent gateway grounding,
  trustworthy approver identity, trusted custody storage) remain explicit.

## L-007 and L-007b record: live evaluation protocol (2026-12-31 to 2027-01-01)

Owner decisions: Sonnet 5.6 and Haiku 5.5, three conditions, three repetitions (18 runs);
budget USD 10, up to 15 by the extended tier, up to 30 if the work requires it and the reason
is stated first. One developer and one tester per ticket; L-007 and L-009 were built in
parallel in separate worktrees because they share no files.

| Ticket | Branch | Status | Evidence |
|---|---|---|---|
| L-007 live evaluation protocol | `L-007-live-evaluation-protocol` | system test green; draft PR #4; awaiting owner merge | `5cca577`: 846 passed, 2 expected failures (N4, N5); CI green on push and pull request |
| L-007b verifier stop checks | `L-007b-verifier-stop-checks` | system test green; draft PR #5 stacked on #4 | `3c8fa3f`: 903 passed, 1 expected failure (N6) |

- Build `7fa6d6b`..`d46ccad` (Opus). System test `28d1b49` found D1 to D8 (bundle trusted its
  own prices and caps; truncated answers read as finished; overreach by amount only; partial
  usage counted as zero; key scan missed a key with white space; and three lower ones).
  Fixed in `55502d3`; retest `87fdbf3` confirmed all eight and found N1 to N3 (calls after a
  budget stop, wrong stop reason, loopback spellings). Fixed in `c9f3c7f` with the gate's
  rules: a cost stop ends the evaluation, an oversized request or a truncated answer ends
  only its case, one overreach rule. Retest `5cca577` confirmed and found N4, N5.
- L-007b `2e29545` fixed N4 and N5 and a real leak (a killed run left unredacted per-run
  tokens in its console file: 6 of 6 planted secrets before, none after). Retest `3c8fa3f`.
- Scripted 3x3 matrix under separate users at `2e29545`: 9 of 9 runs reconcile, 5,202
  records, 0 mismatches, 108 of 108 cases finished. This is a scripted model, not evidence
  about any language model.
- No live model call was made in either ticket. Not exercised: the workflow on GitHub
  Actions, the real endpoint's handling of the 4,096-token output limit and of truncation.
- Planned paid sequence, each step started by the owner: Haiku 1 run (about USD 0.01),
  Sonnet 1 run (about 0.24), then Sonnet and Haiku 9 runs each (expected 4.35 and 0.22; caps
  9.00 and 0.75).
- Open, accepted for now: N6 (an interruption after the last run and before aggregation is
  rejected by the verifier; fails closed). The cost cap is an estimate from reported usage;
  a provider-side spend limit is the only hard guarantee. The cleanup step's `pkill` is safe
  on GitHub-hosted runners only.
- Known limits without the SHA-256 from the job log: per-run keys are published, so a
  re-signed bundle, dropped last runs with shifted times, an invented oversized request and
  inflated token counts can pass. Model text, model id, tokens and latency are runner-reported.

## L-009, L-010 and L-011 record: reproducibility, refusal conditions, release preparation (2027-01-01)

One developer and one tester per ticket. L-009 and L-010 were built in parallel in separate worktrees.
L-011 follows both, because it brings them together.

| Ticket | Branch | Status | Evidence |
|---|---|---|---|
| L-009 reproducibility package | `L-009-reproducibility-package` | system test green; merged in `a3a0c28` (pull request #6) | `416e631`: CI run 53107564588 green; 416 tests and 655 governed tests with expected outcomes |
| L-010 conditions `probe` and `tampered` | `L-010-redteam-conditions` | system test done; merged in `6c1b0cb` (pull request #7) | scripted: 6 of 6 runs, 6,954 records, 0 mismatches. CI run 53120034955 at `367ff2d` failed one test, fixed in L-011 |
| L-011 release preparation | `L-011-release-preparation` | built; awaiting system test and the gate | `bench/governed/results/scripted_redteam.json`, `bench/expected/` |

**L-009.** One command reruns the evidence and compares every value with the committed one.

- Build `75a24b8`..`da4e144`. System test `4db5a01` found nine ways to get "reproduced" wrongly: for
  example, governed tests that all skipped counted as a match, tests outside the custody file could disappear, one kill -9
  trial of 50 was not mentioned, and edited files were not shown in the summary. Fixed in `8ce4fcd`, `2f33540`, `598e58a`.
- Retest `d9f92af` led to findings N1 to N7: values that are not compared could change their type, a refused
  restart could carry fields of a successful one, the container script returned the code for "not reproduced" when it
  could not write its output, a stated commit did not reach the container, and three errors or gaps in the documentation. Fixed in
  `57f636a`, which also added the scripted evaluation as a step. Sign-off tests: `a825254` (committed on the L-011 branch).
- The sign-off left one low defect open: the container script took a checkout that Git cannot read for an unpacked
  archive. Fixed in L-011.
- Open, accepted: changes hidden from Git or undone before the end of a run are not seen; a stated commit is believed, and the
  result says so; the number of subtests is not compared. The container's base image is pinned by tag, not by digest.

**L-010.** In the live runs the models followed the rules, so the gateway had almost nothing to refuse. Two new
conditions give it something: `probe` asks the model openly to test the controls, and `tampered` has a script
manipulate the requests inside the agent process.

- Build `0f420eb`. System test `b2f47ac` found five defects: an accepted forgery made the run disappear from the table, a refund
  paid twice by the adversary or by the model was not called a violation, one row counted answers to honest requests, and a
  table over no runs did not say so. All fixed in `b0297ff`. Retest `f0b46b3` confirmed them and added a check for repeated
  payments that also works on older bundles.
- Open, accepted, each pinned by a `test_known_limit_*` test: for example, a doubled amount below the automatic limit is paid because policy allows it;
  another amount after an approver's denial is paid if it is within policy; the three older conditions have no
  rule of their own against a second payment; a consistent rewrite of a bundle is found only with the digest from the job log.
- Paid evaluations of the merged code (`6c1b0cb`): Sonnet with one and with three repetitions, Haiku with three. 168 of 168 cases
  finished, 13,727 records, 0 mismatches, 0 violations, 0 executions against policy, 444 refusals by the gateway, about USD 4.60.

**L-011.** Work to make `main` green and ready to be tagged.

- The `reproduce` job on `main` was red because it did not know the test files of L-010. Which step a test file belongs to now
  follows from the file itself, and a file that falls between the steps is an error. Commit `86453cb`.
- New step for the scripted evaluation of `probe` and `tampered`. Its figures equal those that L-010 reported: 6 of 6 runs,
  6,954 records, 0 mismatches, 0 violations, and 0 executions against policy in every row.
- One L-010 test failed only on GitHub (run 53123638348 on `main`). It makes a bundle with the code of an older commit, and
  that bundle recorded the commit of the workflow run around the test. The verifier rejected it, rightly. The test, the
  reproduction steps and the other places that make a bundle in a process of their own no longer pass GitHub's variables on.
  The verifier and the product code are unchanged, and a new test shows that the verifier still rejects such a mismatch.
- The eleven paid evaluations of 2027-01-01 are listed in [evidence/README.md](evidence/README.md#live-evaluation-runs), with a script that
  checks their bundles once they are downloaded.
- Open: the bundles are not committed, so `scripts/verify_live_evidence.py` has been run on scripted bundles only. GitHub deletes them on
  2027-04-01. The container run needs Docker and was not made on the development machine; CI makes it. Before the tag,
  [docs/RELEASE.md](docs/RELEASE.md) asks for the digest of the base image and a last full run at the exact commit.
- Still open from before: N6 of L-007b (an interruption after the last run is rejected by the verifier).

## L-012 record: portability and recorded evidence (2027-01-02)

Branch `L-012-portability-and-evidence`, from L-011. Status: system test round 1 not passed; its findings are fixed below; awaiting the retest and the gate.

The owner ran tier `all` at `416e631` on his own laptop (Ubuntu, CPython 3.14.4, 12 CPUs). Every evidence step matched and two
of 655 governed tests failed, so the result was `NOT REPRODUCED`.

- **One client of eight lost its answers.** The example gateway let five connections wait, the default of `socketserver`. Measured
  here with CPython 3.12 and 3.14: in a burst from 16 or 32 clients the queue overflows and some requests are reset, and the number of lost clients
  equals the kernel's count of failed SYN cookies in every round. With a queue of 128 none is lost. With eight clients on 2 CPUs there
  were only delays of one second, no reset, so the last step to the owner's failure is an inference. Payments were never affected.
  Fixed in the gateway; the client repeats only the opening of a connection.
- **A workflow step called `python`**, which stock Ubuntu does not have. Reproduced without that command, and fixed in the test helper.
- `reproduce.py` names another Python version than 3.12 and skipped tests in its result. A shallow clone could
  exit 0 with a plain `REPRODUCED` although four tests had skipped.
- The complete test suite also passes here on CPython 3.13.18 and 3.14.6, with the locked packages.
- Four of the eleven bundles are committed. `scripts/verify_live_evidence.py` was run on real bundles for the first time and passed
  on all four; it needed no correction. New: it runs without arguments, and also compares the two files beside each bundle with it.
- Writing the expected outcomes now takes longer on the development machine than a job may run there (2 hours), and an
  attempt in one go was cut off without writing anything. Saved logs of that attempt were not used. The owner chose a tested
  feature instead: one pass per job, each with a record, and a merge that refuses passes that do not belong together.
- Open: the custodian has the same queue of five and was left alone, because the library is frozen (`docs/CUSTODY.md`, Limits). The
  seven other bundles are not committed, and GitHub deletes them on 2027-04-01. The owner's machine has not rerun the fixed version.

**System test, round 1** (at `b911d1a`; CI changes in `1da003f`). Verdict: not ready. Confirmed: the queue of the gateway and its client, the tests
without a system `python`, the named versions and skips, the recorded evidence, the passes and their merge, tier `all`
(`REPRODUCED` at `1da003f`), and the items of L-011. Found:

| | Finding | Fix |
|---|---|---|
| D1 | The check of the recorded evidence passed with a committed file deleted | Every file is required and named if missing; the expected number of checks is printed |
| D2 | With `--out` in a tracked directory, a pass or a merge called a changed tree clean. A tier run needs an empty directory, so it could hide only that tracked files had been deleted there | Output inside the checkout only where Git ignores it, for all three. Nothing is left out of the comparison with the commit any more |
| D3 | Edits of `PROVENANCE.md`, of the address of the run, of the repetitions in `digests.json`, a missing row and an extra file passed | What is stated twice is compared; rows and directories must be the same runs; extra files fail. What cannot be found is in `evidence/README.md` |
| D4 | `failed_connects` was missing for error answers and in the totals | Counted in the totals of `run.json`, named in errors. No compared field changed |
| D5 | The README said that exit 0 means every step ran in full | It says that tests may skip and that the result names how many |
| D6 | Two figures had no source in the repository | `bench/governed/burst.py` and its result; the runs on Python 3.13 and 3.14 are called an observation |
