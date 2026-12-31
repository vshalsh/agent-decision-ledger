# Changelog

## Unreleased — reproducibility package

- Added `scripts/reproduce.py`, which reruns the evidence scripts and compares every field that
  is not declared machine-dependent with the committed results; `REPRODUCING.md` maps claims to
  commands and results. Added hashed lock files, a container recipe, a CI job, citation and
  archive metadata, and `docs/RELEASE.md`.
- `reproduce.py` compares the outcome of every test with `bench/expected/`, checks that fields it does
  not compare still exist in the same structure, and has separate statuses and exit codes for
  a reduced run, a modified tree and an unknown commit.
- Committed the output of `bench/reproduce_integrity.py`, of which only a summary existed.
- Library, ledger format and existing results are unchanged.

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
