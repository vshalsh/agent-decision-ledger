"""The comparison in scripts/reproduce.py: what it catches, what it reports, when it exits 0.

The evidence scripts themselves are not run here, except once in a tier whose steps are replaced.
"""

import copy
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("adl_reproduce", ROOT / "scripts" / "reproduce.py")
reproduce = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reproduce)


def load(relative):
    text = (ROOT / relative).read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines()] if relative.endswith(".jsonl") else json.loads(text)


def put(document, path, value):
    for key in path[:-1]:
        document = document[int(key) if isinstance(document, list) else key]
    document[int(path[-1]) if isinstance(document, list) else path[-1]] = value


@pytest.mark.parametrize("relative", reproduce.SPECS)
def test_every_leaf_is_either_compared_or_reported(relative):
    document, spec = load(relative), reproduce.SPECS[relative]
    clean = reproduce.compare(document, copy.deepcopy(document), spec)
    assert clean["mismatches"] == [] and clean["deterministic_fields"] > 0
    leaves = reproduce.flatten(document)
    assert clean["deterministic_fields"] + len(clean["machine_dependent"]) == len(leaves)
    changed = copy.deepcopy(document)
    for path in leaves:
        put(changed, path, "changed by the test")
    result = reproduce.compare(document, changed, spec)
    assert len(result["mismatches"]) == clean["deterministic_fields"]


@pytest.mark.parametrize("relative", reproduce.SPECS)
def test_every_excluded_pattern_still_names_a_field(relative):
    leaves = reproduce.flatten(load(relative))
    # kill9: written only when a trial ends in a refused start, which no committed trial did.
    unused = [p for p, _ in reproduce.SPECS[relative] if not any(reproduce.matches(p, leaf) for leaf in leaves)]
    assert unused == (["results.*.exit_code"] if relative.endswith("kill9.json") else [])


@pytest.mark.parametrize("a, b", [
    ({"x": 0}, {"x": None}), ({"x": 1}, {"x": True}), ({"x": 1}, {"x": 1.0}), ({"x": []}, {"x": {}}),
    ({"x": 1}, {}), ({}, {"x": 1}), ({"x": [1, 2]}, {"x": [1]}), ({"x": [1, 2]}, {"x": [2, 1]}),
])
def test_differences_that_must_not_pass(a, b):
    assert reproduce.compare(a, b, ())["mismatches"]


def test_patterns():
    assert reproduce.matches("a.*.c", ("a", "0", "c"))
    assert reproduce.matches("a.**", ("a", "0", "c"))
    assert not reproduce.matches("a.**", ("a",))
    assert not reproduce.matches("a.*", ("a", "0", "c"))
    assert not reproduce.matches("a.c", ("a", "d"))


def test_pytest_log_outcomes():
    log = ("tests/test_x.py::test_a[a?b#c d] PASSED   [  1%]\n"
           "tests/test_x.py::test_b SKIPPED (needs root)  [ 50%]\n"
           "tests/test_x.py::test_c FAILED [100%]\n")
    assert list(reproduce.outcomes(log).values()) == ["PASSED", "SKIPPED", "FAILED"]
    assert len(reproduce.outcomes((ROOT / reproduce.CUSTODY / "pytest_test_custody.txt").read_text())) == 90


def _matched(ctx, step):
    step.update(reproduce.compare({"a": 1}, {"a": 1}, ()))


def _mismatch(ctx, step):
    step.update(reproduce.compare({"a": 1}, {"a": 2}, ()), committed="file")


def _skip(ctx, step):
    raise reproduce.Skip("no root")


def _script_fails(ctx, step):
    ctx.run(step, "x.txt", "-c", "raise SystemExit(4)", timeout=60)
    _matched(ctx, step)


def _crash(ctx, step):
    raise KeyError("results")


@pytest.mark.parametrize("functions, code, states", [
    ([_matched], 0, ["matched"]),
    ([_matched, _skip], 3, ["matched", "skipped"]),
    ([_skip, _mismatch], 1, ["skipped", "mismatch"]),
    ([_script_fails], 1, ["failed"]),
    ([_crash, _matched], 1, ["failed", "matched"]),
])
def test_exit_code_and_report(tmp_path, monkeypatch, capsys, functions, code, states):
    monkeypatch.setattr(reproduce, "STEPS", tuple(
        (f"s{i}", "title", ("core",), f) for i, f in enumerate(functions)) + (("later", "title", ("all",), _matched),))
    assert reproduce.main(["--tier", "core", "--out", str(tmp_path / "out")]) == code
    report = json.loads((tmp_path / "out" / "reproduction-report.json").read_text())
    assert [s["status"] for s in report["steps"]] == states
    assert report["exit_code"] == code and report["not_in_tier"] == ["later"]
    assert "later" in capsys.readouterr().out


def test_an_output_directory_in_use_is_refused(tmp_path):
    (tmp_path / "old").write_text("x")
    with pytest.raises(SystemExit) as stop:
        reproduce.main(["--out", str(tmp_path)])
    assert stop.value.code == 2


@pytest.mark.parametrize("name", ["live.lock", "test.lock"])
def test_lock_files_pin_and_hash_everything(name):
    text = (ROOT / "requirements" / name).read_text(encoding="utf-8")
    requirements = [r for r in text.replace("\\\n", " ").splitlines() if r.strip() and not r.lstrip().startswith("#")]
    assert requirements and all("==" in r and "--hash=sha256:" in r for r in requirements)
