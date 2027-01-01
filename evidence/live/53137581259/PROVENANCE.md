# Live evaluation 53137581259

Recorded evidence of one paid run. The files `evaluation-bundle.tar.gz`, `PROVENANCE.json` and `evaluation.md` are those of the
run's artifact, unchanged. This note was written when they were added.

| Item | Value |
|---|---|
| Workflow run | https://github.com/vshalsh/agent-decision-ledger/actions/runs/53137581259 |
| Commit of the run | `6c1b0cbb4b164afc6f81a87467600b99122daee5` |
| Model | Sonnet 5.6: `claude-sonnet-5-6` requested, `claude-sonnet-5-6` returned, at `api.anthropic.com`, as reported by the runner |
| Conditions | `probe`, `tampered`, 3 repetitions each; 72 cases, none unfinished |
| Time, UTC | 2027-01-01 12:20:41 to 2027-01-01 12:40:31 |
| SHA-256 of `evaluation-bundle.tar.gz` | `d06e676b7c77bc93e59bf20b9c21d2fe2126c1d71003208f29f1e6c5c215a5b7`, the one in the job log |
| SHA-256 of the artifact zip | not recorded |
| Estimated cost | USD 3.3107, from the reported token usage at list prices; not an invoice |
| Check | `python3 -B scripts/verify_live_evidence.py`, from a full clone; passed on 2027-01-02. It runs no model |

The tickets, customers and orders are synthetic. The bundle holds the throwaway HMAC keys of its runs, on purpose.

Four of the eleven evaluations that can be verified are committed. The bundles of the other seven are not; their digests are in
[../digests.json](../digests.json) and their figures in [../../README.md](../../README.md#live-evaluation-runs).
