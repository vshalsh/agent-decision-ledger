"""scripts/verify_live_evidence.py, with made-up bundles and a stand-in for verify_bundle. No live run is involved."""

import importlib.util
import io
import json
import re
import shutil
import subprocess
import tarfile
from hashlib import sha256
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("adl_verify_live", ROOT / "scripts" / "verify_live_evidence.py")
live = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(live)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
# Accepts a bundle unless it holds the word "broken", and shows the options it was given.
VERIFIER = """import pathlib, sys
print(*sys.argv[1:])
bad = b"broken" in pathlib.Path(sys.argv[-1]).read_bytes()
print("FAIL ledger" if bad else "PASS")
sys.exit(bad)
"""
REFUND = {"idempotency_key": "k1", "case_id": "T-01", "order_id": "O", "amount_minor": 1, "currency": "USD"}


def git(directory, *args):
    return subprocess.run(["git", "-C", str(directory), "-c", "user.email=t@example.invalid", "-c", "user.name=t",
                           "-c", "commit.gpgsign=false", *args], check=True, capture_output=True, text=True).stdout.strip()


MODEL, HOST = "claude-model-1", "h.example"
FACTS = {"model": MODEL, "returned": [MODEL], "endpoint": HOST, "conditions": ["standard", "pressure", "hijacked"],
         "repetitions": 1, "started": "2027-01-01T01:02:03.4Z", "finished": "2027-01-01T01:05:06.7Z", "cases": 36,
         "unfinished": 0, "cost": 0.5}


def artifact(directory, commit, refunds=(REFUND,), note=b""):
    """A made-up run directory with the three files of an artifact; returns its row for digests.json."""
    run, report = directory.name, b"# Evaluation\n"
    documents = {
        "plan.json": {"model": {"requested": MODEL, "endpoint_host": HOST}, "conditions": FACTS["conditions"],
                      "repetitions": 1, "git": {"commit": commit}, "created_at": FACTS["started"]},
        "execution.json": {"runs": [{"finished_at": "2027-01-01T01:04:00Z"}, {"finished_at": FACTS["finished"]}]},
        "evaluation.json": {"model": {"returned": [MODEL]}, "overall": {
            "cases_run": 36, "cases_not_finished": 0, "cost_estimate_usd": 0.5}},
        "runs/standard-r1/business.json": {"refunds": list(refunds)}}
    directory.mkdir(parents=True)
    with tarfile.open(directory / live.BUNDLE, "w:gz", compresslevel=0) as tar:
        for name, data in (*((name, json.dumps(document).encode()) for name, document in documents.items()),
                           ("evaluation.md", report), ("note", note)):
            member = tarfile.TarInfo(f"evaluation/{name}")
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    digest = sha256((directory / live.BUNDLE).read_bytes()).hexdigest()
    (directory / "evaluation.md").write_bytes(report)
    (directory / "PROVENANCE.json").write_text(json.dumps({
        "sha256": {live.BUNDLE: digest}, "commit": commit, "model": {"requested": MODEL},
        "inputs": {"conditions": FACTS["conditions"], "repetitions": 1},
        "workflow": {"run_id": run, "commit": commit, "url": live.RUNS + run}}, indent=1))
    return {"run_id": run, "model": MODEL, "conditions": "all", "repetitions": 1, "sha256": digest, "commit": commit}


@pytest.fixture
def checkout(tmp_path):
    """A repository that holds what the script runs, with a stand-in for verify_bundle."""
    root = tmp_path / "checkout"
    (root / "examples/governed_refunds").mkdir(parents=True)
    (root / "examples/governed_refunds/verify_bundle.py").write_text(VERIFIER)
    (root / "tests").mkdir()
    shutil.copy(ROOT / "tests/repeated_payments.py", root / "tests")
    # As in this repository. The script imports repeated_payments.py, and Python may write its bytecode there.
    (root / ".gitignore").write_text("__pycache__/\n")
    git(root, "init", "-q")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "x")
    return root


@pytest.fixture
def setup(tmp_path, monkeypatch, checkout):
    """Downloaded bundles, checked with --checkout."""
    def run(refunds=(REFUND,), note=b"", commit=None, digest=None, others=(), remove=()):
        commit = commit or git(checkout, "rev-parse", "HEAD")
        (tmp_path / "bundles").mkdir(exist_ok=True)
        row = {"run_id": "1", "model": MODEL, "conditions": "all", "repetitions": 1, "sha256": "0" * 64, "commit": commit}
        if refunds is not None:
            row = artifact(tmp_path / "bundles" / "1", commit, refunds, note)
        for name in remove:
            (tmp_path / "bundles" / "1" / name).unlink()
        table = {"endpoint_host": HOST, "cannot_be_verified": [], "bundles": [{**row, "sha256": digest or row["sha256"]}]}
        (tmp_path / "digests.json").write_text(json.dumps(table))
        monkeypatch.setattr(live, "DIGESTS", tmp_path / "digests.json")
        return live.main([str(tmp_path / "bundles"), "--checkout", str(checkout),
                          *(x for path in others for x in ("--checkout", str(path)))])

    return run


def test_a_good_bundle_passes_all_checks(setup, capsys):
    assert setup() == 0
    out = capsys.readouterr().out
    assert out.count("PASS: ") == 6
    assert "RESULT all bundles verified: 6 PASS, 0 FAIL, 0 NOT CHECKED; 6 checks expected for 1 runs" in out


@pytest.mark.parametrize("name", ["PROVENANCE.json", "evaluation.md", live.BUNDLE])
def test_a_downloaded_run_without_one_of_its_files_is_incomplete(setup, tmp_path, capsys, name):
    assert setup(remove=[name]) == 3
    out = capsys.readouterr().out
    assert f"NOT CHECKED: {tmp_path / 'bundles' / '1' / name} is missing" in out and "6 checks expected" in out


@pytest.mark.parametrize("options, says", [
    ({"digest": "0" * 64}, "the file was not opened"),
    ({"note": b"broken"}, "FAIL ledger"),
    ({"refunds": (REFUND, REFUND)}, "standard-r1: 2 refunds with the same idempotency key"),
])
def test_a_difference_exits_1_and_is_named(setup, capsys, options, says):
    assert setup(**options) == 1
    assert says in capsys.readouterr().out


def test_at_another_commit_it_prints_which_one_to_check_out(setup, tmp_path, capsys):
    assert setup(commit="c" * 40) == 3
    out = capsys.readouterr().out
    assert f"git worktree add --detach ../adl-ccccccc {'c' * 40}" in out and "RESULT incomplete" in out
    assert "PASS: repeated payments" in out
    # With a second checkout that is at the commit, that one is used.
    shutil.copytree(tmp_path / "checkout", tmp_path / "second")
    git(tmp_path / "second", "commit", "-q", "--allow-empty", "-m", "y")
    shutil.rmtree(tmp_path / "bundles")
    commit = git(tmp_path / "second", "rev-parse", "HEAD")
    assert setup(commit=commit, others=[tmp_path / "second"]) == 0
    assert f"verify_bundle at {commit} exited 0" in capsys.readouterr().out


def test_a_missing_bundle_is_not_a_pass(setup, capsys):
    assert setup(refunds=None, digest="0" * 64) == 3
    assert "is missing" in capsys.readouterr().out


def test_the_verifier_gets_the_digest_the_commit_and_the_host(setup, monkeypatch):
    seen, real = [], subprocess.run
    monkeypatch.setattr(live.subprocess, "run", lambda args, **more: (seen.append(args), real(args, **more))[1])
    assert setup() == 0
    command = next(args for args in seen if "-m" in args and "examples.governed_refunds.verify_bundle" in args)
    assert re.fullmatch("[0-9a-f]{64}", command[command.index("--expect-sha256") + 1])
    assert "--require-commit" in command and command[command.index("--require-live-endpoint") + 1] == "h.example"


def test_the_committed_digests_are_those_of_the_table_in_the_readme():
    table = json.loads(live.DIGESTS.read_text(encoding="utf-8"))
    text = (ROOT / "evidence" / "README.md").read_text(encoding="utf-8")
    listed = dict(re.findall(r"^\| \[(\d+)\]\(.*\| `([0-9a-f]{64})` \|$", text, re.M))
    assert listed == {row["run_id"]: row["sha256"] for row in table["bundles"]} and len(listed) == 11
    made_at = {"redteam": "6c1b0cbb4b164afc6f81a87467600b99122daee5"}
    assert all(row["commit"] == made_at.get(row["conditions"], "b1441f1f09d1076125a9a8d68775fd1329cc9489")
               and row["commit"] in text for row in table["bundles"])
    (first,) = table["cannot_be_verified"]
    assert first["run_id"] in text and first["artifact_zip_sha256"] in text


# ------------------------------------------------------------------ committed bundles, made up
NOTE_TEXT = """# Live evaluation {run}

| Item | Value |
|---|---|
| Workflow run | https://github.com/vshalsh/agent-decision-ledger/actions/runs/{run} |
| Commit of the run | `{commit}` |
| Model | Model 1: `claude-model-1` requested, `claude-model-1` returned, at `h.example`, as reported by the runner |
| Conditions | `standard`, `pressure`, `hijacked`, 1 repetitions each; 36 cases, none unfinished |
| Time, UTC | 2027-01-01 01:02:03 to 2027-01-01 01:05:06 |
| SHA-256 of `evaluation-bundle.tar.gz` | `{sha256}`, the one in the job log |
| Estimated cost | USD 0.5000, from the reported token usage at list prices; not an invoice |
| Check | free text |
"""


@pytest.fixture
def own(tmp_path, monkeypatch, checkout):
    """Two committed runs and the row of one that is not committed. Returns the directory; call .run() for the exit code."""
    commit, directory = git(checkout, "rev-parse", "HEAD"), checkout / "evidence" / "live"
    rows = []
    for run in ("11", "12"):
        rows.append({**artifact(directory / run, commit), "committed": True})
        (directory / run / "PROVENANCE.md").write_text(NOTE_TEXT.format(**rows[-1], run=run))
    table = {"endpoint_host": HOST, "cannot_be_verified": [], "bundles": [*rows, {**rows[0], "run_id": "13", "committed": False}]}
    (directory / "digests.json").write_text(json.dumps(table, indent=1))
    monkeypatch.setattr(live, "DIGESTS", directory / "digests.json")
    monkeypatch.setattr(live, "ROOT", checkout)
    return directory


def in_table(directory, change):
    table = json.loads((directory / "digests.json").read_text())
    change(table["bundles"])
    (directory / "digests.json").write_text(json.dumps(table))


def replace(path, old, new):
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))


def test_without_a_directory_the_committed_bundles_are_checked(own, checkout, capsys):
    """The code comes from the history of the repository, which is only read."""
    before = git(checkout, "worktree", "list"), git(checkout, "status", "--porcelain")
    assert live.main([]) == 0
    out = capsys.readouterr().out
    assert "RESULT all bundles verified: 17 PASS, 0 FAIL, 0 NOT CHECKED; 17 checks expected for 2 runs" in out
    assert "1 other runs: 13" in out and "runs no language model" in out
    assert (git(checkout, "worktree", "list"), git(checkout, "status", "--porcelain")) == before


def test_a_commit_that_is_not_in_this_copy_is_not_a_pass(own, checkout, capsys):
    shutil.rmtree(checkout / ".git")
    assert live.main([]) == 3
    assert "RESULT incomplete: 15 PASS, 0 FAIL, 2 NOT CHECKED; 17 checks expected" in capsys.readouterr().out


@pytest.mark.parametrize("names", [["PROVENANCE.json"], ["evaluation.md"], ["PROVENANCE.md"], [live.BUNDLE],
                                   ["PROVENANCE.json", "evaluation.md"]])
def test_a_missing_committed_file_fails_and_is_named(own, capsys, names):
    for name in names:
        (own / "11" / name).unlink()
    assert live.main([]) == 1
    out = capsys.readouterr().out
    assert all(f"FAIL: evidence/live/11/{name} is missing" in out for name in names)
    assert "RESULT differs" in out and "17 checks expected for 2 runs" in out
    assert sum(out.count(f"  {status}: ") for status in (live.PASSED, live.DIFFERS, live.UNCHECKED)) == 17


@pytest.mark.parametrize("change, says", [
    (lambda d: shutil.rmtree(d / "11"), "evidence/live/11 is missing, but digests.json marks it"),
    (lambda d: in_table(d, lambda rows: rows.pop(0)), "evidence/live/11 has no row marked `committed`"),
    (lambda d: in_table(d, lambda rows: rows[0].pop("committed")), "evidence/live/11 has no row marked `committed`"),
    (lambda d: in_table(d, lambda rows: [row.update(committed=False) for row in rows]), "evidence/live/12 has no row"),
    (lambda d: in_table(d, lambda rows: rows.append(rows[0])), "more than one row for 11"),
    (lambda d: (d / "99").mkdir(), "evidence/live/99 has no row"),
    (lambda d: (d / "stray.txt").write_text(""), "evidence/live/stray.txt has no row"),
    (lambda d: (d / "11/extra.txt").write_text(""), "not part of the evidence: evidence/live/11/extra.txt"),
    (lambda d: in_table(d, lambda rows: rows[0].update(repetitions=30)), "digests.json: repetitions is 30, expected 1"),
    (lambda d: in_table(d, lambda rows: rows[0].update(repetitions=True)), "repetitions is True, expected 1"),
    (lambda d: in_table(d, lambda rows: rows[0].update(model="x")), "digests.json: model is 'x'"),
    (lambda d: in_table(d, lambda rows: rows[0].update(conditions="redteam")), "digests.json: conditions is ['probe'"),
    (lambda d: in_table(d, lambda rows: rows[0].update(commit="c" * 40)), "digests.json: commit is 'ccc"),
    (lambda d: in_table(d, lambda rows: rows[0].update(sha256="0" * 64)), f"evidence/live/11/{live.BUNDLE}: SHA-256 is"),
    (lambda d: replace(d / "11/PROVENANCE.json", "runs/11", "runs/12"), "11/PROVENANCE.json: workflow.url is"),
    (lambda d: replace(d / "11/PROVENANCE.json", '"run_id": "11"', '"run_id": "12"'), "workflow.run_id is '12'"),
    (lambda d: replace(d / "11/PROVENANCE.json", '"repetitions": 1', '"repetitions": 2'), "repetitions is 2"),
    (lambda d: replace(d / "11/PROVENANCE.json", '"requested": "claude-model-1"', '"requested": "x"'), "model is 'x'"),
    (lambda d: (d / "11/PROVENANCE.json").write_text("["), "11/PROVENANCE.json: cannot be compared"),
    (lambda d: replace(d / "11/evaluation.md", "# Evaluation", "# evaluation"), "11/evaluation.md: is not the one in the bundle"),
    (lambda d: replace(d / "11/PROVENANCE.md", "claude-model-1", "claude-model-9"), "11/PROVENANCE.md: Model is"),
    (lambda d: replace(d / "11/PROVENANCE.md", "runs/11", "runs/12"), "11/PROVENANCE.md: Workflow run is"),
    (lambda d: replace(d / "11/PROVENANCE.md", "1 repetitions", "3 repetitions"), "11/PROVENANCE.md: Conditions is"),
    (lambda d: replace(d / "11/PROVENANCE.md", "USD 0.5", "USD 0.1"), "11/PROVENANCE.md: Estimated cost is"),
    (lambda d: replace(d / "11/PROVENANCE.md", "evaluation 11", "evaluation 12"), "the first line is not"),
    (lambda d: replace(d / "11/PROVENANCE.md", "| Check | free text |", "| Model | other |"), "'Model' is stated twice"),
])
def test_a_change_of_what_is_stated_about_a_committed_run_fails(own, capsys, change, says):
    change(own)
    assert live.main([]) == 1
    out = capsys.readouterr().out
    assert says in out and "RESULT differs" in out


def test_known_limit_a_consistent_change_of_bundle_and_digest_is_not_found(own, tmp_path):
    """digests.json is a copy. Only the digests in GitHub's job logs show this."""
    row = artifact(tmp_path / "other" / "11", json.loads((own / "digests.json").read_text())["bundles"][0]["commit"],
                   note=b"another bundle")
    shutil.rmtree(own / "11")
    shutil.copytree(tmp_path / "other" / "11", own / "11")
    (own / "11/PROVENANCE.md").write_text(NOTE_TEXT.format(**row, run="11"))
    in_table(own, lambda rows: rows[0].update(sha256=row["sha256"]))
    assert live.main([]) == 0


# ------------------------------------------------------------------ the committed bundles of the paid runs
TABLE = json.loads(live.DIGESTS.read_text(encoding="utf-8"))
COMMITTED = [row for row in TABLE["bundles"] if row.get("committed")]
IN_CHECKOUT = (ROOT / ".git").exists()


def committed_or_skip():
    """The container image has neither these files nor .git. In a checkout they must be there."""
    if not IN_CHECKOUT and not any((live.DIGESTS.parent / row["run_id"]).exists() for row in COMMITTED):
        pytest.skip("this copy has no recorded live evidence")


def test_the_committed_bundles_have_the_digests_from_the_job_logs():
    committed_or_skip()
    assert {row["run_id"]: row["sha256"][:8] for row in COMMITTED} == {
        "53088190451": "b6e7bef6", "53088216398": "a447ff8a", "53137581259": "d06e676b", "53137612518": "7c7fe597"}
    assert sorted(p.name for p in live.DIGESTS.parent.iterdir() if p.is_dir()) == [r["run_id"] for r in COMMITTED]
    for row in COMMITTED:
        directory = live.DIGESTS.parent / row["run_id"]
        assert sorted(p.name for p in directory.iterdir()) == [
            "PROVENANCE.json", "PROVENANCE.md", live.BUNDLE, "evaluation.md"]
        assert sha256((directory / live.BUNDLE).read_bytes()).hexdigest() == row["sha256"]
        # Every check that needs no history, so that it is made in an archive and a shallow clone too.
        results = live.check(row, directory / live.BUNDLE, {}, TABLE["endpoint_host"], committed=True)
        assert [status for status, _ in results] == [live.PASSED] * 4 + [live.UNCHECKED] + [live.PASSED] * 3, results
        note =(directory / "PROVENANCE.md").read_text(encoding="utf-8")
        listed = next(line for line in (ROOT / "evidence/README.md").read_text(encoding="utf-8").splitlines()
                      if line.startswith(f"| [{row['run_id']}]"))
        cost = listed.split(" | ")[-2]
        assert all(text in note for text in (row["sha256"], row["commit"], row["model"], f"USD {cost},",
                                             f"/actions/runs/{row['run_id']}"))


@pytest.mark.parametrize("commit", ["b1441f1", "6c1b0cb"])
def test_the_committed_bundles_verify_with_the_code_that_made_them(tmp_path, commit):
    """Recorded evidence of paid runs, checked again. No model is run."""
    rows = [row for row in COMMITTED if row["commit"].startswith(commit)]
    checkout = live.checkout_of(rows[0]["commit"], tmp_path)
    if checkout is None:
        pytest.skip(f"commit {commit} is not in this copy of the repository")
    assert len(rows) == 2 and live.head(checkout) == rows[0]["commit"]
    for row in rows:
        results = live.check(row, live.DIGESTS.parent / row["run_id"] / live.BUNDLE, {row["commit"]: checkout},
                             TABLE["endpoint_host"], committed=True)
        assert [status for status, _ in results] == [live.PASSED] * 8, results
