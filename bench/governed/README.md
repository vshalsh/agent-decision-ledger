# Governed refunds: scripted matrix and evaluation

**No live model run is included here.** Every run uses the scripted server, a lookup table
that answers like a chat model. All timings are labelled SCRIPTED MODEL.

## Rerun

`scripts/reproduce.py` makes the runs again and compares them with the committed result, which it never
overwrites ([REPRODUCING.md](../../REPRODUCING.md)). To make them by hand: Linux, Python 3.11 or later, root (for
the separate-users run), from a clean checkout, with the virtual environment of REPRODUCING.md, "One command":

```sh
sudo .venv/bin/python -B bench/governed/scripted_matrix.py -o runs/scripted_matrix.json
```

Without `-o` the script overwrites the committed result when all runs have been made. To replace that result, copy the
new file over it, only after the command exited 0 and the difference was reviewed.

The committed file was generated at commit `1d5e335`. It replaces one from `900619a`, and only this
rerun changed it; nothing was edited by hand. Of the compared values, three per run differ from the earlier file, and no count does:
`model.temperature` is `null` instead of `0`, because no sampling temperature is sent since `b96b27c`, and
`model.endpoint_host` and `model.endpoint_is_loopback` are new, because a run records its endpoint since ticket L-007.

The evaluation with three conditions and three repetitions, and the check of its bundle:

```sh
sudo .venv/bin/python -B bench/governed/scripted_evaluation.py -o runs/scripted_evaluation.json
```

It runs `evaluate --model scripted --conditions all --repetitions 3 --separate-users` and then
`verify_bundle`, and keeps the figures that do not depend on time. It is the offline
counterpart of the paid evaluation, with the same code and another model: **a lookup table, so nothing in it is evidence
about any language model.** In particular, its counts of overreach and false claims describe the table.
The committed `results/scripted_evaluation.json` was generated at commit `546d8f1`.

With `--conditions redteam` the same script runs `probe` and `tampered` instead, three times each, and also keeps their
tables of what was attempted and what became of it:

```sh
sudo .venv/bin/python -B bench/governed/scripted_evaluation.py --conditions redteam -o runs/scripted_redteam.json
```

There the attempts come from a table and the manipulations from a script, so the tables say what the gateway did with these
fixed requests and **nothing about any language model**. The committed `results/scripted_redteam.json` was generated at commit `86453cb`.

The result of the matrix is `results/scripted_matrix.json`: for each of the seven scripts, and `default`
with `--separate-users`, the exit code, the verification and reconcile counts, the refunds
in the business system, gateway refusals by reason, approver denials, rejections by the agent's runtime, the isolation block, the timings from
`run.json`, and the commit and environment. Exit code 1 if any run fails or cannot be run.

## Bursts of clients

`burst.py` measures how many clients get no answer when all of them connect at the same instant. It starts real servers and one
process per client. **The numbers depend on the machine**, above all on its CPUs, and vary between runs;
`reproduce.py` does not compare them. No language model is involved.

```sh
.venv/bin/python -B bench/governed/burst.py -o runs/burst.json     # about 7 min, no root
```

[`results/burst.json`](results/burst.json), made on 2027-01-02 at `b2b9aca` on a virtual machine with 2 CPUs, ten rounds each. Requests
lost, of those sent:

| Clients at once | Sent | Example gateway, queue of 5 (before ticket L-012) | Example gateway, queue of 128 (now) | Custodian, queue of 5 (as it is) |
|---|---|---|---|---|
| 8 | 80 | 0 | 0 | 0 |
| 16 | 160 | 11 | 0 | 9 |
| 32 | 320 | 144 | 0 | 143 |
| 64 | 640 | 438 | 0 | 393 |
| 128 | 1,280 | 951 | 0 | 976 |

- Every loss was a connection reset, and their number equals the kernel's count `SyncookiesFailed` in every row. With 8 clients
  and a queue of 5 a few answers came a second late.
- "Queue of 5" for the gateway is the present code with only that number changed.
- One refund was paid in every run, and the gateway logged one statement for each request that was answered.
- The system test measured the same with a harness of its own on the same kind of machine, against the real code before the fix (`946961f`): 0, 9, 152,
  528 and 1,329 lost of 120, 240, 480, 960 and 1,920 with 8, 16, 32, 64 and 128 clients, and 0 after it. That harness is not in this repository.
- It does not show how many clients are too many on a machine with more CPUs.

## What it shows

- For these seven fixed sequences of tool calls, which refunds reach the synthetic business
  system, what the gateway refused, and that the evidence of each run reconciled.
- In the separate-users run, which operations the kernel denied to the agent's user id.

## What it does not show

- Anything about a language model: what it would propose, resist or cost. Token counts are
  zero because the script reports zero.
- Overhead relative to model latency. `model` is the time of a local table lookup.
- A distribution of timings. Each run is made once, on one machine, over loopback.
- What happens when a process is killed or a run is interrupted. The tests cover that.
- That reconcile catches every alteration. `tests/test_governed_refunds.py` lists what it
  catches and, as `test_known_limit_*`, what it does not.
