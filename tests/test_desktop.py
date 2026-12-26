import tempfile
import unittest
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QUrl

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

    def test_multiple_drops_route_to_bulk_even_from_inspector(self) -> None:
        desktop = Desktop(Path("unused"), lambda: False)
        routes = []
        desktop.routed.connect(lambda mode, urls: routes.append((mode, len(urls))))
        apk = QUrl.fromLocalFile("/game.apk")
        desktop.drop([apk], 3)
        desktop.drop([apk, QUrl.fromLocalFile("/other.apk")], 3)
        desktop.drop([QUrl("https://example.com/game.apk")], 0)
        self.assertEqual(routes, [("inspect", 1), ("bulk", 2)])
