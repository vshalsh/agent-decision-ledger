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
