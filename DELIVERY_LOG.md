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
