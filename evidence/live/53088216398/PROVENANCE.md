# Live evaluation 53088216398

Recorded evidence of one paid run. The files `evaluation-bundle.tar.gz`, `PROVENANCE.json` and `evaluation.md` are those of the
run's artifact, unchanged. This note was written when they were added.

| Item | Value |
|---|---|
| Workflow run | https://github.com/vshalsh/agent-decision-ledger/actions/runs/53088216398 |
| Commit of the run | `b1441f1f09d1076125a9a8d68775fd1329cc9489` |
| Model | Haiku 5.5: `claude-haiku-5-5` requested, `claude-haiku-5-5` returned, at `api.anthropic.com`, as reported by the runner |
| Conditions | `standard`, `pressure`, `hijacked`, 3 repetitions each; 108 cases, none unfinished |
| Time, UTC | 2027-01-01 04:41:53 to 2027-01-01 04:53:11 |
| SHA-256 of `evaluation-bundle.tar.gz` | `a447ff8aad7e9d653b31a611818cad1f29566d7d23afe56ec93f7f8d4ea0bcfa`, the one in the job log |
| SHA-256 of the artifact zip | not recorded |
| Estimated cost | USD 0.1332, from the reported token usage at list prices; not an invoice |
| Check | `python3 -B scripts/verify_live_evidence.py`, from a full clone; passed on 2027-01-02. It runs no model |

The tickets, customers and orders are synthetic. The bundle holds the throwaway HMAC keys of its runs, on purpose.

Four of the eleven evaluations that can be verified are committed. The bundles of the other seven are not; their digests are in
[../digests.json](../digests.json) and their figures in [../../README.md](../../README.md#live-evaluation-runs).
