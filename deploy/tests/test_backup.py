"""Failure tests for local backups without Docker or external network access."""

import datetime as dt
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("backup", Path(__file__).parents[1] / "backup.py")
backup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backup)


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)

    def snapshot(self, day=1):
        timestamp = dt.datetime(2026, 12, day, tzinfo=backup.UTC)
        directory = self.directory / timestamp.strftime("backup-%Y%m%dT%H%M%S%fZ")
        directory.mkdir()
        dump = directory / "database.dump"
        dump.write_bytes(b"nonempty test archive")
        manifest = {
            "format_version": 1,
            "filename": "database.dump",
            "created_at": timestamp.isoformat(),
            "size_bytes": dump.stat().st_size,
            "sha256": backup.sha256(dump),
        }
        (directory / "manifest.json").write_text(json.dumps(manifest))
        return directory

    def args(self):
        return SimpleNamespace(
            backup_directory=str(self.directory),
            project_directory=".",
            env_file=None,
            project="test",
            min_free_bytes=0,
            max_total_bytes=512 * 1024**2,
            keep=3,
        )

    def test_checksum_rejects_corruption_and_unsafe_filename(self):
        directory = self.snapshot()
        backup.verify_backup(directory)
        (directory / "database.dump").write_bytes(b"corrupt")
        with self.assertRaises(backup.BackupError):
            backup.verify_backup(directory)
        manifest = json.loads((directory / "manifest.json").read_text())
        manifest["filename"] = "../../outside.dump"
        (directory / "manifest.json").write_text(json.dumps(manifest))
        with self.assertRaises(backup.BackupError):
            backup.verify_backup(directory)

    def test_retention_keeps_seven_valid_and_preserves_damaged_copy(self):
        snapshots = [self.snapshot(day) for day in range(1, 10)]
        (snapshots[0] / "database.dump").write_bytes(b"damaged")
        backup.retain(self.directory, 7)
        self.assertTrue(snapshots[0].exists())
        self.assertFalse(snapshots[1].exists())
        self.assertEqual(len(backup.valid_backups(self.directory)), 7)

    def test_failed_dump_preserves_last_good_copy_and_publishes_nothing(self):
        directory = self.snapshot()
        with patch.object(
            backup, "run", side_effect=backup.BackupError("injected disk/dump error")
        ):
            with self.assertRaises(backup.BackupError):
                backup.create(self.args())
        backup.verify_backup(directory)
        self.assertEqual(len(backup.valid_backups(self.directory)), 1)
        self.assertEqual(list(self.directory.glob(".incomplete-*")), [])

    def test_success_publishes_pair_atomically_and_sets_private_permissions(self):
        def fake_run(command, **kwargs):
            if kwargs["phase"] == "pg_dump":
                kwargs["stdout"].write(b"test custom archive")
            if kwargs["phase"] == "schema metadata":
                return b"initial\n"
            return b""

        with patch.object(backup, "run", side_effect=fake_run):
            backup.create(self.args())
        snapshots = backup.valid_backups(self.directory)
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshots[0][2]["schema_versions"], ["initial"])
        self.assertEqual(self.directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual(list(self.directory.glob(".incomplete-*")), [])

    def test_stale_backup_check_fails(self):
        self.snapshot()
        args = self.args()
        args.max_age_hours = 1
        with self.assertRaises(backup.BackupError):
            backup.check(args)

    def test_corrupt_latest_is_alerted_even_when_previous_copy_is_fresh(self):
        self.snapshot(1)
        newest = self.snapshot(2)
        (newest / "database.dump").write_bytes(b"corrupt")
        args = self.args()
        args.max_age_hours = 100000
        with self.assertRaises(backup.BackupError):
            backup.check(args)

    def test_disk_threshold_failure_does_not_remove_existing_backup(self):
        directory = self.snapshot()
        args = self.args()
        args.min_free_bytes = 10**30
        with patch.object(backup, "run") as command:
            with self.assertRaises(backup.BackupError):
                backup.create(args)
        command.assert_not_called()
        backup.verify_backup(directory)

    def test_symlink_backup_rejected(self):
        directory = self.snapshot()
        link = self.directory / "symlink"
        link.symlink_to(directory, target_is_directory=True)
        with self.assertRaises(backup.BackupError):
            backup.verify_backup(link)

    def test_retention_limits_both_count_and_bytes_including_manifests(self):
        snapshots = [self.snapshot(day) for day in range(1, 5)]
        size = sum(path.stat().st_size for path in snapshots[-1].iterdir())
        backup.retain(self.directory, 3, max_total_bytes=size * 2)
        self.assertEqual(len(backup.valid_backups(self.directory)), 2)
        self.assertTrue(snapshots[-1].exists())
        self.assertLessEqual(backup.directory_bytes(self.directory), size * 2)

    def test_corruption_that_prevents_budget_does_not_destroy_good_copy(self):
        damaged = self.snapshot(1)
        newest = self.snapshot(2)
        (damaged / "database.dump").write_bytes(b"corrupt" * 1000)
        with self.assertRaises(backup.BackupError):
            backup.retain(self.directory, 3, max_total_bytes=1000)
        backup.verify_backup(newest)
        self.assertTrue(damaged.exists())

    def test_create_rejects_oversized_new_copy_and_preserves_previous(self):
        previous = self.snapshot()
        args = self.args()
        args.max_total_bytes = 1000

        def fake_run(command, **kwargs):
            if kwargs["phase"] == "pg_dump":
                kwargs["stdout"].write(b"x" * 1001)
            return b""

        with patch.object(backup, "run", side_effect=fake_run):
            with self.assertRaises(backup.BackupError):
                backup.create(args)
        backup.verify_backup(previous)
        self.assertEqual(len(backup.valid_backups(self.directory)), 1)
        self.assertEqual(list(self.directory.glob(".incomplete-*")), [])

    def test_corrupted_existing_copy_blocks_new_writes_and_is_reported(self):
        self.snapshot(2)
        corrupted = self.snapshot(1)
        (corrupted / "database.dump").write_bytes(b"corrupt")
        with patch.object(backup, "run") as command:
            with self.assertRaises(backup.BackupError):
                backup.create(self.args())
        command.assert_not_called()
        args = self.args()
        args.max_age_hours = 100000
        with self.assertRaises(backup.BackupError):
            backup.check(args)
        self.assertTrue(corrupted.exists())

    def test_dump_stream_is_stopped_at_budget(self):
        output = self.directory / "limited.dump"
        with output.open("wb") as stream:
            with self.assertRaises(backup.BackupError):
                backup.run(
                    [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'x' * 1000000)"],
                    phase="pg_dump",
                    stdout=stream,
                    max_stdout_bytes=1024,
                )
        self.assertLessEqual(output.stat().st_size, 1024)

    def test_check_reports_directory_size_over_budget(self):
        self.snapshot()
        (self.directory / "unknown-file").write_bytes(b"x" * 1001)
        args = self.args()
        args.max_age_hours = 100000
        args.max_total_bytes = 1000
        with self.assertRaises(backup.BackupError):
            backup.check(args)


if __name__ == "__main__":
    unittest.main()
