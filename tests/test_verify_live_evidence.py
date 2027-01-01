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


def archive(path, refunds, note=b""):
    path.parent.mkdir(parents=True)
    with tarfile.open(path, "w:gz", compresslevel=0) as tar:
        for name, data in (("top/runs/standard-r1/business.json", json.dumps({"refunds": refunds}).encode()),
                           ("top/note", note)):
            member = tarfile.TarInfo(name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))


@pytest.fixture
def setup(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    (checkout / "examples/governed_refunds").mkdir(parents=True)
    (checkout / "examples/governed_refunds/verify_bundle.py").write_text(VERIFIER)
    git(checkout, "init", "-q")
    git(checkout, "add", ".")
    git(checkout, "commit", "-q", "-m", "x")

    def run(refunds=(REFUND,), note=b"", commit=None, digest=None, others=()):
        bundle = tmp_path / "bundles" / "1" / live.BUNDLE
        if refunds is not None:
            archive(bundle, list(refunds), note)
            digest = digest or sha256(bundle.read_bytes()).hexdigest()
        table = {"endpoint_host": "h.example", "cannot_be_verified": [], "bundles": [
            {"run_id": "1", "model": "m", "conditions": "all", "repetitions": 1, "sha256": digest,
             "commit": commit or git(checkout, "rev-parse", "HEAD")}]}
        (tmp_path / "digests.json").write_text(json.dumps(table))
        monkeypatch.setattr(live, "DIGESTS", tmp_path / "digests.json")
        (tmp_path / "bundles").mkdir(exist_ok=True)
        return live.main([str(tmp_path / "bundles"), "--checkout", str(checkout),
                          *(x for path in others for x in ("--checkout", str(path)))])

    return run


def test_a_good_bundle_passes_all_three_checks(setup, capsys):
    assert setup() == 0
    out = capsys.readouterr().out
    assert out.count("PASS: ") == 3 and "RESULT all bundles verified" in out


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


# ------------------------------------------------------------------ the files beside a bundle
@pytest.fixture
def made_up(tmp_path):
    """A bundle with the two files that an artifact has beside it, and its row of digests.json."""
    directory, report = tmp_path / "1", b"# Evaluation\n\n**Checks hold: yes.**\n"
    directory.mkdir()
    with tarfile.open(directory / live.BUNDLE, "w:gz") as tar:
        member = tarfile.TarInfo("evaluation/evaluation.md")
        member.size = len(report)
        tar.addfile(member, io.BytesIO(report))
    row = {"run_id": "1", "commit": "c" * 40, "model": "model-a",
           "sha256": sha256((directory / live.BUNDLE).read_bytes()).hexdigest()}
    (directory / "evaluation.md").write_bytes(report)
    (directory / "PROVENANCE.json").write_text(json.dumps({
        "sha256": {live.BUNDLE: row["sha256"]}, "commit": row["commit"], "workflow": {"run_id": "1"},
        "model": {"requested": "model-a"}}))
    return row, directory / live.BUNDLE


@pytest.mark.parametrize("name, old, new", [
    ("evaluation.md", b"Checks hold: yes", b"Checks hold: Yes"),
    ("PROVENANCE.json", b'"run_id": "1"', b'"run_id": "2"'),
    ("PROVENANCE.json", b"model-a", b"model-b"),
    ("PROVENANCE.json", b"{", b"["),
])
def test_an_altered_file_beside_a_bundle_is_found(made_up, name, old, new):
    row, bundle = made_up
    assert [status for status, _ in live.files_beside(row, bundle)] == [live.PASSED]
    path = bundle.parent / name
    assert old in path.read_bytes()
    path.write_bytes(path.read_bytes().replace(old, new))
    (result,) = live.files_beside(row, bundle)
    assert result[0] == live.DIFFERS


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
        assert live.files_beside(row, directory / live.BUNDLE)[0][0] == live.PASSED
        note = (directory / "PROVENANCE.md").read_text(encoding="utf-8")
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
                             TABLE["endpoint_host"])
        assert [status for status, _ in results] == [live.PASSED] * 4, results


def test_without_a_directory_only_the_committed_bundles_are_checked(setup, tmp_path, monkeypatch, capsys):
    """The code comes from the history of the repository, and a commit that is not there is not a pass."""
    setup()
    capsys.readouterr()
    bundle = tmp_path / "bundles" / "1" / live.BUNDLE
    shutil.move(tmp_path / "bundles" / "1", tmp_path / "1")
    table = json.loads(live.DIGESTS.read_text())
    table["bundles"][0]["committed"] = True
    table["bundles"].append({**table["bundles"][0], "run_id": "2", "committed": False})
    live.DIGESTS.write_text(json.dumps(table))
    assert not bundle.exists()
    monkeypatch.setattr(live, "ROOT", tmp_path / "checkout")
    monkeypatch.setattr(live, "repeated_payments", lambda path: (1, 1, []))
    before = git(tmp_path / "checkout", "worktree", "list")
    assert live.main([]) == 0
    out = capsys.readouterr().out
    assert "RESULT all bundles verified" in out and "1 other runs: 2" in out and "runs no language model" in out
    assert git(tmp_path / "checkout", "worktree", "list") == before  # the repository was only read
    table["bundles"][0]["commit"] = "c" * 40
    live.DIGESTS.write_text(json.dumps(table))
    assert live.main([]) == 3
    assert "RESULT incomplete" in capsys.readouterr().out
