"""New renames keep their key on this computer only until the headset has it."""

import tempfile
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication
from test_quest_identity_store import MemoryAdbRunner

from quest_renamer.domain.installation import BundleInstallResult
from quest_renamer.domain.library import GameProfile, profile_id
from quest_renamer.domain.models import BundleDraft, DeviceSnapshot, InstalledQuestApp
from quest_renamer.infrastructure.library_store import GameLibraryStore
from quest_renamer.infrastructure.quest_identity_store import QuestIdentityStore
from quest_renamer.infrastructure.signing_identity import SIGNING_KEYS_IN_USE, PendingKeys
from quest_renamer.presentation.library_controller import LibraryController

SOURCE, TARGET = "com.example.game", "com.mr.example.game"
METADATA = '{"alias":"quest","password":"secret"}'


class PendingKeyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.application = QCoreApplication.instance() or QCoreApplication([])
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        (self.root / "adb").touch()
        self.quest = MemoryAdbRunner()
        self.identities = QuestIdentityStore(
            self.root / "device-identities", adb_path=self.root / "adb",
            runner=self.quest,  # type: ignore[arg-type]
        )
        self.pending = PendingKeys(self.root / "pending")
        self.folder = self.pending.folder(profile_id(SOURCE, TARGET))
        self.profile = self._key(self.folder / "quest-renamer.p12", "identity.json")

    def _key(self, keystore: Path, metadata: str, content: bytes = b"key") -> GameProfile:
        keystore.parent.mkdir(parents=True, exist_ok=True)
        keystore.write_bytes(content)
        keystore.with_name(metadata).write_text(METADATA, encoding="utf-8")
        return GameProfile.create(
            game_name="Game", original_package=SOURCE, target_package=TARGET,
            signing_keystore=str(keystore),
            signing_metadata=str(keystore.with_name(metadata)),
        )

    def _wait(self, done: Callable[[], bool]) -> None:
        deadline = time.monotonic() + 3
        while not done():
            self.application.processEvents()
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.005)

    def _settle(self) -> None:
        deadline = time.monotonic() + 0.15
        while time.monotonic() < deadline:
            self.application.processEvents()
            time.sleep(0.005)

    def _library(self) -> LibraryController:
        library = LibraryController(
            GameLibraryStore(self.root / "library.json"), signing_root=self.root / "signing",
            installed_apps=lambda _serial: (InstalledQuestApp(TARGET, "2"),),
            device_identities=self.identities, pending_keys=self.pending,
        )
        library.setDevice(DeviceSnapshot(True, "connected", "QUEST", "Quest 3"))
        self._wait(lambda: not library.isLoading)
        return library

    def test_key_is_removed_after_the_headset_copy_is_read_back(self) -> None:
        library = self._library()
        library._replace(self.profile)
        library._store_identity_on_quest(self.profile, "QUEST")
        self._wait(lambda: not self.folder.exists())
        self.assertEqual(list(self.pending.root.iterdir()), [])
        # The session can still update this game, or install it on another headset.
        saved = library.profile(self.profile.id)
        assert saved is not None
        self.assertTrue(saved.key_available and library.key_ready(saved.id))
        self.assertIn(self.identities.cache_root, Path(saved.signing_keystore).parents)
        library.setDevice(DeviceSnapshot(True, "connected", "OTHER", "Quest 2"))
        self._wait(lambda: not library.isLoading)
        other = library.profile_for_target(TARGET)
        self.assertTrue(other is not None and other.key_available)

    def test_key_saved_during_the_install_is_removed_too(self) -> None:
        library = self._library()
        library._replace(self.profile)
        self.identities.save("QUEST", self.profile)
        library._apply_identity_operation("confirmed", (self.profile, "QUEST"), "")
        self._wait(lambda: not self.folder.exists())

    def test_key_stays_when_the_headset_copy_is_missing_or_damaged(self) -> None:
        library = self._library()
        library._replace(self.profile)
        library._apply_identity_operation("confirmed", (self.profile, "QUEST"), "")
        self._settle()
        self.assertTrue(self.profile.key_available)
        self.identities.save("QUEST", self.profile)
        for path in self.quest.files:
            if path.endswith(".p12"):
                self.quest.files[path] = b"damaged"
        library._apply_identity_operation("confirmed", (self.profile, "QUEST"), "")
        self._settle()
        self.assertTrue(self.profile.key_available)

    def test_connecting_a_headset_cleans_up_only_the_keys_it_has(self) -> None:
        self.identities.save("QUEST", self.profile)
        waiting = self.pending.folder(profile_id("com.not.installed", "com.mr.not.installed"))
        self._key(waiting / "quest-renamer.p12", "identity.json", b"unsaved")
        self._library()
        self.assertFalse(self.folder.exists())
        self.assertTrue((waiting / "quest-renamer.p12").is_file())

    def test_a_different_key_for_the_same_rename_is_kept(self) -> None:
        self.identities.save("QUEST", self.profile)
        lineage = self.folder / "lineage-keys" / "signing-abc.p12"
        self._key(lineage, "signing-abc.json", b"newer build, not installed yet")
        self._library()
        self.assertTrue(self.profile.key_available and lineage.is_file())
        lineage.write_bytes(b"key")
        self._library()
        self.assertFalse(self.folder.exists())

    def test_a_key_is_never_removed_during_a_build(self) -> None:
        self.identities.save("QUEST", self.profile)
        with SIGNING_KEYS_IN_USE:
            self._library()
            self.assertTrue(self.profile.key_available)
        self._library()
        self.assertFalse(self.folder.exists())

    def test_a_locked_file_does_not_leave_the_key_behind(self) -> None:
        self.identities.save("QUEST", self.profile)
        with patch("quest_renamer.infrastructure.signing_identity.shutil.rmtree"):
            library = self._library()
        self.assertFalse(self.folder.exists())
        self.assertEqual(len(list(self.pending.root.iterdir())), 1)
        library.refresh()
        self._wait(lambda: not library.isLoading)
        self.assertEqual(list(self.pending.root.iterdir()), [])

    def test_a_full_disk_does_not_hide_the_library(self) -> None:
        self.identities.save("QUEST", self.profile)
        with patch.object(GameLibraryStore, "forget", side_effect=OSError("disk full")):
            library = self._library()
        self.assertEqual(library.count, 1)
        # Raises if the headset's keys are not considered loaded.
        library.install_profile(
            BundleDraft(self.root, self.root / "a.apk", package_name="com.other"), "QUEST"
        )

    def test_cached_keys_are_checked_before_they_are_offered(self) -> None:
        self.identities.save("QUEST", self.profile)
        self._library()
        (cached,) = self.identities.cached(TARGET)
        self.assertEqual(cached.original_package, SOURCE)
        self.assertTrue(cached.key_available)
        self.assertEqual(self.identities.cached("com.other.app"), ())
        self.assertEqual(self.identities.cached("../escape"), ())
        Path(cached.signing_keystore).write_bytes(b"damaged")
        self.assertEqual(self.identities.cached(TARGET), ())

    def test_library_shows_a_key_the_installer_took_from_the_cache(self) -> None:
        self.identities.save("QUEST", self.profile)
        self._library()
        (cached,) = self.identities.cached(TARGET)
        self.quest.files.clear()
        library = self._library()
        self.assertIsNone(library.profile_for_installed(TARGET))
        self.identities.save("QUEST", cached)  # What the installer does.
        library.record_install(
            BundleDraft(self.root, self.root / "a.apk", package_name=TARGET),
            BundleInstallResult(TARGET, self.root / "a.apk", (), True,
                                saved_identity=cached.id),
            "QUEST",
        )
        self._wait(lambda: not library.isLoading)
        saved = library.profile_for_installed(TARGET)
        self.assertTrue(saved is not None and saved.original_package == SOURCE)


if __name__ == "__main__":
    unittest.main()
