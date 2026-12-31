# ADL engineering roadmap

ADL is a model-independent **evidence integrity primitive**, not an authorization
service or proof that a model made a correct decision. The release scope is
intentionally narrow. Keep the event format interoperable and the core standard-library-only.

## Milestone A — harden the standalone alpha

- [x] Reject invalid timestamps, blank actors and missing citation sources at the verifier.
- [x] Verify the entire history before safe-mode appends, including the handle's previous prefix.
- [x] Refuse stale handles and symlink ledger targets; owner-only new artifacts.
- [x] Use one acquired verification snapshot when producing reports; label damaged physical lines correctly.
- [x] Add audited, versioned HMAC-SHA256 prefix checkpoints with expected ledger identity.
- [x] Write regression tests and configure CI for Python 3.10–3.13 on Ubuntu and macOS.
- [ ] Obtain green CI and independent review of the new security boundary.
- [ ] Establish a versioned release with changelog, packaged wheel and clean-install verification.

## Milestone B — independent trust service

- [ ] Define an authenticated producer identity, a stable run/transaction correlation contract,
      and an allowlisted event envelope. Record authenticated identity from the gateway,
      not merely an agent-provided string.
- [ ] Provide pluggable asymmetric signing and KMS-backed key management; include key IDs,
      algorithm agility, rotation/revocation and verifier-only public keys.
- [ ] Publish checkpoints periodically to a separately administered append-only store;
      protect latest-checkpoint references against rollback. Checkpoint issuance should verify
      the previous known commitment and refuse gaps.
      *Partly implemented (`docs/CUSTODY.md`): a custodian process refuses gaps, forks and stale
      bases and answers which checkpoint is the latest. Still open: periodic publication, a store
      under separate administration, and rollback protection for the custodian's own journal.*
- [ ] Implement classification, allowlist/redaction and retention controls before hashing;
      document privacy and deletion policies.

## Milestone C — integrate without coupling the core

- [ ] Adapter examples for tool calls/results, Model Context Protocol (MCP) and OpenTelemetry.
      Keep dependencies optional and verify that adapter failures cannot silently omit required audit events.
      *Partly implemented: one LangGraph adapter in `examples/governed_refunds/`. MCP and
      OpenTelemetry are open.*
- [ ] Integration with DriftWarden: optional authenticated audit of verifier findings, preserving
      its existing evidence semantics. No dependency on ADL for DriftWarden's correctness.
- [ ] Optional enterprise-finance example using synthetic data and explicit external approval
      enforcement. No client data or private implementation should be published.
      *Partly implemented (`examples/governed_refunds/`): synthetic refunds behind a policy, an
      approval and an execution gateway, with reconciliation, exercised with a scripted model.
      Still open: a recorded run with a real model, and enforcement outside the agent's process.*

## Milestone D — performance and publication

- [ ] Benchmark normal logging, hash chain, and checkpoint-authenticated chain independently.
      Measure write/verify cost over growing histories, fsync settings, record sizes, and multiple writers.
- [ ] Explore bounded checkpointed segments for long-running workloads without weakening verification.
- [ ] Evaluate omission, spoofed actors, replays, deletion, rollback and checkpoint tampering.
      Distinguish what the design detects from what requires a separate trust control.
- [ ] Publish pinned source revision, reproducibility script, raw results and limitations;
      update the IEEE manuscript based on the actual tested version.

## Release gates

No claim of production readiness until the relevant security controls and threat model
are validated. No publication claim of an unqualified tamper-proof or immutable ledger.
All tests and independently reproducible evaluation artifacts must map to the precise
public release or commit being reported.
