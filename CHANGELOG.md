# Changelog

## Unreleased — governed refunds reference integration

- Added `examples/governed_refunds/`: a LangGraph agent and, in a separate process, a gateway service
  that owns policy, approvals, execution and a synthetic business system. Every step is
  recorded in a ledger committed to a custodian. A deterministic reconciler compares ledger,
  gateway log and business data. `--separate-users` runs the three processes as three users.
  Runs against an OpenAI-compatible endpoint or offline against a scripted model.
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
