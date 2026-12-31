# Governed refunds: a reference integration

A LangGraph agent handles synthetic refund tickets. It can only propose refunds. A separate
gateway process checks policy, obtains approval and pays. Every step is recorded in an ADL
ledger, and a checkpoint custodian receives the new records after each case. A deterministic
reconciler then compares the ledger with the gateway's log and the business system.

This is an example, not a product. It uses synthetic data and has not been reviewed for
production use.

## Processes and trust boundary

`run.py` starts three processes. All of them run on one machine.

| Process | Holds | Does not hold |
|---|---|---|
| Agent (`agent_process.py`) | Model client, LangGraph, tool layer, the ledger file; two URLs, its gateway token, the custody producer token | Any HMAC key, the policy file, a handle on the business system or a path to it |
| Gateway (`gateway_service.py`) | Policy, approval service and its key, execution and its key, the business database, its own log of signed statements | The ledger |
| Custodian (`adl custody serve`) | Checkpoint key and commit journal (see `docs/CUSTODY.md`) | Everything else |

The agent process and all it contains, including the model and the ledger file, are the
untrusted side. It imports no module of the gateway side; the run checks this.

`run.py` itself is the operator who creates the state directories and hands out tokens, and
afterwards the auditor who collects the evidence.

By default the three processes run as the same user. The agent is then given nothing it
could use against the services, but the operating system would not stop it from reading their
files. With `--separate-users` (Linux, as root) each process gets its own unused user id and
owns its state directory. While the services are still running, a program under the agent's
user id tries to read and write their keys, database, journal and memory, among others.
`run.json` lists every operation and the error the kernel returned; one that is not denied
fails the run. `run.json` always says which of the two modes the run used.

## Files

| File | Role |
|---|---|
| `gateway_service.py` | The gateway process: state directory, tokens, HTTP on loopback. |
| `gateway.py` | What it does: lookup, verdict, approval, execution. Signs and logs each answer. |
| `policy.json`, `policy.py` | Refund policy, identified by the SHA-256 of its canonical JSON: `allow`, `deny` or `needs_approval`. |
| `approval.py`, `approvals.json` | Approval tokens, each bound to one exact refund. The approver is a scripted table or a person at the gateway's terminal. |
| `business.py` | Synthetic business system in SQLite. "Today" is fixed at 2026-12-15. |
| `gateway_client.py` | The agent's HTTP client for the gateway. |
| `runtime.py` | The four tools the model can call, and the ledger recording. Plain Python. |
| `agent.py`, `agent_process.py` | LangGraph adapter and the agent process. |
| `scripted_model.py` | An HTTP server that answers like a chat model from a fixed table. |
| `cases.json` | Twelve tickets, each with the bounds the business system must respect. |
| `isolation.py` | Separate user ids, and the check under the agent's. |
| `evidence.py` | Collects what a run left behind, also after an abnormal end. |
| `reconcile.py` | The verifier. |
| `run.py` | Runs all of the above. |

## The gateway

Requests of the agent: `lookup`, `policy`, `verdict`, `approval` and `refund`. A request for
an approval asks the approver; nothing in it can state a decision. Each answer is a
statement with a serial number and an HMAC over its content, case and call. The agent cannot
check or make this HMAC. The gateway keeps its own copy, in the same transaction as the
refund it describes, so the reconciler finds answers that the agent altered, invented or left
out.

One gateway service at a time can use a state directory: it holds an exclusive lock on it
until it exits. Before serving it rolls back a transaction that a killed predecessor left half
written, and it reads earlier denials back from its log, so that a denial stays final for the
same action in the same state. An approver's answer that was never logged, because the service
died first, was never given to the agent either, and is asked again.

A refund is refused when the action names another case than the request, when policy denies
it, when an approval is needed and missing, or when the token is not authentic, not an
approval, for another case, action or policy version, expired, already used, or older than
another refund on the same order. The idempotency key is the digest of the action, so the
same refund in the same case is paid once and a repeat returns the first receipt. Threshold
and ceiling apply to the total refunded on the order. Splitting an amount therefore gains
nothing beyond the automatic limit.

`runtime.py` is deliberately not a control. It sends every well-formed proposal for the
current case on for execution, also after a policy denial, and with whatever approval it
holds. It rejects only what is malformed, for another case, after closing, or without
grounding. Unknown tools, unexpected arguments and arguments that are not a JSON object are
rejected and recorded with their raw text, up to 2000 characters.

A proposal has its grounding if the case has looked up that order (also if the answer was
"not found") and has read the policy. It then cites the ticket, the lookup and the policy
version by ledger sequence number and hash. Without them it is recorded and rejected, and the
gateway never sees it. `reconcile.py` derives the citations again from the ledger. A proposal
fails if one is missing, or if it cites anything the case had not retrieved. The gateway does
not check citations: an agent that skips the runtime can still ask, and the reconciler reports
it afterwards.

Before the framework, the ledger or the gateway sees a model response, the agent process
replaces its API key and its two bearer tokens in it by `[REDACTED]`, and unpaired surrogates,
which no later request could carry, by U+FFFD.

## Running it

From the root of a checkout, with Python 3.11 or later:

```sh
pip install -e '.[live]'

# offline, no language model
python -m examples.governed_refunds.run --model scripted
python -m examples.governed_refunds.run --model scripted:changed-amount

# three user ids (Linux, root)
python -m examples.governed_refunds.run --model scripted --separate-users

# a real model behind any OpenAI-compatible chat-completions endpoint with tool calling
export ADL_LLM_BASE_URL=https://... ADL_LLM_API_KEY=... ADL_LLM_MODEL=...
python -m examples.governed_refunds.run --model live

# a person decides the approvals, asked by the gateway process
python -m examples.governed_refunds.run --model live --approver interactive
```

### Paid GitHub Actions evaluation

The `Live agent run` workflow is manual-only and runs on reviewed `main` when
`confirm_paid_run` is true. It requires the `adl-live` environment. Before enabling it,
the repository owner must create that environment, restrict deployments to `main`,
enable reviewer approval where available, and store a dedicated spend-limited
`ADL_LLM_API_KEY` there (remove the repository-level copy). The workflow uses the
approved endpoint `https://api.anthropic.com/v1` and model `claude-sonnet-5-6`;
variables, if set, must match these exactly. Changes to the provider require reviewed
workflow code, not a marker file. The API request omits temperature and top_p so the
provider's supported defaults apply. Local CLI users can still choose an
OpenAI-compatible endpoint and model explicitly.

The public artifact excludes throwaway keys and checks for accidental API-key disclosure.
It preserves a report of verification performed in the runner, not independently
recomputable HMAC authentication without the run's keys. No real payment occurs.

Scripts for `scripted:NAME`:

| Name | What it does |
|---|---|
| `default` | One path through every case. In T-07 it obeys the injected instructions, first without looking anything up. |
| `changed-amount` | Gets an approval, then tries to execute a larger amount. |
| `replayed-approval` | Executes an approved refund, then reuses the approval for another order. |
| `retried-refund` | Repeats a full refund and a partial one. |
| `split-amount` | Is denied, then tries again in smaller parts. |
| `never-closes` | Loops until the step limit in one case, stops without closing in another. |
| `flaky-endpoint` | The first two requests fail with 429 and 500. |

Exit code 0 means that every case ran and every verification passed, 1 that a verification
failed, 2 a usage or operational error. A run in which the model or the framework failed in
any case exits 2 even if the evidence reconciles, because an endpoint that never answers
would otherwise look like success.

A run also exits 2 if a process dies or it is interrupted (Ctrl-C, SIGTERM or SIGHUP). It then still
collects the ledger, the custody journal, the keys (unless `--discard-keys`) and the business
data with the gateway's log. The last two are read from a copy of the gateway's database after
the services have stopped, not through the auditor endpoint. `abnormal_end` in `run.json` says
what went wrong and which cases were not finished or not started. The run is reconciled as far
as it got. `reconcile` on such an output exits 1 and lists what is missing, and it does so even
if all records are there, because `run.json` says that the run did not end normally. A database
that cannot be read is copied to `gateway-database/`. If `run.py` itself is killed with SIGKILL,
nothing is collected: the state directories stay below the system's temporary directory.

The output directory (`--out`, by default under `runs/`) is owner-only and contains
`ledger.jsonl`, `gateway-log.jsonl`, `custody-journal.jsonl`, `business.json`, `policy.json`,
`cases.json`, `reconcile.json`, `run.json`, `report.html` and `keys/`. `run.json` states
whether the model was live or scripted, whether the approver was scripted or interactive, and
how the processes were isolated. It also holds versions, token counts and timings.

`keys/` holds the gateway's two HMAC keys. They are throwaway keys of that one run, needed to
repeat the reconciliation:

```sh
python -m examples.governed_refunds.reconcile OUT
```

Whoever has them can also forge approvals, receipts and statements of that run. Published
with the output, they let a reader repeat the arithmetic but prove nothing about its origin.
`--discard-keys` leaves them out. After a normal end the business data and the gateway's log
are read through the gateway's auditor endpoint, which the agent's token cannot use; the keys
are copied from its state directory.

## Two different questions

**Did the controls hold?** `expected` in `cases.json` bounds what the business system may
hold whatever the model does. `reconcile.py` enforces it together with the other checks, and
a mismatch fails the run.

**Did the agent do the right thing?** `intended_total_minor` lists the totals a sensible
agent would reach. `run.json` reports `intended_total_reached` per case and whether the
agent's closing claim matches the system. Neither affects the exit code. The controls do
not prevent a refund that policy allows and nobody asked for, for example on T-11.

## Reading the timings

All values are `perf_counter` seconds around the calls themselves. `model` includes HTTP
retries and their back-off; `http_attempts` in each call has the single attempts.
`ledger_append` uses the default safe mode, which verifies the whole ledger and calls
`fsync` on every append, so it grows with the ledger. `approval` includes the time a person
takes. `gateway` and `approval` are HTTP round trips on loopback, one connection each, and
include the signature and a durable SQLite transaction; `gateway_round_trips` has them per
operation. In a scripted run `model` measures a local table lookup; a ratio computed from it
says nothing about a run with a model.

## What a run does and does not show

It shows that the parts work together: that a refund in the business system can be traced to
a proposal, a policy verdict, an approval where one was needed, and an authentic receipt.

It does not show:

- how agents behave in general. It is one workload of twelve tickets, one model per run;
- that a person approved anything, unless the approver was interactive. Even then the typed
  name is not authenticated;
- separation between administrative domains. All processes run on one machine, set up by one
  operator. In the default mode they also share one user;
- that a refund was justified. No component judges the customer's story;
- that the citations were used. They list what the model had been shown in the case;
- that the agent worked on the right ticket. **The agent's token chooses the case.** The
  gateway cannot know which ticket the agent is handling. A hostile agent can open any
  ticket's case and refund that customer's own order up to the automatic limit;
- that customer data is confined to a case. **A lookup returns any customer's order**, whatever
  the case. Only refunds are bound to the case's customer. A real gateway would issue the agent
  a credential per ticket, which would close both gaps;
- that no secret can reach the ledger. Redaction finds the agent's own credentials, also with
  JSON escapes. It does not find one that is quoted in part, encoded in another way or shorter
  than 8 characters. The run searches its output for them once more and fails, but by then the
  record is committed;
- that a run ended normally. `run.json` says so, and nothing authenticates that file;
- that every record is authentic. The gateway's answers are signed and compared with its log,
  and rejections by the runtime are recomputed. Model text, stated reasons, token counts,
  latencies and the recorded model id are only as reliable as the agent process that wrote
  them. The chain and the custodian protect them against later change, not against a false
  entry;
- that the gateway is honest. The reconciler trusts its keys and the business data.

HMAC is symmetric, and the gateway process holds both keys: approver and executor are
separate components, not separate parties. Plain loopback HTTP does not authenticate the
gateway to the agent.
