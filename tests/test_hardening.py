"""Regression tests; runnable with stdlib unittest even without pytest."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from decision_ledger import Ledger, InvalidEntryError, LedgerCorruptError, verify_file
from decision_ledger.chain import canonical_json, compute_hash
from decision_ledger.checkpoint import (
    CheckpointError, check_checkpoint, create_checkpoint, read_checkpoint, read_key, write_checkpoint,
)
from decision_ledger.report import write_report, render_report


class HardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "ledger.jsonl"
        self.key = b"\x17" * 32  # deterministic test fixture, never a production key
        self.key_path = self.root / "key"
        self.key_path.write_bytes(self.key)
        self.key_path.chmod(0o600)
        self.cp_path = self.root / "checkpoint.json"

    def populate(self, n=3):
        with Ledger.open(self.path, fsync=False) as ledger:
            for i in range(n):
                ledger.record("observation", "agent:test", {"i": i})

    def checkpoint(self):
        cp = create_checkpoint(self.path, ledger_id="test-run", key=self.key)
        write_checkpoint(self.cp_path, cp)
        return cp

    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "decision_ledger", *map(str, args)],
                              capture_output=True, text=True)

    def verify_cli(self, *args):
        return self.cli("verify", self.path, "--checkpoint", self.cp_path,
                        "--ledger-id", "test-run", "--key-file", self.key_path,
                        "--format", "json", *args)

    def test_owner_only_new_ledger_and_report(self):
        old = os.umask(0o022)
        try:
            self.populate()
            report = self.root / "report.html"
            write_report(self.path, report)
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(report.stat().st_mode), 0o600)
            before = self.path.read_bytes()
            with self.assertRaises(OSError):
                write_report(self.path, self.path)
            self.assertEqual(self.path.read_bytes(), before)
        finally:
            os.umask(old)

    def test_invalid_clock_rejected_without_write(self):
        with Ledger.open(self.path, clock=lambda: "invalid") as writer:
            with self.assertRaises(InvalidEntryError):
                writer.record("decision", "agent:test", {})
        self.assertEqual(self.path.read_bytes(), b"")

    def test_verifier_rejects_invalid_fields_even_with_matching_hash(self):
        self.populate(1)
        original = json.loads(self.path.read_text())
        for changed in ({"ts": "2026-02-30T00:00:00Z"},
                        {"actor": "  "}, {"grounding": [{}]}):
            with self.subTest(changed=changed):
                obj = {**original, **changed}
                obj["hash"] = compute_hash(obj["prev_hash"], obj)
                self.path.write_text(canonical_json(obj) + "\n")
                result = verify_file(self.path)
                self.assertFalse(result.ok)
                self.assertEqual(result.first_break.seq, 1)
                self.assertEqual(result.first_break.reason, "malformed_line")

    def test_append_rejects_corrupted_interior_after_open(self):
        self.populate()
        with Ledger.open(self.path) as writer:
            before = self.path.read_bytes().replace(b'"i":0', b'"i":9')
            self.path.write_bytes(before)
            with self.assertRaises(LedgerCorruptError):
                writer.record("decision", "agent:test", {})
            self.assertEqual(self.path.read_bytes(), before)

    def test_append_rejects_clean_rollback_after_open(self):
        self.populate()
        with Ledger.open(self.path) as writer:
            lines = self.path.read_bytes().splitlines(keepends=True)
            before = b"".join(lines[:-1])
            self.path.write_bytes(before)
            with self.assertRaises(LedgerCorruptError):
                writer.record("decision", "agent:test", {})
            self.assertEqual(self.path.read_bytes(), before)

    def test_replaced_path_and_symlink_refused(self):
        self.populate()
        with Ledger.open(self.path) as writer:
            moved = self.root / "old"
            self.path.rename(moved)
            self.path.write_bytes(b"")
            before = moved.read_bytes()
            with self.assertRaises(LedgerCorruptError):
                writer.record("observation", "agent:test", {})
            self.assertEqual(moved.read_bytes(), before)
        link = self.root / "link"
        link.symlink_to(moved)
        with self.assertRaises(OSError):
            Ledger.open(link)

    def test_growing_checkpoint_authenticates_prefix(self):
        self.populate()
        cp = self.checkpoint()
        self.assertEqual(stat.S_IMODE(self.cp_path.stat().st_mode), 0o600)
        self.populate(2)
        result = verify_file(self.path, at_sequence=cp.entries)
        self.assertTrue(check_checkpoint(result, read_checkpoint(self.cp_path, ledger_id="test-run", key=self.key))["ok"])
        self.assertEqual(result.entries, 5)
        cli = self.verify_cli()
        self.assertEqual(cli.returncode, 0, cli.stdout + cli.stderr)
        self.assertTrue(json.loads(cli.stdout)["checks"][0]["ok"])
        with self.assertRaises(FileExistsError):
            write_checkpoint(self.cp_path, cp)

    def test_checkpoint_detects_rollback_and_recomputed_replacement(self):
        self.populate()
        self.checkpoint()
        original = self.path.read_bytes()
        self.path.write_bytes(b"".join(original.splitlines(keepends=True)[:-1]))
        self.assertTrue(verify_file(self.path).ok)
        self.assertEqual(self.verify_cli().returncode, 1)
        # Completely different but internally valid ledger, with the same count.
        self.path.unlink()
        with Ledger.open(self.path, fsync=False) as writer:
            for i in range(3):
                writer.record("observation", "agent:other", {"i": i})
        self.assertTrue(verify_file(self.path).ok)
        self.assertEqual(self.verify_cli().returncode, 1)

    def test_checkpoint_authentication_and_identity(self):
        self.populate()
        self.checkpoint()
        with self.assertRaises(CheckpointError):
            read_checkpoint(self.cp_path, ledger_id="other-id", key=self.key)
        with self.assertRaises(CheckpointError):
            read_checkpoint(self.cp_path, ledger_id="test-run", key=b"\x18" * 32)
        doc = json.loads(self.cp_path.read_text())
        doc["entries"] += 1
        self.cp_path.write_text(canonical_json(doc) + "\n")
        outcome = self.verify_cli()
        self.assertEqual(outcome.returncode, 1)
        self.assertEqual(json.loads(outcome.stdout)["status"], "checkpoint_invalid")

    def test_checkpoint_creation_refuses_broken_ledger_and_unsafe_key(self):
        self.populate()
        self.path.write_bytes(self.path.read_bytes()[:-1])
        with self.assertRaises(CheckpointError):
            create_checkpoint(self.path, ledger_id="test-run", key=self.key)
        outcome = self.cli("checkpoint", self.path, "--ledger-id", "test-run",
                           "--key-file", self.key_path, "-o", self.cp_path)
        self.assertEqual(outcome.returncode, 1)
        self.assertFalse(self.cp_path.exists())
        self.key_path.chmod(0o644)
        with self.assertRaises(CheckpointError):
            read_key(self.key_path)

    def test_checkpoint_cli_create_and_required_args(self):
        self.populate()
        outcome = self.cli("checkpoint", self.path, "--ledger-id", "test-run",
                           "--key-file", self.key_path, "-o", self.cp_path)
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        self.assertEqual(self.verify_cli().returncode, 0)
        self.assertEqual(self.cli("verify", self.path, "--checkpoint", self.cp_path).returncode, 2)
        self.assertEqual(self.cli("checkpoint", self.path, "--ledger-id", "test-run",
                                  "--key-file", self.key_path, "-o", self.cp_path).returncode, 2)

    def test_concurrent_writers_preserve_single_chain(self):
        def worker(i):
            with Ledger.open(self.path, fsync=False) as writer:
                for j in range(15):
                    writer.record("tool_call", f"agent:{i}", {"j": j})
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(worker, range(4)))
        result = verify_file(self.path)
        self.assertTrue(result.ok)
        self.assertEqual(result.entries, 60)

    def test_report_uses_physical_line_for_reordered_events(self):
        self.populate()
        lines = self.path.read_bytes().splitlines(keepends=True)
        self.path.write_bytes(lines[0] + lines[2] + lines[1])
        report = render_report(self.path)
        self.assertIn('class="entry broken" data-seq="3"', report)
        self.assertIn('class="entry unverified" data-seq="2"', report)

    def test_original_golden_vector_preserved(self):
        result = verify_file(Path(__file__).parent / "fixtures" / "golden.jsonl")
        self.assertTrue(result.ok)
        self.assertEqual(result.head, "75c83750e330ed366013296cf935f608c517e4d3eedbb040d08dd87dc44df1d6")


if __name__ == "__main__":
    unittest.main()
