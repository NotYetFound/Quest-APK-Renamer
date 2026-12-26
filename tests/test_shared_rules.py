"""Rules the Dashboard and Bulk queue must agree on, and the cases that broke them."""

import tempfile
import time
import unittest
import zipfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication
from test_adb_installer import MemoryQuestRunner
from test_bulk_controller import SelectiveBuilder, SelectiveInstaller

from quest_renamer.domain.installation import (
    BundleInstallError,
    BundleInstallResult,
    describe_install_failure,
)
from quest_renamer.domain.library import GameProfile
from quest_renamer.domain.models import BuildRequest, BundleDraft, CheckState, DeviceSnapshot
from quest_renamer.domain.operations import CancellationToken, OperationCancelled
from quest_renamer.domain.signers import SignerIdentity
from quest_renamer.infrastructure.adb_installer import AdbApkInstaller
from quest_renamer.infrastructure.app_paths import AppPaths
from quest_renamer.infrastructure.library_store import GameLibraryStore
from quest_renamer.infrastructure.local_bundles import (
    BundleSelectionError,
    LocalBundleInspector,
)
from quest_renamer.infrastructure.settings_store import JsonSettingsStore
from quest_renamer.presentation.app_controller import AppController
from quest_renamer.presentation.bulk_controller import BulkController
from quest_renamer.presentation.library_controller import LibraryController
from quest_renamer.services.preflight import AutomaticPreflight
from quest_renamer.services.update_identity import UpdateIdentity, check_update_identity

GAME = "com.example.game"


def profile(original: str, target: str, **values: str) -> GameProfile:
    defaults = {"signing_keystore": "/keys/a.p12", "signing_metadata": "/keys/a.json"}
    return GameProfile.create(
        game_name="Game", original_package=original, target_package=target,
        **{**defaults, **values},
    )


def source(package: str, version: str = "2", signer: str = "") -> BundleDraft:
    return BundleDraft(
        Path("/game"), Path("/game/game.apk"), package_name=package, version_code=version,
        signer_identity=SignerIdentity(signer, signer, signer) if signer else None,
    )


@dataclass
class FakeLibrary:
    profiles: tuple[GameProfile, ...] = ()
    unreadable: str = ""
    installed: str = ""
    healthy: bool = True
    identity_wait: str = ""
    asked: list[str] = field(default_factory=list)

    def identity_error(self, package_name: str) -> str:
        return self.unreadable

    def profiles_for_target(self, target_package: str) -> tuple[GameProfile, ...]:
        self.asked.append(target_package)
        return tuple(p for p in self.profiles if p.target_package == target_package)

    def installed_version(self, package_name: str) -> str:
        return self.installed

    def key_ready(self, profile_id_value: str) -> bool:
        return self.healthy


class UpdateIdentityTests(unittest.TestCase):
    @staticmethod
    def _check(library: FakeLibrary, draft: BundleDraft, target: str) -> UpdateIdentity:
        return check_update_identity(library, draft, target, signing=True)

    def test_only_the_owning_game_receives_the_saved_key(self) -> None:
        library = FakeLibrary((profile("com.a.game", "com.shared.id"),))
        owner = self._check(library, source("com.a.game"), "com.shared.id")
        self.assertEqual((owner.error, owner.keystore), ("", Path("/keys/a.p12")))
        other = self._check(library, source("com.b.game"), "com.shared.id")
        self.assertIn("different game", other.error)
        self.assertIsNone(other.keystore)
        fresh = self._check(library, source("com.b.game"), "com.new.id")
        self.assertEqual((fresh.error, fresh.profile), ("", None))

    def test_unusable_identities_explain_why(self) -> None:
        saved = profile("com.a.game", "com.a.gamea", source_signer_id="publisher")
        own = source("com.a.game")
        other = source("com.a.game", signer="else")
        cases = (
            (FakeLibrary((saved,), identity_wait="Checking"), own, True, "Checking"),
            (FakeLibrary((saved,), unreadable="damaged"), own, True, "Restore"),
            (FakeLibrary((saved,)), other, True, "Signer changed"),
            (FakeLibrary((saved,)), own, False, "Enable APK signing"),
            (FakeLibrary((saved,), healthy=False), own, True, "missing"),
            (FakeLibrary((replace(saved, signing_keystore=""),)), own, True, "no signing key"),
        )
        for library, draft, signing, expected in cases:
            with self.subTest(expected=expected):
                result = check_update_identity(library, draft, "com.a.gamea", signing=signing)
                self.assertIn(expected, result.error)

    def test_older_source_can_build_with_the_original_update_key(self) -> None:
        saved = profile("com.a.game", "com.a.gamea")
        result = self._check(FakeLibrary((saved,), installed="9"),
                             source("com.a.game"), saved.target_package)
        self.assertFalse(result.error)
        self.assertEqual(result.profile, saved)

    def test_headset_identity_outranks_a_local_build_with_the_same_id(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            library = LibraryController(
                GameLibraryStore(root / "library.json"), signing_root=root / "signing"
            )
            owner = profile("com.a.game", "com.shared.id")
            stray = profile("com.b.game", "com.shared.id")
            library._profiles = (owner, stray)
            library._refresh_profile_cache()
            self.assertEqual(library.profiles_for_target("com.shared.id"), (owner, stray))
            library._device_profiles = (owner,)
            self.assertEqual(library.profiles_for_target("com.shared.id"), (owner,))


class InstallFailureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.obb = Path("/game/main.1.com.example.game.obb")
        self.extra = Path("/game/com.example.game/level.dat")
        self.bundle = replace(source(GAME), obbs=(self.obb,), auxiliary_files=(self.extra,))

    def test_every_outcome_says_what_is_on_the_headset(self) -> None:
        cancelled = describe_install_failure(self.bundle, OperationCancelled("stop"))
        self.assertTrue(cancelled.cancelled)
        self.assertIsNone(cancelled.retry)

        removed = describe_install_failure(
            self.bundle, OperationCancelled("stop"), app_removed=True
        )
        self.assertFalse(removed.cancelled)
        self.assertIn("saves were removed", removed.message)
        self.assertEqual((removed.retry, removed.files_only), (self.bundle, False))

        push = describe_install_failure(
            self.bundle, BundleInstallError("cable", failed_obbs=(self.obb,))
        )
        self.assertEqual((push.apk_installed, push.retry), (False, self.bundle))

        refused = describe_install_failure(
            self.bundle, BundleInstallError("older", downgrade=True)
        )
        self.assertTrue(refused.downgrade)
        self.assertIsNone(refused.retry)

    def test_partial_installs_retry_only_what_is_pending(self) -> None:
        extras = describe_install_failure(self.bundle, BundleInstallError(
            "cable", apk_installed=True, failed_extra_files=(self.extra,)
        ))
        assert extras.retry is not None
        self.assertTrue(extras.files_only)
        self.assertEqual(extras.retry.obbs, ())
        self.assertEqual(extras.retry.auxiliary_files, (self.extra,))
        obbs = describe_install_failure(self.bundle, BundleInstallError(
            "cable", apk_installed=True, failed_obbs=(self.obb,)
        ))
        assert obbs.retry is not None
        self.assertEqual(obbs.retry.auxiliary_files, (self.extra,))
        for error in (OperationCancelled("stop"), RuntimeError("usb"), BundleInstallError("x")):
            with self.subTest(error=error):
                again = describe_install_failure(self.bundle, error, files_only=True)
                self.assertTrue(again.apk_installed and again.files_only)
                self.assertFalse(again.cancelled)
                self.assertEqual(again.retry, self.bundle)

    def test_file_retry_must_finish_the_key_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "quest_renamer.infrastructure.adb_installer.find_adb", return_value=Path("/adb")
        ):
            root = Path(temp)
            apk = root / "game.apk"
            apk.write_bytes(b"apk")
            obb = root / f"main.47.{GAME}.obb"
            obb.write_bytes(b"data")
            draft = BundleDraft(root, apk, (obb,), package_name=GAME, version_code="47")
            key = profile("com.original.game", GAME)
            guard = Mock()
            guard.prepare.return_value = (draft, key)
            guard.save.side_effect = OSError("unplugged")
            installer = AdbApkInstaller(runner=MemoryQuestRunner({}), guard=guard)
            with self.assertRaises(BundleInstallError) as raised:
                installer.install_bundle(draft, "QUEST", allow_existing=True)
            failure = describe_install_failure(draft, raised.exception)
            assert failure.retry and failure.files_only
            self.assertEqual(failure.retry.required_identity, key.id)
            with self.assertRaisesRegex(BundleInstallError, "could not be saved"):
                installer.retry_obbs(failure.retry, "QUEST")
            guard.prepare.return_value = (draft, None)
            with self.assertRaisesRegex(BundleInstallError, "original update key"):
                installer.retry_obbs(failure.retry, "QUEST")
            guard.prepare.return_value = (draft, key)
            guard.save.side_effect = None
            result = installer.retry_obbs(failure.retry, "QUEST")
            self.assertEqual(result.saved_identity, key.id)
            self.assertEqual(guard.save.call_count, 3)

    def test_apk_only_key_failure_offers_a_reinstall(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "game.apk").write_bytes(b"apk")
            bundle = BundleDraft(root, root / "game.apk", package_name=GAME, version_code="47")
            guard = Mock()
            guard.prepare.return_value = (bundle, profile("com.original.game", GAME))
            guard.save.side_effect = OSError("cable unplugged")
            with (
                patch("quest_renamer.infrastructure.adb_installer.find_adb",
                      return_value=Path("/adb")),
                self.assertRaises(BundleInstallError) as raised,
            ):
                AdbApkInstaller(runner=MemoryQuestRunner({}), guard=guard).install_bundle(
                    bundle, "QUEST", allow_existing=True
                )
            self.assertIn("Retry the installation", str(raised.exception))
            failure = describe_install_failure(bundle, raised.exception)
            self.assertTrue(failure.apk_installed)
            assert failure.retry
            self.assertFalse(failure.files_only)
            self.assertEqual(failure.retry.required_identity, guard.prepare.return_value[1].id)


class CancelAfterUninstall:
    def __init__(self) -> None:
        self.controller: AppController | None = None
        self.uninstalled = 0
        self.installed: list[str] = []

    def verify_replacement(self, *_args: object) -> None: ...

    def uninstall_package(self, *_args: object, **_kwargs: object) -> None:
        self.uninstalled += 1
        assert self.controller is not None and self.controller._install_token is not None
        self.controller._install_token.cancel()

    def install_bundle(
        self, bundle: BundleDraft, _serial: str, **_kwargs: object
    ) -> BundleInstallResult:
        self.installed.append(bundle.package_name)
        return BundleInstallResult(bundle.package_name, bundle.apk, (), True)


class DashboardReplacementTests(unittest.TestCase):
    def test_cancel_during_uninstall_reports_the_removal_and_can_finish(self) -> None:
        application = QCoreApplication.instance() or QCoreApplication([])

        def wait() -> None:
            deadline = time.monotonic() + 3
            while controller._install_state == "running":
                application.processEvents()
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.005)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            game = root / "game"
            game.mkdir()
            (game / "game.apk").write_bytes(b"apk")
            installer = CancelAfterUninstall()
            controller = AppController(
                paths=AppPaths(data=root / "data", cache=root / "cache"),
                bundle_installer=installer,
            )
            installer.controller = controller
            controller._device = DeviceSnapshot(True, "connected", "QUEST")
            controller._install_serial = "QUEST"
            controller._uninstall_candidate = BundleDraft(
                game, game / "game.apk", package_name=GAME, version_code="1"
            )
            controller.confirmUninstallAndReinstall()
            wait()
            self.assertEqual((installer.uninstalled, installer.installed), (1, []))
            self.assertNotIn("cancelled safely", controller.notice)
            self.assertIn("saves were removed", controller.notice)
            # Stopping or failing the retry must not forget that the app is gone.
            for error, expected in (
                (OperationCancelled("stop"), "The install was cancelled. Retry"),
                (BundleInstallError("Quest unplugged"), "Quest unplugged. Retry"),
            ):
                with self.subTest(error=error):
                    with patch.object(installer, "install_bundle", side_effect=error):
                        controller.retryFailedObbs()
                        wait()
                    self.assertIn("saves were removed", controller.notice)
                    self.assertIn(expected, controller.notice)
                    self.assertTrue(controller.canRetryObbs)
            self.assertTrue(controller.canRetryObbs)
            self.assertEqual(controller.retryFilesLabel, "Retry installation")
            controller.retryFailedObbs()
            wait()
            self.assertEqual((installer.uninstalled, installer.installed), (1, [GAME]))
            self.assertFalse(controller.canRetryObbs)


class DashboardKeyCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.application = QCoreApplication.instance() or QCoreApplication([])
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        game = self.root / "game"
        game.mkdir()
        (game / "game.apk").write_bytes(b"apk")
        self.library = LibraryController(
            GameLibraryStore(self.root / "library.json"), signing_root=self.root / "signing"
        )
        self.controller = AppController(
            paths=AppPaths(data=self.root / "data", cache=self.root / "cache"),
            library_controller=self.library,
            preflight_service=AutomaticPreflight(tools_ready=True),
            build_engine=SelectiveBuilder(),
        )
        self.controller._bundle = BundleDraft(game, game / "game.apk", package_name=GAME)
        self.controller._package_id = "com.example.gamea"
        self.controller._output_parent = self.root

    def _library(self, *, loading: bool = False, error: str = "") -> None:
        self.library._connected = True
        self.library._loading = loading
        self.library._error = error
        self.library.changed.emit()

    def _wait_for_preflight(self) -> None:
        deadline = time.monotonic() + 3
        while self.controller._preflight is None:
            self.application.processEvents()
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.005)

    def _start_library_update(self) -> None:
        keys = self.root / "keys"
        keys.mkdir()
        for name in ("a.p12", "a.json"):
            (keys / name).write_bytes(b"key")
        saved = profile(
            GAME, "com.example.gamea",
            signing_keystore=str(keys / "a.p12"), signing_metadata=str(keys / "a.json"),
        )
        self.library._device_profiles = (saved,)
        self.library._rebuild_profiles()
        self.controller._matched_library_profile_id = saved.id
        self.controller._library_update = (saved.id, saved.target_package)

    def test_normal_renames_ignore_the_headsets_keys(self) -> None:
        self.library._device_profiles = (profile(GAME, "com.example.gamea"),)
        self.library._identity_errors = {"com.example.gamea": "damaged"}
        self.library._rebuild_profiles()
        for state in ({"loading": True}, {"error": "adb: device offline"}, {}):
            with self.subTest(state=state):
                self._library(**state)  # type: ignore[arg-type]
                self.controller._refresh_preflight()
                self._wait_for_preflight()
                self.assertTrue(self.controller._can_build())
                request = self.controller._build_request()
                assert request is not None
                self.assertIsNone(request.signing_keystore)

    def test_library_updates_follow_the_headsets_keys(self) -> None:
        self._start_library_update()
        self._library(loading=True)
        self.controller._refresh_preflight()
        self.assertIn("Checking the headset", self.controller.notice)
        self.assertFalse(self.controller._can_build())
        self._library(error="adb: device offline")
        self.assertIn("could not be read", self.controller.notice)
        self.assertFalse(self.controller._can_build())
        self._library(loading=True)
        self.assertIn("Checking the headset", self.controller.notice)
        self._library()
        self._wait_for_preflight()
        self.assertTrue(self.controller._can_build())
        request = self.controller._build_request()
        assert request is not None
        self.assertEqual(request.signing_keystore, self.root / "keys" / "a.p12")
        # Choosing another ID turns it into a normal rename. Going back resumes the update.
        self.controller.setPackageId("com.example.other")
        self.assertEqual(self.controller._library_identity_error(), "")
        self.assertIsNone(self.controller._build_request().signing_keystore)
        self.controller.setPackageId("com.example.gamea")
        self.assertEqual(
            self.controller._build_request().signing_keystore, self.root / "keys" / "a.p12"
        )

    def test_library_update_waits_for_an_unplugged_headset(self) -> None:
        self._start_library_update()
        self._library()
        self.controller._refresh_preflight()
        self._wait_for_preflight()
        saved = self.library._device_profiles
        self.library._device_profiles = ()
        self.library._rebuild_profiles()
        self.library.changed.emit()
        self.assertIn("Reconnect the headset", self.controller.notice)
        self.assertFalse(self.controller._can_build())
        self.library._device_profiles = saved
        self.library._rebuild_profiles()
        self.library.changed.emit()
        self._wait_for_preflight()
        self.assertTrue(self.controller._can_build())

    def test_routine_refresh_only_reports_a_failure(self) -> None:
        self._start_library_update()
        self.controller._refresh_preflight()
        self._wait_for_preflight()
        ready = self.controller.notice
        self._library(loading=True)
        self.assertEqual(self.controller.notice, ready)
        self._library()
        self.assertEqual(self.controller.notice, ready)
        self._library(loading=True)
        self._library(error="adb: device offline")
        self.assertIn("could not be read", self.controller.notice)

    def test_finished_build_keeps_its_message_when_a_headset_connects(self) -> None:
        self.controller._build_result = Mock()
        self.controller._build_state = "complete"
        self.controller._set_notice("Folder renamed in place.", "success")
        self.library._loading = True
        self.controller._refresh_preflight(preserve_notice=True)
        self.assertEqual(self.controller.notice, "Folder renamed in place.")
        # A folder renamed in place now carries the ID its own saved key belongs to.
        self.library._loading = False
        self.library._profiles = (profile(GAME, "com.example.gamea"),)
        self.library._refresh_profile_cache()
        self.controller._bundle = replace(
            self.controller._bundle, package_name="com.example.gamea"
        )
        self.controller._refresh_preflight(preserve_notice=True)
        self.assertEqual(self.controller.notice, "Folder renamed in place.")
        self.assertEqual(self.controller.noticeTone, "success")


class LinkedFileTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "game"
        self.root.mkdir()
        (self.root / "game.apk").write_bytes(b"apk")
        self.inspector = LocalBundleInspector()

    def _link(self, path: Path, target: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.symlink_to(target, target_is_directory=target.is_dir())
        except OSError:
            self.skipTest("Symlinks unavailable")

    def _analyze(self) -> BundleDraft:
        draft = self.inspector.inspect_apk(self.root / "game.apk")
        return self.inspector.apply_apk_identity(draft, GAME)

    def test_only_links_belonging_to_the_game_can_block_it(self) -> None:
        self._link(self.root / "main.1.com.other.app.obb", self.root / "gone")
        for extra_apk in (False, True):
            with self.subTest(extra_apk=extra_apk):
                if extra_apk:
                    (self.root / "second.apk").write_bytes(b"apk")
                self.assertEqual(self._analyze().obbs, ())
        (self.root / "second.apk").unlink()
        for name in (f"main.1.{GAME}.obb", "puzzle pack.obb"):
            with self.subTest(name=name):
                self._link(self.root / name, self.root / "gone")
                with self.assertRaisesRegex(BundleSelectionError, "unreadable OBB link"):
                    self._analyze()
                (self.root / name).unlink()

    def test_linked_companions_are_named_instead_of_silently_dropped(self) -> None:
        real = self.root.parent / "real"
        real.mkdir()
        (real / f"main.1.{GAME}.obb").write_bytes(b"obb")
        (real / "level.hdog").write_bytes(b"level")
        self._link(self.root / GAME, real)
        whole = self._analyze()
        self.assertEqual(len(whole.obbs), 1)
        self.assertEqual([path.name for path in whole.skipped_links], ["level.hdog"])

        (self.root / GAME).unlink()
        self._link(self.root / GAME / "nested" / "level.hdog", real / "level.hdog")
        self._link(self.root / GAME / f"main.1.{GAME}.obb", real / f"main.1.{GAME}.obb")
        single = self._analyze()
        self.assertEqual(len(single.obbs), 1)
        self.assertEqual([path.name for path in single.skipped_links], ["level.hdog"])
        checks = AutomaticPreflight(tools_ready=True).check(
            BuildRequest(single, "com.example.gamea", self.root.parent / "out")
        )
        warning = next(check for check in checks.checks if check.key == "linked_files")
        self.assertEqual(warning.state, CheckState.WARNING)
        self.assertIn("level.hdog", warning.detail)

    def test_ordinary_games_have_no_link_warning(self) -> None:
        (self.root / GAME).mkdir()
        (self.root / GAME / "level.hdog").write_bytes(b"level")
        self.assertEqual(self._analyze().skipped_links_warning, "")


class BulkRuleTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.builder = SelectiveBuilder()

    def _controller(self, installer: object = None) -> BulkController:
        return BulkController(
            inspector=LocalBundleInspector(self.root / "imports"),
            analyzer=None,
            preflight_service=AutomaticPreflight(tools_ready=True),
            build_engine=self.builder,
            bundle_installer=installer or SelectiveInstaller(),
            settings_store=JsonSettingsStore(self.root / "settings.json"),
            device_snapshot=lambda: DeviceSnapshot(True, "connected", "QUEST"),
        )

    def _game(self, name: str, package: str) -> Path:
        folder = self.root / name
        folder.mkdir()
        (folder / "game.apk").write_bytes(b"apk")
        (folder / "release.manifest").write_text(
            f"Game Name;Package Name;Version Code\n{name};{package};2\n", encoding="utf-8"
        )
        return folder

    def _build(self, controller: BulkController) -> None:
        with patch(
            "quest_renamer.presentation.bulk_controller.threading.Thread",
            side_effect=lambda target, args, daemon: Mock(start=lambda: target(*args)),
        ):
            controller.requestBuild()
            controller.confirmOperation()

    def test_saving_the_suffix_id_keeps_following_the_suffix(self) -> None:
        controller = self._controller()
        controller._add_worker((self._game("B", "com.b.game"),), False)
        self.assertEqual(controller.editTarget(0, "com.b.gamea"), "")
        controller.setSuffix("new")
        self.assertEqual(controller._model.entries()[0].target_package, "com.b.gamenew")
        self.assertEqual(controller.editTarget(0, "com.custom.id"), "")
        controller.setSuffix("b")
        self.assertEqual(controller._model.entries()[0].target_package, "com.custom.id")

    def test_zip_failures_use_the_archive_name(self) -> None:
        archive = self.root / "My Game.zip"
        with zipfile.ZipFile(archive, "w") as stream:
            stream.writestr("game.apk", b"apk")
            stream.writestr("release.manifest", "Game Name;Package Name\nX;com.broken.game\n")
        controller = self._controller()
        controller._add_worker((archive,), False)
        self._build(controller)
        self.assertIn("My Game.zip: ", controller.overviewText)
        self.assertNotIn("qapkr-zip-", controller.overviewText)

    def test_apk_only_partial_install_can_be_retried(self) -> None:
        installer = Mock()
        installer.install_bundle.side_effect = BundleInstallError(
            "key not saved", apk_installed=True
        )
        controller = self._controller(installer)
        controller._add_worker((self._game("B", "com.b.game"),), False)
        controller._install_worker(controller._model.entries(), CancellationToken(), "QUEST")
        entry = controller._model.entries()[0]
        self.assertEqual((entry.status, entry.pending_files), ("Incomplete", None))
        self.assertTrue(controller.hasFailedInstalls)
        with patch.object(controller, "_device_snapshot", return_value=DeviceSnapshot(
            True, "connected", "OTHER"
        )):
            controller.retryInstalls()
            self.assertIn("original Quest", controller.status)
            self.assertFalse(controller._pending_mode)
            controller._install_worker(
                controller._model.entries(), CancellationToken(), "OTHER"
            )
            self.assertEqual(controller._model.entries()[0].pending_serial, "QUEST")
            installer.install_bundle.assert_called_once()
        installer.install_bundle.side_effect = None
        installer.install_bundle.return_value = BundleInstallResult(
            "com.b.game", entry.bundle.apk, (), True
        )
        controller._install_worker(controller._model.entries(), CancellationToken(), "QUEST")
        self.assertTrue(controller._model.entries()[0].installed)
        installer.retry_obbs.assert_not_called()


if __name__ == "__main__":
    unittest.main()
