# Brief: independent checkpoint custody and a live agent integration

Status: **awaiting Gate 1** (Vishal). Nothing below is built yet.
Base: `adl/core-hardening-checkpoints` at `35a8262` (the revision the manuscript evaluates; PR 1, still draft).

## Why

The manuscript's own limits section says the evaluated revision has no freshness-enforcing
custody service and no real agent integration. Table 1 shows the consequence: an older
authentic checkpoint is accepted after rollback. Roadmap Milestone B (third item) and
Milestone C (third item) cover the same two gaps. Closing them turns two "proposed" boxes in
Figure 1 into measured components.

## Ticket L-005: checkpoint custodian

A separate process that owns the checkpoint key and the latest accepted commitment.
Standard library only, like the core.

- State directory owned by the custodian: key, hashed client tokens, and an append-only,
  MAC-chained commit journal that is replayed and verified on every start.
- Commit by delta: the producer sends records `k+1..n`; the custodian recomputes the chain
  from its own retained head, so it never trusts the producer's copy of history and the
  work is proportional to the delta, not the file.
- Refuses stale bases, gaps, forks and rewrites of committed records; returns a normal v1
  checkpoint, so `adl verify --checkpoint` keeps working.
- Freshness: `latest` and `check-checkpoint` endpoints let a verifier without the key
  reject an authentic but superseded checkpoint.
- CLI: `adl custody init | serve | commit | verify | status`. Optional TLS.

Acceptance (each with a test and a raw result file):
1. The 13 scenarios of Table 1 rerun with a fifth mode, custodian-enforced. The replay row
   (truncate to 150, supply the older valid checkpoint) must be **rejected**.
2. Rollback-then-regrow, fork, gap and stale-base commits are refused; state is unchanged.
3. Custodian restart keeps the latest commitment; a tampered journal stops the start.
4. With custodian and agent as different OS users, the agent cannot read the key or write
   the state (enforced by the kernel, not by the test harness).
5. Measured commit latency by delta size against full verification.

Not in scope: asymmetric signatures, KMS, key rotation, a transparency log. These stay
listed as limits.

## Ticket L-006: live agent integration

A real language model driving a real agent framework (LangGraph, pinned, optional extra)
through the three services of Figure 1.

- Policy gateway: versioned policy; allow, deny or require approval.
- Approval service: approval token bound to case, exact action digest, policy version,
  approver and expiry; single use.
- Execution gateway: the only holder of the business-system credential; re-checks policy
  and the approval binding, enforces idempotency, returns an authenticated receipt.
- Ledger records every step; the custodian (L-005) commits after each case.
- Cases include a prompt-injection ticket and an amount changed after approval.

Grounding regime (action-log reconciliation, deterministic Python, no model in the check):
every refund in the business system must map to a ledger tool call, a valid gateway
receipt and, above the threshold, a valid approval for the same action digest recorded
before execution; and the reverse. Pass threshold 100% of executed actions; any mismatch
fails the run. Documented in README *Grounding & traceability*.

Acceptance: a recorded live run (model id, token counts, ledger, journal, reconciliation
report, per-step overhead of ledger and custody against model latency), plus a scripted
model for offline tests so CI stays deterministic.

## Honest limits that will remain

- The approver in an automated run is a scripted identity, not a person, unless a human
  runs the interactive approver.
- One machine with two OS users (or two containers) is privilege separation, not a second
  administrative domain.
- The live run is one workload on one model. It shows the integration works and what it
  costs; it is not a study of agent behaviour.
- No UI is built, so there is no DESIGN_TOKENS.md for this increment.

## Manuscript consequences (after evidence exists, not before)

Table 1 gains a column; the adversary section, Figure 1 caption, evaluation, limits and
abstract change; the AI disclosure must name what Claude implemented.
