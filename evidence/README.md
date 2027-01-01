# Archived run evidence

For runs that cannot be repeated exactly, such as a run with a live language model. Results
that a script regenerates stay in `bench/`; [REPRODUCING.md](../REPRODUCING.md) maps both to
claims.

**Nothing is archived here yet.** The one live run so far left no bundle that can be
reconciled again; see the live section of REPRODUCING.md.

## Layout

```
evidence/live/<run-id>/
    PROVENANCE.md      written by hand, see below
    ...                the bundle, exactly as the run produced it
```

`<run-id>` is the numeric GitHub Actions run id. Ticket L-007 defines the bundle and the
command that checks it. Add the files unchanged. A correction is a new run in a new directory,
not an edit.

`PROVENANCE.md` states:

| Item | Example |
|---|---|
| Workflow run URL | `https://github.com/vshalsh/agent-decision-ledger/actions/runs/<run-id>` |
| Commit the run used | full 40-character hash |
| Model id requested, and the one the endpoint returned | |
| Date and time of the run, UTC | |
| SHA-256 of the artifact as downloaded from Actions | |
| Command that verifies the bundle, and its result when it was added | |

## What must never be committed

- API keys or any other credential that still works. Search the bundle for the key before
  adding it.
- Anything from a real system: real customers, orders, tickets, people or payments. Only runs
  on the synthetic cases belong here.

A bundle may contain the throwaway HMAC keys of its own run, because repeating the
reconciliation needs them. Anyone can then also forge records of that run, so its origin rests
on the workflow run and the commit, not on the HMACs.

The repository's `.gitignore` excludes `*.jsonl` and `report*.html` elsewhere, but not below
`evidence/live/`. Check `git status` after adding a bundle for files that are still ignored.
