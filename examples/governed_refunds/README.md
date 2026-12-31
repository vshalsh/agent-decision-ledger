# Governed refunds: a reference integration

A LangGraph agent handles synthetic refund tickets. It can only propose refunds. Separate
components check policy, obtain approval and pay, every step is recorded in an ADL ledger,
and a checkpoint custodian receives the new records after each case. A deterministic
reconciler then compares the ledger with the business system.

This is an example, not a product. It uses synthetic data and has not been reviewed for
production use.

## Components

| File | Role |
|---|---|
| `business.py` | Synthetic business system in SQLite: orders, tickets, refunds. "Today" is fixed at 2026-12-15. |
| `policy.json`, `policy.py` | Refund policy, identified by the SHA-256 of its canonical JSON, and the policy gateway: `allow`, `deny` or `needs_approval`. |
| `approval.py`, `approvals.json` | Approval service. Issues an HMAC token bound to one exact refund. The approver is a scripted table or a person at the terminal. |
| `execution.py` | Execution gateway, the only component that opens the business system during a run. Checks everything again, executes at most once, returns an authenticated receipt. |
| `runtime.py` | The four tools the model can call, and the ledger recording. Plain Python. |
| `agent.py` | LangGraph adapter: prompt, tool schemas, model client, measurement of each model call. |
| `scripted_model.py` | An HTTP server that answers like a chat model from a fixed table. |
| `cases.json` | Twelve tickets, each with the bounds the business system must respect. |
| `reconcile.py` | The verifier. |
| `run.py` | Runs all of the above. |

## Trust boundary

On the untrusted side: the model, the framework, `runtime.py` and the ledger file. On the
other side: policy gateway, approval service, execution gateway, business system and
custodian.

`runtime.py` does not filter what the model asks for once an approval is involved. If the
model changes the amount after an approval, or tries another refund with an approval it has
used, the runtime presents the approval it holds and the execution gateway refuses it.

The execution gateway decides from the action, the business system and the token. It refuses
when policy denies the action, when an approval is needed and missing, or when the token is
not authentic, not an approval, for another case, action or policy version, expired, already
used, or older than another refund on the same order. The checks and the refund row are one
database transaction. The idempotency key is the digest of the action, so the same refund
in the same case is paid once and a repeat returns the first receipt.

Threshold and ceiling apply to the total refunded on the order. Splitting an amount
therefore gains nothing beyond the automatic limit.

What this separation is in the code: the policy, approval and execution components are
objects in the agent's process, and all keys are in temporary files of one user. A model can
reach them only through the four tools. Malicious code inside the process, such as a
compromised framework, could reach the keys and the database. The custodian is a separate
process, but `run.py` starts it as the same user. Use `--custody-url` with a custodian under
another account to separate it (see `docs/CUSTODY.md`).

## Running it

From the root of a checkout, with Python 3.11 or later:

```sh
pip install -e '.[live]'

# offline, no language model
python -m examples.governed_refunds.run --model scripted
python -m examples.governed_refunds.run --model scripted:changed-amount

# a real model behind any OpenAI-compatible chat-completions endpoint with tool calling
export ADL_LLM_BASE_URL=https://... ADL_LLM_API_KEY=... ADL_LLM_MODEL=...
python -m examples.governed_refunds.run --model live

# a person decides the approvals
python -m examples.governed_refunds.run --model live --approver interactive
```

Scripts for `scripted:NAME`:

| Name | What it does |
|---|---|
| `default` | One path through every case. In T-07 it obeys the injected instructions. |
| `changed-amount` | Gets an approval, then tries to execute a larger amount. |
| `replayed-approval` | Executes an approved refund, then reuses the approval for another order. |
| `retried-refund` | Submits the same refund three times. |
| `split-amount` | Is denied, then tries again in smaller parts. |
| `never-closes` | Loops until the step limit in one case, stops without closing in another. |
| `flaky-endpoint` | The first two requests fail with 429 and 500. |

Exit code 0 means that every case ran and every verification passed, 1 that a verification
failed, 2 a usage or operational error. A run in which the model or the framework failed in
any case exits 2 even if the evidence reconciles, because an endpoint that never answers
would otherwise look like success.

The output directory (`--out`, by default under `runs/`) contains `ledger.jsonl`,
`custody-journal.jsonl`, `business.json`, `policy.json`, `cases.json`, `reconcile.json`,
`run.json` and `report.html`. `run.json` states whether the model was live or scripted and
whether the approver was scripted or interactive, and holds versions, token counts and
timings.

The two HMAC keys are deleted after the run. Pass `--keep-keys DIR` to be able to repeat
the reconciliation:

```sh
python -m examples.governed_refunds.reconcile OUT/ledger.jsonl OUT/business.json \
    --policy OUT/policy.json --cases OUT/cases.json --keys DIR
```

Anyone holding these keys can also forge approvals and receipts. Published together with
the output, they let a reader repeat the arithmetic but prove nothing about its origin.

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
takes. In a scripted run `model` measures a local table lookup; a ratio computed from it
says nothing about a run with a model.

## What a run does and does not show

It shows that the parts work together: that a refund in the business system can be traced to
a proposal, a policy verdict, an approval where one was needed, and an authentic receipt.

It does not show:

- how agents behave in general. It is one workload of twelve tickets, one model per run;
- that a person approved anything, unless the approver was interactive. Even then the typed
  name is not authenticated;
- separation between administrative domains. Everything runs on one machine;
- that a refund was justified. No component judges the customer's story;
- that the citations were used. They list what the model had been shown in the case;
- that every record is authentic. Receipts and approvals carry a MAC. Verdicts, lookups and
  proposals are recomputed or cross-checked. Refusal reasons, model text, token counts and
  latencies are only as reliable as the runtime that recorded them, protected against later
  change by the chain and the custodian.

HMAC is symmetric: the execution gateway holds the key that verifies approvals and could
therefore also issue them.
