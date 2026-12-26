import tempfile
import unittest
from pathlib import Path

from quest_renamer.infrastructure.build_recovery import (
    clear_build_recovery,
    read_build_recovery,
    write_build_recovery,
)


class BuildRecoveryTests(unittest.TestCase):
    def test_multiple_builds_and_parked_source_survive_restart(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            record = root / "recovery.json"
            backup = root / "Source Backup"
            first, second = root / ".one.staging-a", root / ".two.staging-b"
            for path in (first, second):
                path.mkdir()
                write_build_recovery(record, staging=path, source=root, output=root / "out")
            write_build_recovery(
                record, staging=first, source=root, output=root / "out", backup=backup
            )
            backup.mkdir()
            self.assertEqual(read_build_recovery(record).backup, backup.resolve())
            clear_build_recovery(record, first)
            self.assertEqual(read_build_recovery(record).staging, second.resolve())
            clear_build_recovery(record, second)
            self.assertIsNone(read_build_recovery(record))
            self.assertTrue(backup.exists())

    def test_corrupt_record_does_not_prevent_startup(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            record = Path(temporary) / "recovery.json"
            record.write_bytes(b"\xff")
            self.assertIsNone(read_build_recovery(record))
            self.assertTrue(record.exists())

    def test_round_trip_accepts_only_a_sibling_staging_folder(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            output = root / "finished"
            staging = root / ".finished.staging-test"
            source.mkdir()
            staging.mkdir()
            record = root / "data" / "build-recovery.json"

            write_build_recovery(
                record,
                staging=staging,
                source=source,
                output=output,
            )

            recovered = read_build_recovery(record)
            self.assertIsNotNone(recovered)
            assert recovered is not None
            self.assertEqual(recovered.staging, staging.resolve())
            self.assertEqual(recovered.output, output.resolve())

    def test_stale_record_is_removed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            record = root / "build-recovery.json"
            staging = root / ".finished.staging-gone"
            write_build_recovery(
                record,
                staging=staging,
                source=root / "source",
                output=root / "finished",
            )

            self.assertIsNone(read_build_recovery(record))
            self.assertFalse(record.exists())

    def test_clear_does_not_remove_a_record_for_another_staging_folder(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staging = root / ".finished.staging-current"
            staging.mkdir()
            record = root / "build-recovery.json"
            write_build_recovery(
                record,
                staging=staging,
                source=root / "source",
                output=root / "finished",
            )

            clear_build_recovery(record, root / ".finished.staging-other")

            self.assertTrue(record.is_file())


if __name__ == "__main__":
    unittest.main()
