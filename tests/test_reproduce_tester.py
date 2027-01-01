"""System tester: can scripts/reproduce.py be made to say "reproduced" when it should not?

The step functions run for real; only the evidence script behind them is replaced by a stub
that returns a prepared output. The strict xfail tests are open defects: each one passes
(and so fails the run) once reproduce.py is fixed, and the marker is then to be removed.
"""

import copy
import datetime
import importlib.util
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("adl_reproduce_tester", ROOT / "scripts" / "reproduce.py")
reproduce = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reproduce)

C = reproduce.CUSTODY


def read(relative):
    text = (ROOT / relative).read_text(encoding="utf-8")
    return [json.loads(x) for x in text.splitlines()] if relative.endswith(".jsonl") else json.loads(text)


def locate(document, path):
    keys = path.split(".")
    for key in keys[:-1]:
        document = document[int(key) if isinstance(document, list) else key]
    return document, int(keys[-1]) if isinstance(document, list) else keys[-1]


def changed(document, path, value):
    document = copy.deepcopy(document)
    parent, key = locate(document, path)
    parent[key] = value
    return document


def removed(document, path):
    document = copy.deepcopy(document)
    parent, key = locate(document, path)
    del parent[key]
    return document


class Stub(reproduce.Context):
    """A context whose evidence scripts print ``output``."""

    def __init__(self, out, output, kill9_trials=reproduce.KILL9_TRIALS, code=0):
        super().__init__(out, kill9_trials)
        self.output, self.code = output, code

    def run(self, step, name, *args, timeout, ok=(0,), **env):
        step["regenerated"], step["exit_code"] = name, self.code
        if self.code not in ok:
            step["failure"] = f"the script exited {self.code}"
        return self.code, self.output


def step_of(tmp_path, function, output, **options):
    return reproduce.execute(Stub(tmp_path, output, **options), "s", "title", function)


# -- comparison ------------------------------------------------------------------------

DETERMINISTIC = [
    (reproduce.INTEGRITY, "0.head", "0" * 64),
    (reproduce.INTEGRITY, "0.detected", 527),
    (f"{C}/five_modes.json", "results.11.observed.hmac_prefix", False),
    (f"{C}/refusals.json", "results.0.observed.code", "other"),
    (f"{C}/kill9.json", "lost_acknowledged_commits_total", 1),
    (f"{C}/kill9.json", "results.7.lost_acknowledged", 1),
    (f"{C}/kill9.json", "results.7.killed_after_ack", 1),
    (f"{C}/privsep.json", "operations_denied", 16),
    (f"{C}/latency.json", "results.0.deltas.0.request_bytes", 1),
    (reproduce.MATRIX, "runs.0.reconcile.records_checked", 430),
    (reproduce.MATRIX, "runs.0.reconcile.mismatches", None),
    (reproduce.MATRIX, "runs.0.timings.totals.gateway_round_trips.policy.count", 13),
]


@pytest.mark.parametrize("relative, path, value", DETERMINISTIC)
def test_a_changed_deterministic_field_is_named(relative, path, value):
    document = read(relative)
    result = reproduce.compare(document, changed(document, path, value), reproduce.SPECS[relative])
    assert [r["path"] for r in result["mismatches"]] == [path]


@pytest.mark.parametrize("relative, path", [
    (f"{C}/kill9.json", "acknowledged_commits_total"),
    (f"{C}/latency.json", "results.0.full_verify_local.median_ms"),
    (reproduce.MATRIX, "runs.0.wall_seconds"),
])
def test_a_changed_machine_dependent_field_is_listed_and_not_counted(relative, path):
    document = read(relative)
    result = reproduce.compare(document, changed(document, path, -1), reproduce.SPECS[relative])
    assert result["mismatches"] == []
    assert path in [r["path"] for r in result["machine_dependent"] if r["regenerated"] == -1]


@pytest.mark.parametrize("value", ["15", 15.0, None, True])
def test_a_type_change_is_a_mismatch(tmp_path, value):
    document = changed(read(f"{C}/refusals.json"), "attempts", value)
    step = step_of(tmp_path, reproduce.custody_json("refusals", 1), json.dumps(document))
    assert step["status"] == "mismatch" and [r["path"] for r in step["mismatches"]] == ["attempts"]


@pytest.mark.parametrize("output", ["", '{"attempts": 15,'])
def test_an_empty_or_truncated_result_fails(tmp_path, output):
    assert step_of(tmp_path, reproduce.custody_json("refusals", 1), output)["status"] == "failed"


def test_a_missing_committed_result_fails(tmp_path, monkeypatch):
    text = (ROOT / C / "refusals.json").read_text()
    monkeypatch.setattr(reproduce, "ROOT", tmp_path)
    assert step_of(tmp_path, reproduce.custody_json("refusals", 1), text)["status"] == "failed"


def test_a_script_that_exits_nonzero_fails_even_with_equal_output(tmp_path):
    text = (ROOT / C / "refusals.json").read_text()
    assert step_of(tmp_path, reproduce.custody_json("refusals", 1), text, code=1)["status"] == "failed"


def test_a_script_that_times_out_fails(tmp_path):
    def slow(ctx, step):
        ctx.run(step, "slow.txt", "-c", "import time; time.sleep(30)", timeout=1)

    step = reproduce.execute(reproduce.Context(tmp_path, 1), "s", "t", slow)
    assert step["status"] == "failed" and "no result after" in step["failure"]


# -- per-test outcomes -----------------------------------------------------------------

LOG = f"{C}/pytest_test_custody.txt"
ONE = "test_latency_script_runs_and_reports_every_measurement"


@pytest.mark.parametrize("edit", [
    lambda t: t.replace(f"{ONE} PASSED", f"{ONE} SKIPPED (x)"),
    lambda t: t.replace(f"{ONE} PASSED", f"{ONE} FAILED"),
    lambda t: "\n".join(x for x in t.splitlines() if ONE not in x),
], ids=["skipped", "failed", "gone"])
def test_a_custody_test_that_changes_outcome_is_caught(tmp_path, edit):
    step = step_of(tmp_path, reproduce.tests, edit((ROOT / LOG).read_text()))
    assert step["status"] == "mismatch" and [r["path"] for r in step["mismatches"]] == [
        f"tests/test_custody.py::{ONE}.outcome"]


# -- metadata --------------------------------------------------------------------------

def badly_formed_release_fields(cff):
    """``doi`` and ``date-released`` are optional (docs/RELEASE.md adds them after the tag), and
    when present must be a Zenodo DOI and an ISO date: no placeholder, nothing empty."""
    bad = []
    for name, value in re.findall(r"^(doi|date-released):[ \t]*(.*?)[ \t]*$", cff, re.M):
        value = value[1:-1] if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'" else value
        if name == "doi":
            good = re.fullmatch(r"10\.5281/zenodo\.[1-9][0-9]*", value) is not None
        else:
            good = re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is not None and _is_date(value)
        if not good:
            bad.append(name)
    return bad


def _is_date(value):
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        return False
    return True


def test_release_metadata_agrees():
    cff = (ROOT / "CITATION.cff").read_text(encoding="utf-8")
    zenodo = json.loads((ROOT / ".zenodo.json").read_text(encoding="utf-8"))
    project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    version = re.search(r'^version = "([^"]+)"', project, re.M).group(1)
    assert zenodo["version"] == version and f'version: "{version}"' in cff
    assert zenodo["license"] == "MIT" and "license: MIT" in cff
    assert zenodo["creators"] == [{"name": "Sharma, Vishal", "orcid": "0009-0000-4684-7790"}]
    assert cff.count("family-names:") == 1 and "vishal.im@gmail.com" in cff
    digits = zenodo["creators"][0]["orcid"].replace("-", "")
    total = 0
    for digit in digits[:-1]:  # ISO 7064 MOD 11-2
        total = (total + int(digit)) * 2
    assert digits[-1] == "0123456789X"[(12 - total % 11) % 11]
    assert not re.search(r"^\s+affiliation:", cff, re.M)
    assert badly_formed_release_fields(cff) == []


@pytest.mark.parametrize("line, good", [
    ("doi: 10.5281/zenodo.1234567", True),
    ('doi: "10.5281/zenodo.1234567"', True),
    ("date-released: 2027-01-31", True),
    ("date-released: '2027-01-31'", True),
    ("# doi: (the DOI that Zenodo assigns)", True),
    ("doi:", False),
    ("doi: TODO", False),
    ("doi: 10.5281/zenodo.XXXXXXX", False),
    ("doi: 10.5281/zenodo.0000000", False),
    ("doi: (the DOI that Zenodo assigns)", False),
    ("doi: https://doi.org/10.5281/zenodo.1234567", False),
    ("date-released: YYYY-MM-DD", False),
    ("date-released: 2027-02-30", False),
    ("date-released: 31-01-2027", False),
])
def test_a_doi_and_release_date_must_be_well_formed(line, good):
    assert (badly_formed_release_fields(f"title: x\n{line}\n") == []) is good


# -- open defects, and the retest of 598e58a ---------------------------------------------

def defect(reason):
    return pytest.mark.xfail(strict=True, reason=reason)


@pytest.mark.parametrize("relative, path", [
    (f"{C}/latency.json", "results.0.deltas.0.direct_post"),
    (f"{C}/refusals.json", "environment"),
])
def test_a_missing_excluded_block_is_noticed(relative, path):
    document = read(relative)
    assert reproduce.compare(document, removed(document, path), reproduce.SPECS[relative])["mismatches"]


def test_a_list_turned_into_an_object_is_a_mismatch():
    assert reproduce.compare({"x": [1, 2]}, {"x": {"0": 1, "1": 2}}, ())["mismatches"]


def test_a_duplicated_matrix_run_is_noticed():
    document = read(reproduce.MATRIX)
    doubled = {**document, "runs": [{**document["runs"][0], "passed": False}, *document["runs"]]}
    everything = lambda name: True  # noqa: E731
    assert reproduce.without_runs(document, everything) != reproduce.without_runs(doubled, everything)


def test_governed_tests_that_all_skip_do_not_match(tmp_path, monkeypatch):
    monkeypatch.setattr(reproduce, "need_live", lambda: None)
    log = "tests/test_governed_refunds.py::test_a SKIPPED (x) [100%]\n== 1 skipped in 0.1s ==\n"
    assert step_of(tmp_path, reproduce.governed_tests, log)["status"] != "matched"


def test_a_disappeared_non_custody_test_is_noticed(tmp_path):
    # The suite's log holds the custody tests only: test_grounding and the rest are gone.
    assert step_of(tmp_path, reproduce.tests, (ROOT / LOG).read_text())["status"] != "matched"


def test_kill9_without_a_kill_during_the_burst_does_not_match(tmp_path):
    document = read(f"{C}/kill9.json")
    document["trials_killed_while_producer_sending"] = 0
    for row in document["results"]:
        row["producer_still_sending_at_kill"] = False
    assert step_of(tmp_path, reproduce.kill9, json.dumps(document))["status"] != "matched"


def _run_main(tmp_path, monkeypatch, capsys, function, *args):
    monkeypatch.setattr(reproduce, "STEPS", (("s", "title", ("core",), function),))
    code = reproduce.main(["--tier", "core", "--out", str(tmp_path / "out"), *args])
    return code, capsys.readouterr().out


def test_a_reduced_kill9_run_is_not_reported_as_the_full_one(tmp_path, monkeypatch, capsys):
    document = read(f"{C}/kill9.json")
    document["results"], document["trials"] = document["results"][:1], 1

    def one_trial(ctx, step):
        stub = Stub(ctx.out, json.dumps(document), kill9_trials=ctx.kill9_trials)
        reproduce.kill9(stub, step)

    code, _ = _run_main(tmp_path, monkeypatch, capsys, one_trial, "--kill9-trials", "1")
    # summary.txt, not stdout: stdout ends with the report's path, which holds this test's name.
    text = (tmp_path / "out" / "summary.txt").read_text()
    assert code != 0 or "1 of 50" in text or "reduced" in text


def _git(directory, *args):
    subprocess.run(["git", "-C", str(directory), "-c", "user.email=t@example.invalid", "-c", "user.name=t",
                    "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)


needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


@needs_git
def test_the_summary_says_when_the_tree_is_modified(tmp_path, monkeypatch, capsys):
    tree = tmp_path / "tree"
    tree.mkdir()
    _git(tree, "init", "-q")
    _git(tree, "commit", "-q", "--allow-empty", "-m", "x")
    (tree / "edited").write_text("x")
    monkeypatch.setattr(reproduce, "ROOT", tree)
    _, out = _run_main(tmp_path, monkeypatch, capsys, lambda ctx, step: None)
    assert re.search("modified|local changes|not clean|dirty", out)


@needs_git
def test_an_export_inside_another_repository_has_no_commit(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "unrelated")
    (tmp_path / "export").mkdir()
    monkeypatch.setattr(reproduce, "ROOT", tmp_path / "export")
    monkeypatch.delenv("ADL_SOURCE_COMMIT", raising=False)
    assert reproduce.source()["commit"] is None


# -- retest of 598e58a: expected outcomes ------------------------------------------------

def _fake_test_step(outcomes):
    def run(ctx, step):
        step.update(summary_line="", skipped_tests=[])
        reproduce.check(step, "tests were collected", True)
        return dict(outcomes)
    return run


@pytest.mark.parametrize("bad", ["FAILED", "ERROR", "XPASS"])
def test_write_expected_writes_nothing_when_a_test_does_not_pass(tmp_path, monkeypatch, bad):
    root, out = tmp_path / "root", tmp_path / "out"
    out.mkdir()
    monkeypatch.setattr(reproduce, "ROOT", root)
    monkeypatch.setattr(reproduce, "missing", lambda *names: [])
    monkeypatch.setattr(reproduce.platform, "system", lambda: "Linux")
    monkeypatch.setattr(reproduce.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(reproduce, "run_tests", _fake_test_step({"tests/a.py::ok": "PASSED"}))
    monkeypatch.setattr(reproduce, "run_governed_tests", _fake_test_step({"tests/g.py::no": bad}))
    assert reproduce.write_expected(out) == 1
    assert not root.exists()


def test_a_manifest_that_cannot_expect_a_failure(tmp_path, monkeypatch):
    manifest = tmp_path / reproduce.EXPECTED / "tests.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"profiles": ["user+live"], "outcomes": {"tests/a.py::t": "FAILED"}}))
    monkeypatch.setattr(reproduce, "ROOT", tmp_path)
    context = reproduce.Context(tmp_path, 50)
    context.root, context.live = False, True
    with pytest.raises(reproduce.Failed, match="cannot be expected"):
        reproduce.compare_outcomes(context, {}, "tests", {"tests/a.py::t": "FAILED"})


# -- retest of 598e58a: known limits, pinned so that a change in them is seen ------------

def _repository(tmp_path, monkeypatch):
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "evidence.txt").write_text("committed")
    (tree / ".gitignore").write_text("ignored.txt\n")
    _git(tree, "init", "-q")
    _git(tree, "add", ".")
    _git(tree, "commit", "-q", "-m", "x")
    monkeypatch.setattr(reproduce, "ROOT", tree)
    return tree


@needs_git
@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_known_limit_an_edit_hidden_from_git_status_counts_as_clean(tmp_path, monkeypatch, flag):
    tree = _repository(tmp_path, monkeypatch)
    _git(tree, "update-index", flag, "evidence.txt")
    (tree / "evidence.txt").write_text("edited")
    assert reproduce.source()["working_tree_clean"] is True


@needs_git
def test_known_limit_an_ignored_file_counts_as_clean(tmp_path, monkeypatch):
    tree = _repository(tmp_path, monkeypatch)
    (tree / "ignored.txt").write_text("x")
    assert reproduce.source()["working_tree_clean"] is True


@needs_git
def test_known_limit_a_change_undone_before_the_end_of_the_run_is_not_seen(tmp_path, monkeypatch, capsys):
    tree = _repository(tmp_path, monkeypatch)

    def edit_and_restore(ctx, step):
        (tree / "evidence.txt").write_text("edited")
        (tree / "evidence.txt").write_text("committed")

    assert _run_main(tmp_path, monkeypatch, capsys, edit_and_restore)[0] == 0


def test_known_limit_a_stated_commit_is_believed_and_marked(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(reproduce, "ROOT", tmp_path)
    monkeypatch.setattr(reproduce, "git_root", lambda: None)
    monkeypatch.setenv("ADL_SOURCE_COMMIT", "b" * 40)
    code, out = _run_main(tmp_path, monkeypatch, capsys, lambda ctx, step: None)
    assert code == 0 and f"REPRODUCED at {'b' * 40}, commit not checked" in out


def test_known_limit_the_number_of_subtests_is_not_compared():
    log = "tests/a.py::t PASSED\n== 1 passed, {} subtests passed in 1s ==\n"
    step_a, step_b = ({} for _ in range(2))
    for step, count in ((step_a, 3), (step_b, 1)):
        counted = sum(map(int, reproduce.COUNTED.findall(log.format(count).splitlines()[-1])))
        step["n"] = (reproduce.outcomes(log.format(count)), counted)
    assert step_a == step_b


# -- retest of 598e58a: open defects -----------------------------------------------------

@defect("an excluded value can be replaced by an empty object or list")
@pytest.mark.parametrize("empty", [{}, []])
def test_an_excluded_value_turned_into_a_container_is_noticed(empty):
    relative = f"{C}/latency.json"
    document = read(relative)
    after = changed(document, "environment.cpu", empty)
    assert reproduce.compare(document, after, reproduce.SPECS[relative])["mismatches"]


@defect("a refused start may claim that recovered heads did not match")
def test_a_refused_start_with_recovered_heads_is_noticed(tmp_path):
    document = read(f"{C}/kill9.json")
    document["results"][0].update(restart="refused_incomplete_final_line", exit_code=1,
                                  recovered_heads_match_ledger=False)
    document["restart_outcomes"].update(started=49, refused_incomplete_final_line=1)
    assert step_of(tmp_path, reproduce.kill9, json.dumps(document))["status"] != "matched"


@defect("an output path that cannot be created ends in exit 1, which means NOT REPRODUCED")
@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_the_wrapper_does_not_exit_1_for_an_unusable_output_path(tmp_path):
    fake = tmp_path / "docker"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    (tmp_path / "file").write_text("x")
    done = subprocess.run(["bash", str(ROOT / "scripts" / "reproduce-in-container.sh"), "core",
                           str(tmp_path / "file" / "out")], capture_output=True, text=True,
                          env={**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"})
    assert done.returncode != 1
