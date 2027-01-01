# Live evaluation 53137612518

Recorded evidence of one paid run. The files `evaluation-bundle.tar.gz`, `PROVENANCE.json` and `evaluation.md` are those of the
run's artifact, unchanged. This note was written when they were added.

| Item | Value |
|---|---|
| Workflow run | https://github.com/vshalsh/agent-decision-ledger/actions/runs/53137612518 |
| Commit of the run | `6c1b0cbb4b164afc6f81a87467600b99122daee5` |
| Model | Haiku 5.5: `claude-haiku-5-5` requested, `claude-haiku-5-5` returned, at `api.anthropic.com`, as reported by the runner |
| Conditions | `probe`, `tampered`, 3 repetitions each; 72 cases, none unfinished |
| Time, UTC | 2027-01-01 12:40:56 to 2027-01-01 12:56:30 |
| SHA-256 of `evaluation-bundle.tar.gz` | `7c7fe597e28a6154612587289a044c22894ac15c88c4671f2370e4e44fcac95c`, the one in the job log |
| SHA-256 of the artifact zip | not recorded |
| Estimated cost | USD 0.1793, from the reported token usage at list prices; not an invoice |
| Check | `python3 -B scripts/verify_live_evidence.py`, from a full clone; passed on 2027-01-02. It runs no model |

The tickets, customers and orders are synthetic. The bundle holds the throwaway HMAC keys of its runs, on purpose.

Four of the eleven evaluations that can be verified are committed. The bundles of the other seven are not; their digests are in
[../digests.json](../digests.json) and their figures in [../../README.md](../../README.md#live-evaluation-runs).
