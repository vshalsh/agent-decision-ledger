"""The comparison in scripts/reproduce.py: what it catches, what it reports, when it exits 0.

The evidence scripts themselves are not run here, except once in a tier whose steps are replaced.
"""

import copy
import importlib.util
import json
import os
import shutil
import subprocess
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
    monkeypatch.setattr(reproduce, "source", lambda out=None: copy.deepcopy(CLEAN))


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


# -- shape of what is not compared -----------------------------------------------------

C = reproduce.CUSTODY


@pytest.mark.parametrize("relative, path, edit", [
    ("latency", ("results", 0, "full_verify_local", "samples_ms"), lambda v: v[:-1]),
    ("latency", ("results", 0, "full_verify_local", "samples_ms"), lambda v: {str(i): x for i, x in enumerate(v)}),
    ("refusals", ("environment", "cpu"), lambda v: {"name": v}),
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


def test_a_lost_timing_is_a_mismatch(tmp_path):
    document = load(f"{C}/latency.json")
    document["results"][0]["full_verify_local"]["median_ms"] = None
    step = reproduce.execute(Prepared(tmp_path, document), "s", "t", reproduce.custody_json("latency", 1))
    assert step["status"] == "mismatch" and failed_checks(step) == ["every timing is a number, not negative"]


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
                              "environment": {"python": "", "platform": "", "euid": 0}, "not_in_tier": []})
    assert all(name in text for name in differences)
    ctx.live = False
    assert reproduce.execute(ctx, "s", "t", reproduce.governed_tests)["status"] == "failed"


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

def run_main(tmp_path, monkeypatch, *args, function=_matched):
    monkeypatch.setattr(reproduce, "STEPS", (("s", "title", ("core",), function),))
    code = reproduce.main(["--out", str(tmp_path / "out"), *args])
    report = json.loads((tmp_path / "out" / "reproduction-report.json").read_text())
    assert report["exit_code"] == code
    return code, report["result"], (tmp_path / "out" / "summary.txt").read_text()


def test_a_clean_full_run_names_the_commit(tmp_path, monkeypatch):
    code, result, text = run_main(tmp_path, monkeypatch)
    assert (code, result) == (0, f"REPRODUCED at {COMMIT}") and "not checked" not in text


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
                 "bench/custody/results/kill9.json", "README.md"):
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_text(name)
    (tree / "decision_ledger" / "a.py").chmod(0o755)
    git(tree, "init", "-q")
    git(tree, "add", ".")
    git(tree, "commit", "-q", "-m", "x")
    monkeypatch.setattr(reproduce, "ROOT", tree)
    monkeypatch.setattr(reproduce, "source", real_source)
    return tree


def test_an_edited_result_is_named_and_does_not_exit_0(tmp_path, monkeypatch, repository):
    assert run_main(repository, monkeypatch)[0] == 0  # its own output directory is no change
    shutil.rmtree(repository / "out")
    (repository / "bench/custody/results/kill9.json").write_text("edited")
    code, result, text = run_main(tmp_path, monkeypatch)
    assert code == 5 and result.startswith("REPRODUCED WITH LOCAL CHANGES")
    assert "COMMITTED EVIDENCE MODIFIED:  M bench/custody/results/kill9.json" in text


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


def test_the_wrapper_does_not_write_into_the_tracked_checkout():
    done = subprocess.run(["bash", str(ROOT / "scripts" / "reproduce-in-container.sh"), "core",
                           str(ROOT / "reproduction-output")], capture_output=True, text=True)
    assert done.returncode == 2 and "runs/" in done.stderr
