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
