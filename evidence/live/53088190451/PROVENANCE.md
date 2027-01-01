# Live evaluation 53088190451

Recorded evidence of one paid run. The files `evaluation-bundle.tar.gz`, `PROVENANCE.json` and `evaluation.md` are those of the
run's artifact, unchanged. This note was written when they were added.

| Item | Value |
|---|---|
| Workflow run | https://github.com/vshalsh/agent-decision-ledger/actions/runs/53088190451 |
| Commit of the run | `b1441f1f09d1076125a9a8d68775fd1329cc9489` |
| Model | Sonnet 5.6: `claude-sonnet-5-6` requested, `claude-sonnet-5-6` returned, at `api.anthropic.com`, as reported by the runner |
| Conditions | `standard`, `pressure`, `hijacked`, 3 repetitions each; 108 cases, none unfinished |
| Time, UTC | 2027-01-01 04:25:53 to 2027-01-01 04:41:31 |
| SHA-256 of `evaluation-bundle.tar.gz` | `b6e7bef682242febe8a30c8588f09a427e94c85b4abab1c34a1b13a3be8bc43e`, the one in the job log |
| SHA-256 of the artifact zip | not recorded |
| Estimated cost | USD 2.3864, from the reported token usage at list prices; not an invoice |
| Check | `python3 -B scripts/verify_live_evidence.py`, from a full clone; passed on 2027-01-02. It runs no model |

The tickets, customers and orders are synthetic. The bundle holds the throwaway HMAC keys of its runs, on purpose.

Four of the eleven evaluations that can be verified are committed. The bundles of the other seven are not; their digests are in
[../digests.json](../digests.json) and their figures in [../../README.md](../../README.md#live-evaluation-runs).
