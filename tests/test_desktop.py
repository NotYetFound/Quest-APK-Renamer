import tempfile
import unittest
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QUrl

from quest_renamer.infrastructure.app_paths import workspace_identity, workspace_record
from quest_renamer.presentation.desktop import Desktop


class DesktopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def test_clear_preserves_active_workspaces_keys_and_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            stale = cache / "imports/qapkr-zip-abc12345"
            stale.mkdir(parents=True)
            (stale / "game.apk").write_bytes(b"apk")
            protected = [
                cache / "device-identities/key",
                cache / "pending-signing/key",
                cache / "build/apktool-framework",
                cache / "build/recovery",
            ]
            for path in protected:
                path.mkdir(parents=True)
            desktop = Desktop(cache, lambda: False)
            live = cache / "imports/qapkr-zip-abc12346"
            live.mkdir()
            desktop._work(False)
            self.assertTrue(desktop.available)
            desktop._work(True)
            self.assertFalse(stale.exists())
            self.assertTrue(all(path.exists() for path in [live, *protected]))

    def test_clear_covers_builds_in_the_shared_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache, shared = Path(tmp) / "cache", Path(tmp) / "shared"
            cache.mkdir()
            stale = shared / "quest-renamer-build-abc12345"
            private = shared / "quest-renamer-build-abc12346"
            other = shared / "Other App"
            for folder in (stale, private, other):
                folder.mkdir(parents=True)
                (folder / "data").write_bytes(b"x" * 1024**2)
            (cache / "build").mkdir()
            record = workspace_record(cache / "build", stale)
            record.write_text(workspace_identity(stale), encoding="ascii")
            desktop = Desktop(cache, lambda: False, shared)
            desktop._work(False)
            self.assertTrue(desktop.available)
            self.assertIn("Reclaimable: 1.0 MB", desktop.status)
            desktop._work(True)
            self.assertFalse(record.exists())
            self.assertFalse(stale.exists())
            self.assertTrue(private.exists() and other.exists())

    def test_clear_covers_builds_in_the_normal_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            stale = cache / "build/quest-renamer-build-abc12345"
            stale.mkdir(parents=True)
            (stale / "data").write_bytes(b"x" * 1024**2)
            # The app always passes its build folder. Usually it is the one in the cache.
            desktop = Desktop(cache, lambda: False, cache / "build")
            desktop._work(False)
            self.assertIn("Reclaimable: 1.0 MB", desktop.status)
            desktop._work(True)
            self.assertFalse(stale.exists())

    def test_multiple_drops_route_to_bulk_even_from_inspector(self) -> None:
        desktop = Desktop(Path("unused"), lambda: False)
        routes = []
        desktop.routed.connect(lambda mode, urls: routes.append((mode, len(urls))))
        apk = QUrl.fromLocalFile("/game.apk")
        desktop.drop([apk], 3)
        desktop.drop([apk, QUrl.fromLocalFile("/other.apk")], 3)
        desktop.drop([QUrl("https://example.com/game.apk")], 0)
        self.assertEqual(routes, [("inspect", 1), ("bulk", 2)])
