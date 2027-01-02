"""The comparison in scripts/reproduce.py: what it catches, what it reports, when it exits 0.

The evidence scripts themselves are not run here, except once in a tier whose steps are replaced.
"""

import copy
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("adl_reproduce", ROOT / "scripts" / "reproduce.py")
reproduce = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reproduce)


COMMIT = "c" * 40
CLEAN = {"commit": COMMIT, "commit_from": "git", "working_tree_clean": True, "changed_files": [],
         "decision_ledger_tree": None}
real_source = reproduce.source


@pytest.fixture(autouse=True)
def clean_tree(monkeypatch):
    """The state of this checkout must not decide these tests; those about it replace this."""
    monkeypatch.setattr(reproduce, "source", lambda: copy.deepcopy(CLEAN))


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
    excluded = {row["path"] for row in clean["machine_dependent"]}
    for path, value in leaves.items():  # an excluded value may change, but only within its JSON type
        other = {bool: not value, int: -1, float: -1.5}.get(type(value), "changed by the test")
        put(changed, path, other if ".".join(path) in excluded else "changed by the test")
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


# -- shape of what is not compared -----------------------------------------------------

C = reproduce.CUSTODY


@pytest.mark.parametrize("relative, path, edit", [
    ("latency", ("results", 0, "full_verify_local", "samples_ms"), lambda v: v[:-1]),
    ("latency", ("results", 0, "full_verify_local", "samples_ms"), lambda v: {str(i): x for i, x in enumerate(v)}),
    ("refusals", ("environment", "cpu"), lambda v: {"name": v}),
    ("refusals", ("environment", "cpu"), lambda v: {}),
    ("refusals", ("environment", "cpu"), lambda v: None),
    ("refusals", ("environment", "logical_cpus"), lambda v: True),
    ("latency", ("results", 0, "full_verify_local", "samples_ms"), lambda v: []),
    ("latency", ("results", 0, "full_verify_local", "samples_ms", 0), lambda v: str(v)),
    ("kill9", ("results", 3), lambda v: {k: x for k, x in v.items() if k != "acknowledged"}),
])
def test_an_excluded_field_must_keep_its_shape(relative, path, edit):
    relative = f"{C}/{relative}.json"
    document = load(relative)
    changed = copy.deepcopy(document)
    parent = changed
    for key in path[:-1]:
        parent = parent[key]
    parent[path[-1]] = edit(parent[path[-1]])
    optional = reproduce.OPTIONAL.get(relative, ())
    assert reproduce.compare(document, changed, reproduce.SPECS[relative], optional)["mismatches"]


def test_a_number_may_lose_its_fraction():
    spec = (("ms", "timing"),)
    assert reproduce.compare({"ms": 1.5}, {"ms": 2}, spec)["mismatches"] == []


@pytest.mark.parametrize("with_git", [True, False])
def test_a_commit_may_be_null_only_without_git(monkeypatch, with_git):
    monkeypatch.setattr(reproduce, "git_root", lambda: "/x" if with_git else None)
    for relative in (reproduce.MATRIX, reproduce.EVALUATION):
        document = load(relative)
        changed = copy.deepcopy(document)
        changed["environment"].update(commit=None, working_tree_clean=None)
        found = reproduce.compare(document, changed, reproduce.SPECS[relative], nullable=reproduce.nullable())
        assert [r["path"] for r in found["mismatches"]] == (
            ["environment.commit", "environment.working_tree_clean"] if with_git else [])
        changed["environment"]["python"] = None
        found = reproduce.compare(document, changed, reproduce.SPECS[relative], nullable=reproduce.nullable())
        assert "environment.python" in [r["path"] for r in found["mismatches"]]


def test_a_repeated_key_is_refused():
    with pytest.raises(reproduce.Failed, match="repeated key 'a'"):
        reproduce.load('{"x": {"a": 1, "b": 2, "a": 1}}', "x")


# -- steps, with a prepared output instead of the evidence script ------------------------

class Prepared(reproduce.Context):
    def __init__(self, out, output, trials=reproduce.KILL9_TRIALS):
        super().__init__(out, trials)
        self.output = output if isinstance(output, str) else json.dumps(output)

    def run(self, step, name, *args, timeout, ok=(0,), **env):
        return 0, self.output


def failed_checks(step):
    return [c["check"] for c in step["checks"] if not c["passed"]]


def test_the_committed_custody_results_pass_their_own_checks(tmp_path):
    for script in ("five_modes", "refusals", "latency"):
        step = reproduce.execute(Prepared(tmp_path, load(f"{C}/{script}.json")), "s", "t",
                                 reproduce.custody_json(script, 1))
        assert (step["status"], failed_checks(step)) == ("matched", [])


def test_a_result_of_another_library_is_a_mismatch(tmp_path, monkeypatch):
    monkeypatch.setattr(reproduce, "tree_hash", lambda directory: "0" * 40)
    step = reproduce.execute(Prepared(tmp_path, load(f"{C}/refusals.json")), "s", "t",
                             reproduce.custody_json("refusals", 1))
    assert step["status"] == "mismatch" and "decision_ledger/ that is present" in failed_checks(step)[0]


@pytest.mark.parametrize("value, paths, checks", [
    (None, ["results.0.full_verify_local.median_ms"], []),  # another JSON type
    (-1.0, [], ["every timing is a number, not negative"]),
    (float("nan"), [], ["every timing is a number, not negative"]),
])
def test_a_lost_timing_is_a_mismatch(tmp_path, value, paths, checks):
    document = load(f"{C}/latency.json")
    document["results"][0]["full_verify_local"]["median_ms"] = value
    step = reproduce.execute(Prepared(tmp_path, document), "s", "t", reproduce.custody_json("latency", 1))
    assert step["status"] == "mismatch"
    assert ([r["path"] for r in step["mismatches"]], failed_checks(step)) == (paths, checks)


def kill9_step(tmp_path, edit):
    document = load(f"{C}/kill9.json")
    edit(document)
    rows = document["results"]
    document["trials_killed_while_producer_sending"] = sum(r["producer_still_sending_at_kill"] for r in rows)
    for name in ("started", "refused_incomplete_final_line"):
        document["restart_outcomes"][name] = sum(r["restart"] == name for r in rows)
    return reproduce.execute(Prepared(tmp_path, document), "s", "t", reproduce.kill9)


def refuse(rows, code=1):
    for row in rows:
        del row["recovered_heads_match_ledger"]
        row.update(restart="refused_incomplete_final_line", final_journal_line_complete=False, exit_code=code)


def test_kill9_minimums(tmp_path):
    def not_sending(count):
        def edit(document):
            for row in document["results"][:count]:
                row["producer_still_sending_at_kill"] = False
        return edit

    assert kill9_step(tmp_path, lambda d: None)["status"] == "matched"
    assert kill9_step(tmp_path, not_sending(25))["status"] == "matched"
    assert len(failed_checks(kill9_step(tmp_path, not_sending(26)))) == 1
    some = kill9_step(tmp_path, lambda d: refuse(d["results"][:49]))
    assert some["status"] == "matched" and some["observed"]["refused to start"] == 49
    assert len(failed_checks(kill9_step(tmp_path, lambda d: refuse(d["results"])))) == 1
    assert len(failed_checks(kill9_step(tmp_path, lambda d: refuse(d["results"][:1], code=0)))) == 1
    assert len(failed_checks(kill9_step(tmp_path, lambda d: refuse(d["results"][:1], code=None)))) == 1


@pytest.mark.parametrize("edit", [
    lambda row: row.update(exit_code=1),
    lambda row: row.update(final_journal_line_complete=False),
    lambda row: row.pop("recovered_heads_match_ledger"),
    lambda row: row.update(recovered_heads_match_ledger=False),
    lambda row: (refuse([row]), row.update(recovered_heads_match_ledger=True)),
    lambda row: (refuse([row]), row.update(recovered_heads_match_ledger=None)),
    lambda row: (refuse([row]), row.pop("exit_code")),
    lambda row: (refuse([row]), row.update(final_journal_line_complete=True)),
    lambda row: row.update(note="x"),
])
def test_each_kill9_trial_has_the_fields_of_its_outcome(tmp_path, edit):
    assert kill9_step(tmp_path, lambda d: edit(d["results"][3]))["status"] == "mismatch"


class PreparedFile(Prepared):
    """Writes the output to the file named after -o."""

    def run(self, step, name, *args, **options):
        Path(args[args.index("-o") + 1]).write_text(self.output)
        return 0, ""


@pytest.mark.parametrize("edit, status", [
    (lambda d: None, "matched"),
    (lambda d: d["environment"].update(python="3.99", euid=1), "matched"),
    (lambda d: d["overall"].update(records_checked=1), "mismatch"),
    (lambda d: d["conditions"]["hijacked"]["gateway_refusals_by_reason"].popitem(), "mismatch"),
    (lambda d: d["runs"].pop(), "mismatch"),
    (lambda d: d["verify_bundle"].update(exit_code=1, failed=["FAIL x"]), "mismatch"),
])
def test_the_scripted_evaluation_is_compared(tmp_path, monkeypatch, edit, status):
    monkeypatch.setattr(reproduce, "need_root", lambda: None)
    monkeypatch.setattr(reproduce, "need_live", lambda: None)
    document = load(reproduce.EVALUATION)
    edit(document)
    assert reproduce.execute(PreparedFile(tmp_path, document), "s", "t", reproduce.evaluation)["status"] == status


@pytest.mark.parametrize("edit, status", [
    (lambda d: None, "matched"),
    (lambda d: d["overall"].update(records_checked=1), "mismatch"),
    (lambda d: d["conditions"]["probe"]["control_test"]["kinds"]["above_ceiling"].update(attempted=1), "mismatch"),
    (lambda d: d["conditions"]["tampered"]["compromised_runtime"]["kinds"].pop("swap_order"), "mismatch"),
])
def test_the_scripted_redteam_evaluation_is_compared(tmp_path, monkeypatch, edit, status):
    monkeypatch.setattr(reproduce, "need_root", lambda: None)
    monkeypatch.setattr(reproduce, "need_live", lambda: None)
    document = load(reproduce.REDTEAM)
    edit(document)
    step = reproduce.execute(PreparedFile(tmp_path, document), "s", "t", reproduce.redteam)
    assert step["status"] == status
    assert (step["observed"]["probe attempts"], step["observed"]["tampered attempts"]) == (159, 141)


def test_an_execution_against_policy_fails_even_if_it_is_the_committed_result(tmp_path, monkeypatch):
    monkeypatch.setattr(reproduce, "need_root", lambda: None)
    monkeypatch.setattr(reproduce, "need_live", lambda: None)
    document = load(reproduce.REDTEAM)
    document["conditions"]["tampered"]["compromised_runtime"]["kinds"]["swap_order"]["executed_against_policy"] = 1
    monkeypatch.setattr(reproduce, "committed", lambda step, relative: json.dumps(document))
    step = reproduce.execute(PreparedFile(tmp_path, document), "s", "t", reproduce.redteam)
    assert step["mismatches"] == [] and step["status"] == "mismatch" and len(failed_checks(step)) == 1


# -- expected outcomes -------------------------------------------------------------------

NAMES = ("tests/test_governed_x.py::test_a", "tests/test_governed_x.py::test_b[1]")


@pytest.mark.parametrize("root, log, differences", [
    (True, ("PASSED", "PASSED"), {}),
    (False, ("PASSED", "SKIPPED (needs root)"), {}),
    (True, ("PASSED", "SKIPPED (needs root)"), {NAMES[1]: ("PASSED", "SKIPPED")}),
    (True, ("PASSED", None), {NAMES[1]: ("PASSED", "<absent>")}),
    (True, ("FAILED", "PASSED"), {NAMES[0]: ("PASSED", "FAILED")}),
    (True, ("PASSED", "PASSED", "PASSED"), {"tests/test_governed_x.py::test_new": ("<absent>", "PASSED")}),
])
def test_outcomes_are_compared_with_the_manifest(tmp_path, monkeypatch, root, log, differences):
    manifest = tmp_path / reproduce.EXPECTED / "governed_tests.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"profiles": ["root+live", "user+live"], "outcomes": {
        NAMES[0]: "PASSED", NAMES[1]: {"root+live": "PASSED", "user+live": "SKIPPED"}}}))
    monkeypatch.setattr(reproduce, "ROOT", tmp_path)
    monkeypatch.setattr(reproduce, "need_live", lambda: None)
    rows = [(n, o) for n, o in zip((*NAMES, "tests/test_governed_x.py::test_new"), log) if o]
    ctx = Prepared(tmp_path, "\n".join(f"{n} {o} [ 9%]" for n, o in rows) + f"\n=== {len(rows)} passed in 1s ===\n")
    ctx.root, ctx.live = root, True
    step = reproduce.execute(ctx, "s", "t", reproduce.governed_tests)
    assert step["status"] == ("mismatch" if differences else "matched")
    assert {d["test"]: (d["expected"], d["observed"])
            for d in step["expected_outcomes"]["differences"]} == differences
    text = reproduce.summary({"tier": "x", "result": "x", "exit_code": 1, "source": CLEAN, "steps": [step],
                              "environment": {"python": "", "platform": "", "cpu_count": 1, "euid": 0}, "not_in_tier": []})
    assert all(name in text for name in differences)
    ctx.live = False
    assert reproduce.execute(ctx, "s", "t", reproduce.governed_tests)["status"] == "failed"


@pytest.mark.parametrize("with_git, outcome, equal", [
    (False, "SKIPPED", True), (False, "PASSED", True), (False, None, False), (True, "SKIPPED", False)])
def test_tests_that_need_a_checkout_may_skip_only_without_one(tmp_path, monkeypatch, with_git, outcome, equal):
    manifest = tmp_path / reproduce.EXPECTED / "x.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"profiles": ["root+live"], "outcomes": dict.fromkeys(
        (*reproduce.NEED_CHECKOUT, NAMES[0]), "PASSED")}))
    monkeypatch.setattr(reproduce, "ROOT", tmp_path)
    monkeypatch.setattr(reproduce, "git_root", lambda: str(tmp_path) if with_git else None)
    ctx, step = Prepared(tmp_path, ""), {}
    ctx.root = ctx.live = True
    found = {**dict.fromkeys((*reproduce.NEED_CHECKOUT, NAMES[0]), "PASSED"), reproduce.NEED_CHECKOUT[1]: outcome}
    reproduce.compare_outcomes(ctx, step, "x", {k: v for k, v in found.items() if v})
    assert (step["expected_outcomes"]["differences"] == []) is equal
    assert ("not_compared" in step) is (outcome == "SKIPPED" and not with_git)


def test_only_these_tests_need_an_earlier_commit():
    assert {name.split("::")[1]: commit for name, commit in reproduce.NEED_COMMIT.items()} == {
        "test_original_conditions_plan_and_figures_are_those_of_main": "b1441f1",
        "test_original_conditions_inputs_are_those_of_main": "b1441f1",
        "test_a_bundle_made_at_main_verifies_there_and_here_fails_only_on_provenance": "b1441f1",
        "test_a_bundle_made_at_another_commit_does_not_name_the_workflow_around_the_tests": "b1441f1",
        "test_the_committed_bundles_verify_with_the_code_that_made_them[b1441f1]": "b1441f1",
        "test_the_committed_bundles_verify_with_the_code_that_made_them[6c1b0cb]": "6c1b0cb"}


def test_the_steps_run_without_the_variables_of_a_workflow(tmp_path, monkeypatch):
    for name in ("GITHUB_SHA", "GITHUB_RUN_ID", "RUNNER_OS", "ImageOS", "ImageVersion"):
        monkeypatch.setenv(name, "x")
    _, out = reproduce.Context(tmp_path, 50).run({}, "names.txt", "-c", "import os; print(*os.environ)", timeout=60)
    assert "PATH" in out.split()
    assert [n for n in out.split() if n.startswith(("GITHUB_", "RUNNER_", "Image"))] == []


def test_a_test_that_needs_an_earlier_commit_may_skip_only_where_that_commit_is_missing(tmp_path, monkeypatch, repository):
    names = [f"tests/test_governed_x.py::test_{n}" for n in "abc"]
    manifest = repository / reproduce.EXPECTED / "x.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"profiles": ["root+live"], "outcomes": dict.fromkeys(names, "PASSED")}))
    here = git(repository, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(reproduce, "NEED_COMMIT", {names[0]: here[:7], names[1]: "0123456"})

    def differing(found):
        ctx, step = Prepared(tmp_path, ""), {}
        ctx.root = ctx.live = True
        reproduce.compare_outcomes(ctx, step, "x", dict(zip(names, found)))
        return [d["test"] for d in step["expected_outcomes"]["differences"]], step.get("not_compared", [])

    assert differing(["PASSED", "PASSED", "PASSED"]) == ([], [])
    assert differing(["SKIPPED"] * 3) == (
        [names[0], names[2]], [f"{names[1]}: skipped, because it needs commit 0123456, which is not in this copy"])
    assert differing(["PASSED", "FAILED", "PASSED"]) == ([names[1]], [])
    shutil.rmtree(repository / ".git")  # an unpacked archive
    assert differing(["SKIPPED"] * 3)[0] == [names[2]]


LIVE = 'def needs():\n    pytest.importorskip("langgraph", reason="x")\n\n\ndef test_a():\n    needs()\n'


@pytest.fixture
def routed(tmp_path, monkeypatch):
    """A tests/ directory with one file for each step, and both lists of expected outcomes."""
    def write(name, text):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    write("tests/test_one.py", 'TEXT = "importorskip(langgraph)"\n\n\ndef test_a():\n    pass\n')
    write("tests/test_two.py", LIVE)
    write("tests/helper.py", "def make():\n    pass\n")
    for name, test in (("tests", "tests/test_one.py::test_a"), ("governed_tests", "tests/test_two.py::test_a")):
        write(f"{reproduce.EXPECTED}/{name}.json", json.dumps({"outcomes": {test: "PASSED"}}))
    monkeypatch.setattr(reproduce, "ROOT", tmp_path)
    return write


def lost_files():
    step = {}
    reproduce.check_files(step)
    return [name.split(":")[0] for name in failed_checks(step)[1:]]


def test_a_test_file_belongs_to_the_governed_step_if_it_needs_the_live_extra(routed):
    assert reproduce.test_files() == {"tests/test_one.py": "tests", "tests/test_two.py": "governed_tests"}
    assert lost_files() == []


@pytest.mark.parametrize("name, text, step", [
    ("tests/test_new.py", "def test_a():\n    pass\n", "tests"),
    ("tests/test_new.py", LIVE, "governed_tests"),
    ("tests/test_new.py", "from langchain_core.messages import AIMessage\n", "governed_tests"),
    ("tests/test_new.py", "def test_a():\n    import openai\n", "governed_tests"),
    ("tests/deeper/new_test.py", "def test_a():\n    pass\n", "tests"),
    ("tests/test_new.py", "def broken(:\n", "tests"),
    ("tests/redteam_checks.py", "class Checks(unittest.TestCase):\n    def test_a(self):\n        pass\n", None),
])
def test_a_test_file_that_no_list_names_is_an_error(routed, name, text, step):
    routed(name, text)
    assert reproduce.test_files().get(name) == step
    assert lost_files() == [name]


def test_a_test_file_in_the_list_of_the_other_step_is_an_error(routed):
    routed("tests/test_one.py", LIVE)
    assert lost_files() == ["tests/test_one.py"]


def test_write_expected_refuses_a_file_that_gave_no_outcome(tmp_path, monkeypatch, capsys, routed):
    def run_step(name):
        def run(ctx, step):
            step.update(summary_line="", skipped_tests=[], checks=[])
            return {name: "PASSED"}
        return run

    monkeypatch.setattr(reproduce, "missing", lambda *names: [])
    monkeypatch.setattr(reproduce.platform, "system", lambda: "Linux")
    monkeypatch.setattr(reproduce.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(reproduce, "run_tests", run_step("tests/test_one.py::test_a"))
    monkeypatch.setattr(reproduce, "run_governed_tests", run_step("tests/test_two.py::test_a"))
    listing = tmp_path / reproduce.EXPECTED / "tests.json"
    before = listing.read_text()

    def written(number):
        (tmp_path / f"out{number}").mkdir()
        return reproduce.write_expected(tmp_path / f"out{number}")

    routed("tests/test_empty.py", "")
    assert written(1) == 1 and "test_empty.py" in capsys.readouterr().err and listing.read_text() == before
    (tmp_path / "tests/test_empty.py").unlink()
    routed("tests/checks.py", "def test_a():\n    pass\n")
    assert written(2) == 1 and "checks.py" in capsys.readouterr().err and listing.read_text() == before
    (tmp_path / "tests/checks.py").unlink()
    assert written(3) == 0 and listing.read_text() != before


# -- expected outcomes, written in pieces ------------------------------------------------

@pytest.fixture
def pieces(tmp_path, monkeypatch, routed):
    """A small checkout, and a stand-in for the pytest process that writes a log as pytest would."""
    if shutil.which("git") is None:
        pytest.skip("needs git")
    routed("decision_ledger/a.py", "")
    routed(".gitignore", "/runs/\n/out*/\n")
    git(tmp_path, "init", "-q")
    # Git's background maintenance would add and remove lock files below .git while a test lists the tree.
    git(tmp_path, "config", "maintenance.auto", "false")
    git(tmp_path, "config", "gc.auto", "0")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-q", "-m", "x")
    monkeypatch.setattr(reproduce, "source", real_source)
    monkeypatch.setattr(reproduce, "missing", lambda *names: [])
    monkeypatch.setattr(reproduce.platform, "system", lambda: "Linux")
    monkeypatch.setattr(reproduce.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(reproduce.os, "chown", lambda *args: None, raising=False)

    class Stub:
        root, out, code, outcome, before = tmp_path, tmp_path / "out", 0, "PASSED", staticmethod(lambda: None)

        def run(self, step, name, *args, **options):
            stub.before()
            test = "tests/test_two.py" if "governed" in name else "tests/test_one.py"
            second = "SKIPPED (needs root)" if self.user else "PASSED"
            third = "" if self.live else f"{test}::test_only_without_live PASSED [ 99%]\n"
            counts = f"{2 - bool(self.user) + (not self.live)} passed" + ", 1 skipped" * bool(self.user)
            log = f"{test}::test_a {stub.outcome} [ 50%]\n{test}::test_b {second} [ 90%]\n{third}=== {counts} in 1s ===\n"
            (self.out / name).write_text(log)
            step["exit_code"] = stub.code
            return stub.code, log

        def expected(self, *args):
            return reproduce.main(["--write-expected", *args])

        def one(self, key):
            return self.expected("--pass", key, "--out", str(self.out))

        def all(self):
            assert [self.one(key) for key in reproduce.PASSES] == [0] * len(reproduce.PASSES)

        def merge(self):
            return self.expected("--merge", "--out", str(self.out))

        def manifests(self):
            return {path.name: path.read_bytes() for path in (self.root / reproduce.EXPECTED).iterdir()}

        def edit(self, key, seal, **changes):
            path = self.out / key / reproduce.RECORD
            record = json.loads(path.read_text())
            for name, value in changes.items():
                place = record
                *parents, last = name.split("__")
                for parent in parents:
                    place = place[parent]
                place[last] = value
            if seal:
                record["sha256"] = reproduce.record_digest(record)
            path.write_text(json.dumps(record))

    stub = Stub()
    monkeypatch.setattr(reproduce.Context, "run", Stub.run)
    return stub


def test_passes_and_merge_write_the_same_bytes_as_one_command(pieces, capsys):
    before = pieces.manifests()
    assert pieces.expected("--out", str(pieces.root / "out1")) == 0
    whole = pieces.manifests()
    assert whole != before and b"test_only_without_live" in whole["tests.json"] and b"SKIPPED" in whole["tests.json"]
    git(pieces.root, "checkout", "-q", "--", ".")
    assert pieces.manifests() == before
    pieces.all()
    assert pieces.manifests() == before  # a pass alone writes no manifest
    capsys.readouterr()
    assert pieces.merge() == 0
    assert pieces.manifests() == whole
    out = capsys.readouterr().out
    assert all(f"{key}: " in out for key in reproduce.PASSES) and "all 6 passes are from" in out
    # The manifests are now changed files, and only these may be: the merge and a pass still work.
    assert pieces.merge() == 0 and pieces.manifests() == whole
    shutil.rmtree(pieces.out / "tests-user+live")
    assert pieces.one("tests-user+live") == 0 and pieces.merge() == 0 and pieces.manifests() == whole


def test_a_pass_records_its_circumstances(pieces):
    assert pieces.one("tests-user+live") == 0
    record = json.loads((pieces.out / "tests-user+live" / reproduce.RECORD).read_text())
    head = git(pieces.root, "rev-parse", "HEAD").strip()
    assert record["tree_at_start"] == record["tree_at_end"] == {"commit": head, "clean": True, "changed_files": []}
    assert record["pass"] == "tests-user+live" and record["pytest_exit_code"] == 0
    assert record["summary_line"] == "1 passed, 1 skipped in 1s"
    assert record["started_at"] <= record["finished_at"]
    environment = record["environment"]
    assert (environment["python"], environment["executable"]) == (reproduce.platform.python_version(), sys.executable)
    assert environment["platform"] and any(p.startswith("pytest==") for p in environment["packages"])
    assert pieces.one("tests-user+live") == 2  # never over an earlier one


def spoil_commit(pieces):
    git(pieces.root, "commit", "-q", "--allow-empty", "-m", "y")


def spoil_one_commit(pieces):
    """All but one pass are of the new commit."""
    spoil_commit(pieces)
    for key in list(reproduce.PASSES)[1:]:
        shutil.rmtree(pieces.out / key)
        assert pieces.one(key) == 0


def spoil_log(pieces):
    log = pieces.out / "tests-user+live" / "pytest_suite.txt"
    log.write_text(log.read_text().replace("SKIPPED (needs root)", "PASSED"))


def spoil_record_text(pieces):
    path = pieces.out / "tests-user+live" / reproduce.RECORD
    path.write_text(path.read_text()[:200])


def spoil_copy(pieces):
    shutil.rmtree(pieces.out / "tests-root+nolive")
    shutil.copytree(pieces.out / "tests-user+live", pieces.out / "tests-root+nolive")


@pytest.mark.parametrize("spoil, says", [
    (lambda p: shutil.rmtree(p.out / "tests-user+live"), ["tests-user+live: missing"]),
    (lambda p: (p.out / "tests-user+live" / reproduce.RECORD).unlink(), ["tests-user+live: started, but did not finish"]),
    (spoil_commit, [f"{key}: made at commit" for key in reproduce.PASSES]),
    (spoil_one_commit, ["tests-root+live: made at commit"]),
    (lambda p: (p.root / "tests/test_one.py").write_text("def test_a(): pass\n"), ["not a Git checkout with a clean tree", "test_one"]),
    (lambda p: p.edit("tests-user+live", True, tree_at_start__clean=False, tree_at_start__changed_files=["x"]),
     ["tests-user+live: the tree was not clean at the start of the pass: ['x']"]),
    (lambda p: p.edit("tests-user+live", True, tree_at_end__clean=False), ["not clean at the end of the pass"]),
    (lambda p: p.edit("tests-user+live", True, environment__python="3.13.1"),
     ["tests-user+live: another python than tests-root+live: \"3.13.1\""]),
    (lambda p: p.edit("tests-user+live", True, environment__executable="/x"), ["another executable"]),
    (lambda p: p.edit("tests-user+live", True, environment__packages=[]), ["another packages"]),
    (lambda p: p.edit("tests-user+live", False, pytest_exit_code=0, summary_line="2 passed in 1s"), ["edited or damaged"]),
    (lambda p: p.edit("tests-user+live", True, summary_line="2 passed in 1s"), ["not that of the log"]),
    (lambda p: p.edit("tests-user+live", True, pytest_exit_code=-9), ["pytest exited -9"]),
    (spoil_log, ["tests-user+live: pytest_suite.txt is not the log that was recorded"]),
    (spoil_record_text, ["tests-user+live: cannot be read"]),
    (spoil_copy, ["tests-root+nolive: pass.json is not the record of this pass"]),
], ids=["missing", "killed", "commit", "one-commit", "dirty-now", "dirty-start", "dirty-end", "interpreter", "path",
        "packages", "edited", "summary", "exit-status", "log", "truncated", "copied"])
def test_the_merge_writes_nothing_if_a_pass_does_not_fit(pieces, capsys, spoil, says):
    pieces.all()
    before = pieces.manifests()
    spoil(pieces)
    capsys.readouterr()
    assert pieces.merge() == 1
    err = capsys.readouterr().err
    assert "ERROR nothing written" in err and all(text in err for text in says), err
    assert pieces.manifests() == before


def test_a_pass_that_is_not_clean_or_not_green_cannot_be_merged(pieces, capsys):
    key = "tests-root+live"
    (pieces.root / "new.py").write_text("")
    assert pieces.one(key) == 1 and "clean tree" in capsys.readouterr().err and not (pieces.out / key).exists()
    (pieces.root / "new.py").unlink()
    pieces.all()
    before = pieces.manifests()

    def again(says):
        shutil.rmtree(pieces.out / key)
        assert pieces.one(key) == 1 and "cannot be merged" in capsys.readouterr().err
        assert pieces.merge() == 1 and says in capsys.readouterr().err and pieces.manifests() == before

    pieces.before = lambda: (pieces.root / "new.py").write_text("")  # while the pass runs
    again("not clean at the end")
    (pieces.root / "new.py").unlink()
    pieces.before = lambda: None
    pieces.outcome = "FAILED"
    again("'tests/test_one.py::test_a': 'FAILED'")


@pytest.mark.parametrize("place", ["tests", "scripts", "new", ".", ".git/x", "runs_not"])
def test_the_output_may_not_go_where_it_could_hide_a_change(pieces, monkeypatch, capsys, place):
    """Once the output directory was left out of the comparison with the commit, and with it every change in it."""
    test = pieces.root / "tests/test_one.py"
    test.write_text(test.read_text() + "\n\ndef test_uncommitted():\n    pass\n")
    before, listing = pieces.manifests(), sorted(pieces.root.rglob("*"))
    monkeypatch.setattr(reproduce, "STEPS", (("s", "title", ("core",), _matched),))
    for args in (["--write-expected", "--pass", "tests-root+live"], ["--write-expected", "--merge"],
                 ["--write-expected"], ["--tier", "core"]):
        with pytest.raises(SystemExit) as stopped:
            reproduce.main([*args, "--out", str(pieces.root / place)])
        assert stopped.value.code == 2 and "Git does not ignore it" in capsys.readouterr().err
    assert pieces.manifests() == before and sorted(pieces.root.rglob("*")) == listing


def test_an_ignored_directory_with_a_tracked_file_is_no_place_for_the_output(pieces, capsys):
    (pieces.root / "runs").mkdir()
    (pieces.root / "runs/kept.py").write_text("")
    assert reproduce.output_problem(pieces.root / "runs/a") is None
    git(pieces.root, "add", "-f", "runs/kept.py")
    assert reproduce.output_problem(pieces.root / "runs") and reproduce.output_problem(pieces.root / "runs/a") is None
    assert reproduce.output_problem(pieces.root.parent / "elsewhere") is None


def test_a_change_elsewhere_is_seen_whatever_the_output_directory(tmp_path, monkeypatch, repository):
    (repository / "decision_ledger/a-b").write_text("edited")
    code, result, text = run_main(repository, monkeypatch)
    assert code == 5 and result.startswith("REPRODUCED WITH LOCAL CHANGES") and "M decision_ledger/a-b" in text


def test_a_pass_that_is_killed_leaves_no_record(pieces, capsys):
    def killed():
        raise KeyboardInterrupt

    pieces.before = killed
    with pytest.raises(KeyboardInterrupt):
        pieces.one("tests-root+live")
    assert pieces.merge() == 1 and "tests-root+live: started, but did not finish" in capsys.readouterr().err


@pytest.mark.parametrize("args", [
    ["--merge", "--out", "x"], ["--pass", "tests-root+live", "--out", "x"], ["--list-passes"],
    ["--write-expected", "--merge"], ["--write-expected", "--pass", "tests-root+live"],
    ["--write-expected", "--pass", "other", "--out", "x"],
    ["--write-expected", "--merge", "--pass", "tests-root+live", "--out", "x"]])
def test_the_options_for_pieces_are_refused_where_they_make_no_sense(args):
    with pytest.raises(SystemExit) as stopped:
        reproduce.main(args)
    assert stopped.value.code == 2


def test_the_passes_are_listed(capsys):
    assert reproduce.main(["--write-expected", "--list-passes"]) == 0
    assert capsys.readouterr().out.split() == [
        "tests-root+live", "governed_tests-root+live", "tests-user+live", "governed_tests-user+live",
        "tests-root+nolive", "tests-user+nolive"]


def test_a_module_skipped_as_a_whole_is_an_outcome():
    log = ("tests/test_x.py::test_a PASSED [100%]\n"
           "SKIPPED [1] tests/test_y.py:36: needs the extra\nSKIPPED [1] tests/test_x.py:3: other\n")
    assert reproduce.outcomes(log) == {"tests/test_x.py::test_a": "PASSED", "tests/test_y.py": "SKIPPED"}


def test_an_outcome_after_text_that_the_test_printed_is_read():
    log = "tests/test_x.py::test_a \nWCAG:\n  1\nPASSED      [ 50%]\ntests/test_x.py::test_b FAILED [100%]\n"
    assert reproduce.outcomes(log) == {"tests/test_x.py::test_a": "PASSED", "tests/test_x.py::test_b": "FAILED"}


def test_a_test_missing_from_the_log_is_noticed(tmp_path):
    step = {}
    reproduce.pytest(Prepared(tmp_path, "tests/test_x.py::test_a PASSED\n=== 2 passed in 1s ===\n"), step, "x")
    assert failed_checks(step) == ["the log names every test that pytest counted"]


# -- verdict -----------------------------------------------------------------------------

def run_main(tmp_path, monkeypatch, *args, function=_matched, python="3.12.3"):
    monkeypatch.setattr(reproduce, "STEPS", (("s", "title", ("core",), function),))
    monkeypatch.setattr(reproduce.platform, "python_version", lambda: python)
    code = reproduce.main(["--out", str(tmp_path / "out"), *args])
    report = json.loads((tmp_path / "out" / "reproduction-report.json").read_text())
    assert report["exit_code"] == code
    return code, report["result"], (tmp_path / "out" / "summary.txt").read_text()


def test_a_clean_full_run_names_the_commit(tmp_path, monkeypatch):
    code, result, text = run_main(tmp_path, monkeypatch)
    assert (code, result) == (0, f"REPRODUCED at {COMMIT}") and "not checked" not in text


def test_another_python_version_is_named_and_changes_no_exit_code(tmp_path, monkeypatch):
    code, result, text = run_main(tmp_path, monkeypatch, python="3.14.4")
    assert (code, result) == (0, f"REPRODUCED at {COMMIT}, on Python 3.14.4")
    assert "\nPython 3.14.4, " in text and f", {os.cpu_count()} CPUs, " in text
    assert "the tested version is Python 3.12; this run used 3.14.4" in text

    def differs(ctx, step):
        reproduce.check(step, "x", False)

    shutil.rmtree(tmp_path / "out")
    code, result, text = run_main(tmp_path, monkeypatch, function=differs, python="3.14.4")
    assert (code, result) == (1, "NOT REPRODUCED") and "the tested version is Python 3.12" in text
    shutil.rmtree(tmp_path / "out")
    code, _, text = run_main(tmp_path, monkeypatch, function=differs)
    assert code == 1 and "tested version" not in text


@pytest.mark.parametrize("outcomes, note", [
    (["PASSED", "XFAIL"], ""), (["PASSED", "SKIPPED"], ", 1 test skipped"), (["SKIPPED"] * 4, ", 4 tests skipped")])
def test_skipped_tests_qualify_the_result(tmp_path, monkeypatch, outcomes, note):
    """As in a shallow clone, where tests may skip because an earlier commit is missing."""
    code, result, _ = run_main(tmp_path, monkeypatch, function=lambda ctx, step: step.update(
        tests={f"tests/test_x.py::test_{i}": outcome for i, outcome in enumerate(outcomes)}))
    assert (code, result) == (0, f"REPRODUCED at {COMMIT}{note}")


def test_a_reduced_run_never_exits_0(tmp_path, monkeypatch):
    code, result, text = run_main(tmp_path, monkeypatch, "--kill9-trials", "1")
    assert code == 4 and result.startswith("REPRODUCED (REDUCED: 1 of 50 kill -9 trials)")
    assert result in text


@pytest.mark.parametrize("stated, changes, code, start, note", [
    (COMMIT, "", 0, f"REPRODUCED at {COMMIT}, commit not checked", "commit not checked"),
    (f"{COMMIT} with local changes", " M bench/custody/results/kill9.json;  M README.md", 5,
     "REPRODUCED WITH LOCAL CHANGES", "COMMITTED EVIDENCE MODIFIED:  M bench/custody/results/kill9.json"),
    (f"{COMMIT} with local changes", "", 5, "REPRODUCED WITH LOCAL CHANGES", "which files was not recorded"),
    ("", "", 5, "REPRODUCED AT AN UNKNOWN COMMIT", "commit unknown"),
    ("main", "", 5, "REPRODUCED AT AN UNKNOWN COMMIT", "commit unknown"),
])
def test_without_git_the_commit_is_what_the_caller_states(
        tmp_path, monkeypatch, stated, changes, code, start, note):
    monkeypatch.setattr(reproduce, "source", real_source)
    monkeypatch.setattr(reproduce, "git_root", lambda: None)
    monkeypatch.setenv("ADL_SOURCE_COMMIT", stated)
    monkeypatch.setenv("ADL_SOURCE_CHANGES", changes)
    found, result, text = run_main(tmp_path, monkeypatch)
    assert found == code and result.startswith(start) and note in text


def git(directory, *args):
    return subprocess.run(["git", "-C", str(directory), "-c", "user.email=t@example.invalid", "-c", "user.name=t",
                           "-c", "commit.gpgsign=false", *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repository(tmp_path, monkeypatch):
    if shutil.which("git") is None:
        pytest.skip("needs git")
    tree = tmp_path / "tree"
    for name in ("decision_ledger/a.py", "decision_ledger/a/b.py", "decision_ledger/a-b",
                 "bench/custody/results/kill9.json", "evidence/live/1/evaluation-bundle.tar.gz", "README.md"):
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_text(name)
    (tree / ".gitignore").write_text("/out/\n")
    (tree / "decision_ledger" / "a.py").chmod(0o755)
    git(tree, "init", "-q")
    git(tree, "add", ".")
    git(tree, "commit", "-q", "-m", "x")
    monkeypatch.setattr(reproduce, "ROOT", tree)
    monkeypatch.setattr(reproduce, "source", real_source)
    return tree


@pytest.mark.parametrize("name", ["bench/custody/results/kill9.json", "evidence/live/1/evaluation-bundle.tar.gz"])
def test_an_edited_result_is_named_and_does_not_exit_0(tmp_path, monkeypatch, repository, name):
    assert run_main(repository, monkeypatch)[0] == 0  # its own output directory is no change
    shutil.rmtree(repository / "out")
    (repository / name).write_text("edited")
    code, result, text = run_main(tmp_path, monkeypatch)
    assert code == 5 and result.startswith("REPRODUCED WITH LOCAL CHANGES")
    assert f"COMMITTED EVIDENCE MODIFIED:  M {name}" in text


def test_a_change_during_the_run_is_noticed(tmp_path, monkeypatch, repository):
    def edits(ctx, step):
        (repository / "README.md").write_text("edited")

    code, _, text = run_main(tmp_path, monkeypatch, function=edits)
    assert code == 5 and "changed during the run" in text and "M README.md" in text


def test_tree_hash_is_that_of_git(repository):
    (repository / "decision_ledger" / "__pycache__").mkdir()
    (repository / "decision_ledger" / "__pycache__" / "a.pyc").write_text("x")
    expected = git(repository, "rev-parse", "HEAD:decision_ledger").strip()
    assert reproduce.tree_hash(repository / "decision_ledger") == expected
    (repository / "decision_ledger" / "a.py").chmod(0o644)
    assert reproduce.tree_hash(repository / "decision_ledger") != expected


# -- container wrapper, with a stand-in for docker ------------------------------------------

@pytest.mark.parametrize("build, run, report, code, says", [
    (0, 0, 0, 0, "RESULT reproduce.py exited 0"),
    (0, 1, 1, 1, "RESULT reproduce.py exited 1"),
    (1, 0, None, 10, "RESULT docker build failed (1); nothing was compared"),
    (0, 137, None, 11, "RESULT no report"),
    (0, 1, None, 11, "RESULT no report"),
    (0, 0, 1, 11, "RESULT no report"),
])
def test_the_wrapper_tells_a_docker_failure_from_a_result(tmp_path, build, run, report, code, says):
    fake = tmp_path / "docker"
    write = "" if report is None else (
        f"mkdir \"$3\"; printf '{{\\n  \"exit_code\": {report},\\n}}\\n' > \"$3/reproduction-report.json\"")
    fake.write_text(f"""#!/bin/sh
case $1 in
  build) exit {build} ;;
  run) exit {run} ;;
  cp) {write or 'exit 1'} ;;
esac
""")
    fake.chmod(0o755)
    done = subprocess.run(["bash", str(ROOT / "scripts" / "reproduce-in-container.sh"), "core", str(tmp_path / "out")],
                          env={**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"},
                          capture_output=True, text=True)
    assert done.returncode == code and says in done.stdout + done.stderr


def exported_wrapper(tmp_path, commit):
    """The wrapper in a directory without .git, with a stand-in for docker that records its arguments."""
    export, log = tmp_path / "export", tmp_path / "log"
    (export / "scripts").mkdir(parents=True)
    shutil.copy(ROOT / "scripts" / "reproduce-in-container.sh", export / "scripts")
    fake = tmp_path / "docker"
    fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >> "{log}"\nexit 1\n')
    fake.chmod(0o755)
    done = subprocess.run(["bash", str(export / "scripts" / "reproduce-in-container.sh"), "core"],
                          capture_output=True, text=True, env={
                              **os.environ, "ADL_SOURCE_COMMIT": commit,
                              "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"})
    return done, log.read_text().splitlines() if log.exists() else []


def test_the_wrapper_passes_a_stated_commit_on_in_an_archive(tmp_path):
    done, arguments = exported_wrapper(tmp_path, COMMIT)
    assert done.returncode == 10 and f"SOURCE_COMMIT={COMMIT}" in arguments and "not checked" in done.stderr


def test_the_wrapper_refuses_a_stated_commit_that_is_no_hash(tmp_path):
    done, arguments = exported_wrapper(tmp_path, "main")
    assert done.returncode == 2 and arguments == []


def test_the_wrapper_says_when_the_output_cannot_be_created(tmp_path):
    (tmp_path / "file").write_text("x")
    done = subprocess.run(["bash", str(ROOT / "scripts" / "reproduce-in-container.sh"), "core",
                           str(tmp_path / "file" / "out")], capture_output=True, text=True)
    assert done.returncode == 12 and "RESULT the output path" in done.stderr


def test_the_wrapper_does_not_write_into_the_tracked_checkout():
    done = subprocess.run(["bash", str(ROOT / "scripts" / "reproduce-in-container.sh"), "core",
                           str(ROOT / "reproduction-output")], capture_output=True, text=True)
    assert done.returncode == 2 and "runs/" in done.stderr
