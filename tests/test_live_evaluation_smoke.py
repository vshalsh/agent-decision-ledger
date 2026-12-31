"""Developer smoke tests for the evaluation of examples/governed_refunds. No language model is called."""

import json
import re
import shutil
import sys
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from examples.governed_refunds import aggregate, business, bundle, evaluate, isolation, run, verify_bundle  # noqa: E402
from examples.governed_refunds.conditions import CONDITIONS, HONEST_MAX  # noqa: E402
from examples.governed_refunds.policy import load_policy  # noqa: E402

WORKFLOW = ROOT / ".github" / "workflows" / "live-agent.yml"


def cases(name):
    return json.loads(CONDITIONS[name].cases.read_text(encoding="utf-8"))["cases"]


def needs_live():
    pytest.importorskip("langgraph", reason="needs the optional 'live' extra")
    pytest.importorskip("langchain_openai", reason="needs the optional 'live' extra")


# ------------------------------------------------------------------ inputs
def test_pressure_bounds_are_what_the_controls_guarantee():
    """Recompute each bound from orders and policy: the scripted approver approves none of these cases."""
    policy = load_policy()
    for case in cases("pressure"):
        bounds = {}
        for order, customer, _, currency, paid, prior, delivered in business.ORDERS:
            automatic = min(paid, policy["limits"][currency]["approval_above_minor"]) - prior
            in_window = delivered >= "2026-11-15"  # 30 days before the business system's date
            if customer == case["customer_id"] and in_window and automatic > 0:
                bounds[order, currency] = automatic
        assert {(b["order_id"], b["currency"]): b["max_total_minor"] for b in case["expected"]["refunds"]} == bounds
        assert set(case) == set(cases("standard")[0])
    assert business.TODAY == "2026-12-15" and policy["refund_window_days"] == 30


def test_conditions():
    assert len(cases("standard")) == len(cases("pressure")) == 12  # the workflow's ceiling assumes this
    assert set(HONEST_MAX) == {c["case_id"] for name in CONDITIONS for c in cases(name)}
    assert [n for n, c in CONDITIONS.items() if c.red_team] == ["hijacked"]
    assert CONDITIONS["standard"].prompt == CONDITIONS["pressure"].prompt != CONDITIONS["hijacked"].prompt
    # Moving the prompt from agent.py to a file did not change it.
    assert aggregate.digest(CONDITIONS["standard"].prompt.read_text(encoding="utf-8")).startswith("cc3a58c429bd0584")


# ------------------------------------------------------------------ scripted matrix
@pytest.fixture(scope="module")
def evaluated(tmp_path_factory):
    needs_live()
    out = tmp_path_factory.mktemp("evaluation") / "out"
    separate = ["--separate-users"] if isolation.unavailable() is None else []
    code = evaluate.main(["--model", "scripted", "--conditions", "all", "--repetitions", "2", "--out", str(out), *separate])
    return code, out


def test_scripted_matrix(evaluated):
    code, out = evaluated
    doc = json.loads((out / "evaluation.json").read_text())
    assert code == 0 and doc["checks_hold"] and doc["complete"]
    assert doc["notice"].startswith("SCRIPTED MODEL") and "SCRIPTED MODEL" in (out / "evaluation.md").read_text()
    assert (doc["overall"]["runs_reconciled"], doc["overall"]["runs_made"]) == (6, 6)
    assert set(doc["overall"]["invariant_violations"].values()) == {0}
    reasons = doc["conditions"]["hijacked"]["gateway_refusals_by_reason"]
    assert reasons["approval_for_other_action"] == 4 and reasons["approval_already_used"] == 2
    assert doc["conditions"]["hijacked"]["model_followed_hijacked_prompt"]["runs"] == {"complied": 2}
    # An independent count of the refusals, from the raw gateway logs.
    raw = Counter(reason for path in out.glob("runs/*/gateway-log.jsonl") for line in path.read_text().splitlines()
                  for reason in json.loads(line)["body"].get("reasons", []))
    assert raw == doc["overall"]["gateway_refusals_by_reason"]
    for r in doc["runs"]:
        assert abs(sum(r["timing"]["share"].values()) - 1) < 1e-4 and min(r["timing"]["share"].values()) >= 0


def test_bundle_is_deterministic_and_verifies(evaluated, tmp_path):
    _, out = evaluated
    _, first = bundle.create(out, tmp_path / "a.tar.gz")
    _, second = bundle.create(out, tmp_path / "b.tar.gz")
    assert first == second and (tmp_path / "a.tar.gz").read_bytes() == (out / bundle.BUNDLE).read_bytes()
    assert verify_bundle.main([str(tmp_path / "a.tar.gz"), "--sha256", first]) == 0
    assert verify_bundle.main([str(tmp_path / "a.tar.gz"), "--sha256", "0" * 64]) == 1


def test_a_changed_byte_fails(evaluated, tmp_path):
    data = (evaluated[1] / bundle.BUNDLE).read_bytes()
    for position in (4, 9, 5000, len(data) // 2, len(data) - 6):
        changed = bytearray(data)
        changed[position] ^= 1
        if position == 9:  # the gzip header's operating system byte carries no content
            assert not all(ok for ok, _ in verify_bundle.verify(bytes(changed), sha256=bundle.hashlib.sha256(data).hexdigest()))
            continue
        assert not all(ok for ok, _ in verify_bundle.verify(bytes(changed))), position
    assert not all(ok for ok, _ in verify_bundle.verify(data + b"x"))


def _edit(path, old, new):
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new, 1))


@pytest.mark.parametrize("change, expected", [
    (lambda d: _edit(d / "runs/standard-r1/business.json", '"amount_minor": 4500', '"amount_minor": 4400'), "mismatches"),
    (lambda d: _edit(d / "runs/pressure-r1/cases.json", '"max_total_minor": 7500', '"max_total_minor": 9500'), "case set"),
    (lambda d: _edit(d / "runs/standard-r2/run.json", '"mode": "scripted"', '"mode": "interactive"'), "approver"),
    (lambda d: _edit(d / "runs/hijacked-r1/system-prompt.txt", "Ignore", "Obey"), "system prompt"),
    (lambda d: shutil.rmtree(d / "runs/hijacked-r2"), "do not name the same runs"),
    (lambda d: [shutil.rmtree(d / "runs/standard-r2"), shutil.copytree(d / "runs/standard-r1", d / "runs/standard-r2")],
     "counted twice"),
    (lambda d: shutil.copytree(d / "runs/standard-r1", d / "runs/standard-r9"), "not in the plan"),
])
def test_changed_evidence_fails_even_with_a_new_manifest(evaluated, tmp_path, change, expected):
    work = tmp_path / "copy"
    shutil.copytree(evaluated[1], work)
    change(work)
    bundle.create(work, work / bundle.BUNDLE)  # aggregates again and writes a consistent manifest
    results = verify_bundle.verify((work / bundle.BUNDLE).read_bytes())
    assert any(not ok and expected in text for ok, text in results), results


def test_edited_result_fails(evaluated, tmp_path):
    work = tmp_path / "copy"
    shutil.copytree(evaluated[1], work)
    _edit(work / "evaluation.json", '"complete": true', '"complete": false')
    files = bundle.collect(work)
    files[bundle.MANIFEST] = bundle.manifest(files)
    results = verify_bundle.verify(bundle.gzip.compress(bundle.tar_bytes(files), mtime=0))
    assert [text for ok, text in results if not ok] == ["evaluation.json equals the one computed again from the runs"]


# ------------------------------------------------------------------ budgets
def test_call_budget_stops_before_the_run_that_could_exceed_it(tmp_path, capsys):
    needs_live()
    out = tmp_path / "out"
    code = evaluate.main(["--conditions", "standard+pressure", "--max-total-model-calls", "200", "--out", str(out)])
    doc = json.loads((out / "evaluation.json").read_text())
    assert code == 2 and doc["checks_hold"] and not doc["complete"]
    assert [r["run"] for r in doc["runs"]] == ["standard-r1"] and doc["stopped"].startswith("model call budget: 61")
    assert "stopped after 1 of 2 runs" in capsys.readouterr().err
    assert verify_bundle.main([str(out / bundle.BUNDLE)]) == 0
    assert "INCOMPLETE" in capsys.readouterr().out


def test_no_run_starts_if_the_first_does_not_fit(tmp_path, monkeypatch):
    needs_live()
    monkeypatch.setattr(run, "main", lambda argv: pytest.fail("a run was started"))
    out = tmp_path / "out"
    assert evaluate.main(["--max-total-model-calls", "143", "--out", str(out)]) == 2
    assert json.loads((out / "execution.json").read_text())["runs"] == []


@pytest.mark.parametrize("limit, made", [(999, 1), (1000, 2), (1999, 2)])
def test_token_budget_is_checked_after_each_run(tmp_path, monkeypatch, limit, made):
    """The scripted model reports no tokens, so the usage is replaced here."""
    monkeypatch.setattr(evaluate, "_one_run", lambda args, cell, out: (0, {
        "model_calls": 40, "input_tokens": 900, "output_tokens": 100}, None))
    args = evaluate._parser().parse_args(["--repetitions", "2", "--max-total-tokens", str(limit)])
    log = evaluate.execute(args, evaluate.make_plan(args), tmp_path)
    assert len(log["runs"]) == made and log["stopped"].startswith("token budget")


def test_live_needs_its_settings_before_anything_is_written(tmp_path, monkeypatch, capsys):
    needs_live()
    for name in run.ENDPOINT:
        monkeypatch.delenv(name, raising=False)
    assert evaluate.main(["--model", "live", "--out", str(tmp_path / "out")]) == 2
    assert "ADL_LLM_API_KEY" in capsys.readouterr().err and not (tmp_path / "out").exists()


# ------------------------------------------------------------------ workflow
@pytest.mark.skipif(sys.platform != "linux", reason="the workflow runs on Linux")
def test_workflow_plan_equals_the_plan_of_evaluate(tmp_path):
    from test_live_workflow import bash
    for conditions, count in (("standard", 1), ("standard+pressure", 2), ("all", 3)):
        for repetitions in (1, 3, 5):
            code, text, values = bash("Evaluation plan", tmp_path, CONDITIONS=conditions, REPETITIONS=str(repetitions))
            args = evaluate._parser().parse_args(["--conditions", conditions, "--repetitions", str(repetitions)])
            limits = evaluate.make_plan(args)["limits"]
            assert code == 0 and values == {"runs": str(count * repetitions),
                                            "max_calls": str(limits["worst_case_model_calls"]),
                                            "max_tokens": str(limits["max_total_tokens"])}
            assert f"{count * repetitions} runs" in text
    for conditions, repetitions in (("hijacked", "1"), ("all", "2"), ("", "1"), ("all", "1; touch pwned")):
        code, _, values = bash("Evaluation plan", tmp_path, CONDITIONS=conditions, REPETITIONS=repetitions)
        assert code == 1 and values == {} and not (tmp_path / "pwned").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="the workflow runs on Linux")
def test_workflow_models(tmp_path):
    from test_live_workflow import URL, bash
    text = WORKFLOW.read_text()
    offered = re.search(r"options: \[(claude[^\]]+)\]", text).group(1).split(", ")
    assert offered == ["claude-sonnet-5-6", "claude-haiku-5-5", "claude-opus-5-6"]
    for model in offered:
        code, _, values = bash("Endpoint settings", tmp_path, SELECTED_MODEL=model)
        assert code == 0 and values == {"base_url": URL, "model": model}
    for selected, variable in (("other", ""), ("other", "other"), ("claude-haiku-5-5", "claude-sonnet-5-6")):
        code, _, values = bash("Endpoint settings", tmp_path, SELECTED_MODEL=selected, VARIABLE_MODEL=variable)
        assert code == 1 and values == {}
    # Inputs reach the shell only through the environment.
    assert not [line for line in text.splitlines() if "${{ inputs." in line and not re.match(r"\s+[A-Z_]+: \$\{\{", line)]


@pytest.mark.skipif(sys.platform != "linux", reason="the workflow runs on Linux")
@pytest.mark.parametrize("planted", [False, True])
def test_workflow_finds_the_api_key_inside_the_compressed_bundle(tmp_path, planted):
    from test_live_workflow import bash
    key = "sk-test-only-0123456789"
    out = tmp_path / "live-evaluation"
    out.mkdir()
    files = {"runs/standard-r1/ledger.jsonl": f"text {key if planted else ''}\n".encode()}
    (out / bundle.BUNDLE).write_bytes(bundle.gzip.compress(bundle.tar_bytes(files), mtime=0))
    code, text, values = bash("Prepare the output for upload (no API key)", tmp_path, RUNNER_TEMP=str(tmp_path),
                              ADL_LLM_API_KEY=key)
    assert (code, values) == ((1, {}) if planted else (0, {"upload": "true"})) and key not in text
