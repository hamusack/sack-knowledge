import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from meeting_intake import Config, GIB, Intake, verify_files

EXAMPLE = Path(__file__).resolve().parents[2] / "contract" / "manifest.example.json"
MANIFEST = json.loads(EXAMPLE.read_text(encoding="utf-8"))
ID = MANIFEST["session_id"]
FILE = "mic-000.flac"


class IntakeTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.config = Config(*(root / name for name in ("intake", "store", "receipts", "tombstones")))
        self.free = 51 * GIB
        self.intake = Intake(self.config, lambda _: self.free)
        self.source = self.config.intake / ID
        self.stored = self.config.store / ID
        self.state = self.stored / "state.json"
        self.receipt = self.intake.receipt_path(ID)

    def deliver(self, payload=b"abc", *, manifest=None):
        self.source.mkdir(exist_ok=True)
        (self.source / FILE).write_bytes(payload)
        if manifest is None:
            manifest = copy.deepcopy(MANIFEST)
            manifest["tracks"][0]["files"][0]["bytes"] = len(payload)
            manifest["tracks"][0]["files"][0]["sha256"] = hashlib.sha256(payload).hexdigest()
        (self.source / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    def reject(self, reason):
        with self.assertLogs("meeting_intake", level="WARNING") as logs:
            self.intake.scan()
        self.assertIn(reason, logs.output[0])
        self.assertTrue(self.source.exists())
        self.assertFalse(self.stored.exists())
        self.assertFalse(self.receipt.exists())

    def test_incomplete_then_new_then_duplicate(self):
        self.source.mkdir()
        (self.source / FILE).write_bytes(b"abc")
        self.intake.scan()
        self.assertTrue(self.source.exists())
        self.assertFalse(self.receipt.exists())
        self.deliver(manifest=MANIFEST)
        self.intake.scan()
        self.assertFalse(self.source.exists())
        self.assertEqual((self.stored / FILE).read_bytes(), b"abc")
        ack = json.loads(self.receipt.read_text())
        example = json.loads(EXAMPLE.with_name("ack.example.json").read_text())
        example["received_at"] = ack["received_at"]
        self.assertEqual(ack, example)
        self.intake.run_stages(ID, [("later", lambda _: None)])
        state = self.state.read_bytes()
        self.deliver()
        self.intake.scan()
        self.assertTrue(self.source.exists())
        self.assertEqual(self.state.read_bytes(), state)
        self.assertEqual(json.loads(self.receipt.read_text()), ack)

    def test_size_mismatch_then_resend(self):
        self.deliver(b"too long", manifest=MANIFEST)
        self.reject("size mismatch")
        self.deliver()
        self.intake.scan()
        self.assertTrue(self.receipt.exists())

    def test_hash_mismatch(self):
        self.deliver(b"xyz", manifest=MANIFEST)
        self.reject("sha256 mismatch")

    def test_missing_file(self):
        self.deliver()
        (self.source / FILE).unlink()
        self.reject("listed file is missing")

    def test_transfer_changes_after_hashing(self):
        self.deliver()

        def verify_then_replace(*args):
            verify_files(*args)
            self.deliver(b"xyz")

        with patch("meeting_intake.verify_files", side_effect=verify_then_replace):
            self.reject("session changed during verification")
        self.intake.scan()
        self.assertEqual((self.stored / FILE).read_bytes(), b"xyz")

    def test_conflict_does_not_overwrite(self):
        self.deliver()
        self.intake.scan()
        state, receipt = self.state.read_bytes(), self.receipt.read_bytes()
        self.deliver(b"xyz")
        with self.assertLogs("meeting_intake", level="WARNING") as logs:
            self.intake.scan()
        self.assertIn("recording ID conflict", logs.output[0])
        self.assertEqual((self.stored / FILE).read_bytes(), b"abc")
        self.assertEqual(self.state.read_bytes(), state)
        self.assertEqual(self.receipt.read_bytes(), receipt)
        self.assertTrue(self.source.exists())

    def test_delete_and_tombstone(self):
        self.deliver()
        self.intake.scan()
        self.intake.delete(ID)
        tombstone = self.intake.tombstone_path(ID)
        self.assertEqual(set(json.loads(tombstone.read_text())), {"session_id", "deleted_at"})
        self.assertEqual(json.loads(tombstone.read_text())["session_id"], ID)
        self.intake.delete(ID)
        self.deliver()
        self.reject("recording was deleted")

    def test_resume_after_failed_stage(self):
        self.deliver()
        self.intake.scan()
        calls = []

        def stage(session):
            calls.append("second")
            output = session / "derived"
            if not output.exists():
                output.write_text("partial")
                raise RuntimeError("interrupted")
            output.write_text("complete")

        stages = [("first", lambda _: calls.append("first")), ("second", stage),
                  ("third", lambda _: calls.append("third"))]
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.intake.run_stages(ID, stages)
        self.assertEqual(json.loads(self.state.read_text())["last_completed_stage"], "first")
        resumed = Intake(self.config)
        resumed.run_stages(ID, stages)
        resumed.run_stages(ID, stages)
        self.assertEqual(calls, ["first", "second", "second", "third"])
        self.assertEqual(json.loads(self.state.read_text())["last_completed_stage"], "third")

    def test_recover_after_rename_before_state_and_receipt(self):
        self.deliver()
        with patch.object(Intake, "acknowledge", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.intake.scan()
        self.assertTrue(self.stored.exists())
        self.assertFalse(self.state.exists())
        self.free = 0
        self.intake.scan()
        self.assertTrue(self.state.exists())
        self.assertTrue(self.receipt.exists())

    def test_disk_levels(self):
        self.deliver()
        for free, level in [(20 * GIB - 1, "stop"), (20 * GIB, "warn"), (50 * GIB, "ok")]:
            with self.subTest(level=level):
                self.free = free
                status = self.intake.scan()
                self.assertEqual((status["free_bytes"], status["level"]), (free, level))
                self.assertEqual(json.loads((self.config.receipts / "status.json").read_text()), status)
                self.assertEqual(self.source.exists(), level == "stop")
                self.assertEqual(self.receipt.exists(), level != "stop")

    def test_path_escape(self):
        for value in ("../escape", "/absolute", "one/two", "one\\two", "..", "foo..bar"):
            for field in ("session_id", "name"):
                with self.subTest(value=value, field=field):
                    manifest = copy.deepcopy(MANIFEST)
                    target = manifest if field == "session_id" else manifest["tracks"][0]["files"][0]
                    target[field] = value
                    self.deliver(manifest=manifest)
                    self.reject("unsafe path component")
        with self.assertRaisesRegex(ValueError, "unsafe path"):
            self.intake.delete("../escape")

    def test_symlinks(self):
        self.deliver()
        outside = self.config.intake / "outside"
        outside.write_bytes(b"abc")
        (self.source / FILE).unlink()
        (self.source / FILE).symlink_to(outside)
        self.reject("linked entry")
        (self.source / FILE).unlink()
        (self.source / FILE).write_bytes(b"abc")
        (self.source / "manifest.json").rename(outside)
        (self.source / "manifest.json").symlink_to(outside)
        with self.assertLogs("meeting_intake", level="WARNING"):
            self.intake.scan()
        self.assertFalse(self.receipt.exists())
        moved = self.config.intake / "moved"
        self.source.rename(moved)
        self.source.symlink_to(moved, target_is_directory=True)
        self.reject("session directory is a symlink")

    def test_invalid_manifest(self):
        manifest = copy.deepcopy(MANIFEST)
        manifest["tracks"][0]["files"][0]["bytes"] = True
        self.deliver(manifest=manifest)
        self.reject("invalid or missing field: bytes")
