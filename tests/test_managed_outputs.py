import json
import tempfile
import unittest
from pathlib import Path

from quest_renamer.domain.models import BundleDraft
from quest_renamer.infrastructure.managed_outputs import (
    ManagedOutputError,
    inspect_managed_output,
    verify_build_inventory,
)


class ManagedOutputTests(unittest.TestCase):
    def test_legacy_manifest_requires_exact_report_extras(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            apk = root / "game.apk"
            apk.write_bytes(b"apk")
            package = "com.example.game"
            (root / package).mkdir()
            extra = root / package / "assets.bin"
            extra.write_bytes(b"data")
            (root / "release.manifest").write_text("#filelist\nf;./game.apk;3\n")
            report = {
                "application": {"name": "Quest APK Renamer", "version": "1.5.0"},
                "packages": {"output": package},
                "extra_files": [f"{package}/assets.bin"],
            }
            (root / "quest-renamer-report.json").write_text(json.dumps(report))
            bundle = BundleDraft(root, apk, package_name=package)
            self.assertIn("Older build", verify_build_inventory(bundle))
            (root / package / "unexpected").touch()
            with self.assertRaises(ManagedOutputError):
                verify_build_inventory(bundle)
            extra.unlink()
            with self.assertRaises(ManagedOutputError):
                verify_build_inventory(bundle)

    def _output(self, root: Path) -> Path:
        output = root / "Game — Development"
        output.mkdir()
        (output / "com.example.game.dev.apk").write_bytes(b"apk")
        (output / "quest-renamer-report.json").write_text(
            json.dumps(
                {
                    "application": {"name": "Quest APK Renamer", "version": "1.4.0"},
                    "packages": {
                        "source": "com.example.game",
                        "output": "com.example.game.dev",
                    },
                    "apk": {"name": "com.example.game.dev.apk", "size": 3},
                    "obbs": [],
                    "extra_files": [],
                }
            ),
            encoding="utf-8",
        )
        return output

    def test_install_cleanup_requires_matching_report_and_no_unrelated_entries(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = self._output(Path(temporary))
            apk = output / "com.example.game.dev.apk"
            installed = BundleDraft(output, apk, package_name=apk.stem)
            inspect_managed_output(output, installed=installed)
            (output / "notes.txt").touch()
            with self.assertRaisesRegex(ManagedOutputError, "notes.txt"):
                inspect_managed_output(output, installed=installed)
            (output / "quest-renamer-report.json").write_text("{}")
            with self.assertRaisesRegex(ManagedOutputError, "not created"):
                inspect_managed_output(output, installed=installed)

    def test_accepts_only_a_complete_app_created_output(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = self._output(Path(temporary))

            result = inspect_managed_output(output)

            self.assertEqual(result.package_name, "com.example.game.dev")
            self.assertEqual(result.apk_name, "com.example.game.dev.apk")
            self.assertEqual(result.file_count, 2)
            self.assertGreater(result.total_size, 3)

    def test_rejects_a_folder_without_the_app_report(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "random"
            output.mkdir()
            with self.assertRaisesRegex(ManagedOutputError, "build report"):
                inspect_managed_output(output)

    def test_rejects_report_that_names_a_missing_apk(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = self._output(Path(temporary))
            (output / "com.example.game.dev.apk").unlink()
            with self.assertRaisesRegex(ManagedOutputError, "APK"):
                inspect_managed_output(output)


if __name__ == "__main__":
    unittest.main()
