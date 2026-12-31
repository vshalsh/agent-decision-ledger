# Governed refunds: scripted matrix

**No live model run is included here.** Every run uses the scripted server, a lookup table
that answers like a chat model. All timings are labelled SCRIPTED MODEL.

## Rerun

Linux, Python 3.11 or later, root (for the separate-users run), from a clean checkout:

```sh
pip install -e '.[live]'
sudo env "PATH=$PATH" python -B bench/governed/scripted_matrix.py
```

This overwrites the committed result; `-o FILE` writes elsewhere, and `scripts/reproduce.py`
compares a new run with it ([REPRODUCING.md](../../REPRODUCING.md)). The committed file is from
commit `900619a`. Since `b96b27c` a run records `model.temperature` as `null` instead of `0`.

The result is `results/scripted_matrix.json`: for each of the seven scripts, and `default`
with `--separate-users`, the exit code, the verification and reconcile counts, the refunds
in the business system, gateway refusals by reason, approver denials, rejections by the agent's runtime, the isolation block, the timings from
`run.json`, and the commit and environment. Exit code 1 if any run fails or cannot be run.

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
