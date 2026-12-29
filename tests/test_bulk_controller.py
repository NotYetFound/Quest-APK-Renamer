import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication, QUrl

from quest_renamer.domain.analysis import ApkAnalysis
from quest_renamer.domain.build import BuildError, BuildResult, PackageRewriteReport
from quest_renamer.domain.installation import BundleInstallError, BundleInstallResult
from quest_renamer.domain.models import BuildRequest, BundleDraft, DeviceSnapshot
from quest_renamer.domain.operations import CancellationToken
from quest_renamer.infrastructure.local_bundles import LocalBundleInspector
from quest_renamer.infrastructure.settings_store import JsonSettingsStore
from quest_renamer.presentation.bulk_controller import BulkController
from quest_renamer.services.preflight import AutomaticPreflight


class SelectiveBuilder:
    def __init__(self) -> None:
        self.packages: list[str] = []
        self.requests: list[BuildRequest] = []

    def build(self, request: BuildRequest, **_kwargs: object) -> BuildResult:
        self.packages.append(request.package_name)
        self.requests.append(request)
        if "broken" in request.package_name:
            raise BuildError("simulated build failure")
        output = request.output_root
        output.mkdir(parents=True)
        apk = output / f"{request.package_name}.apk"
        manifest = output / "release.manifest"
        report = output / "quest-renamer-report.json"
        apk.write_bytes(b"signed")
        manifest.touch()
        report.touch()
        return BuildResult(
            output,
            apk,
            (),
            manifest,
            report,
            PackageRewriteReport(1, 1),
        )


class SelectiveInstaller:
    def __init__(self) -> None:
        self.packages: list[str] = []

    def install_bundle(
        self,
        bundle: BundleDraft,
        _serial: str,
        **_kwargs: object,
    ) -> BundleInstallResult:
        self.packages.append(bundle.package_name)
        if "broken" in bundle.package_name:
            raise BundleInstallError("simulated install failure")
        return BundleInstallResult(bundle.package_name, bundle.apk, (), True)

    def retry_obbs(self, *_args: object, **_kwargs: object) -> BundleInstallResult:
        raise AssertionError("Bulk install should not call OBB retry automatically.")


class BulkControllerTests(unittest.TestCase):
    def test_same_archive_is_queued_once(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            archive = root / "game.zip"
            with zipfile.ZipFile(archive, "w") as z:
                z.writestr("game.apk", b"apk")
                z.writestr("release.manifest", "Game Name;Package Name\nGame;com.test.game\n")
            controller = self._controller(root)
            controller._add_worker((archive, archive), False)
            self.assertEqual(controller.count, 1)
            entry = controller._model.entries()[0]
            self.assertEqual(entry.source.source_path, archive)
            self.assertFalse(entry.source.apk.exists())
            fresh = controller._extract(entry, CancellationToken())
            self.assertEqual(fresh.apk.read_bytes(), b"apk")
            fresh.workspace.cleanup()
            archive.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "ZIP changed"):
                controller._extract(entry, CancellationToken())

    def test_scan_parent_recognizes_uppercase_apk_in_root(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            game = root / "Game"
            self._game(game, "com.example.game")
            (game / "game.apk").rename(game / "OTHER.APK")
            controller = self._controller(root)
            controller._add_worker((game,), True)
            self.assertEqual(controller.count, 1)

    def test_shared_folder_queues_each_apk_once_and_never_trashes_parent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            game = root / "Game"
            self._game(game, "com.example.game")
            first = game / "game.apk"
            second = game / "second.apk"
            second.touch()
            (game / "quest-renamer-report.json").write_text("{}")
            controller = self._controller(root)
            controller._add_worker((first, second, first), False)
            entries = controller._model.entries()
            self.assertEqual([item.source.apk for item in entries], [first, second])
            controller.setCleanupAfterInstall(True)
            with patch.object(controller, "_move_to_trash") as trash:
                controller._install_worker(entries, CancellationToken(), "QUEST123")
                trash.assert_not_called()
            self.assertIn("2 succeeded", controller.overviewText)

    def test_loose_apk_and_game_folder_can_share_a_parent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            downloads = root / "Downloads"
            self._game(downloads, "com.example.loose")
            self._game(downloads / "Other", "com.example.other")
            (downloads / "Photos").mkdir()
            loose, folder = downloads / "game.apk", downloads / "Other"
            for paths, scan in (((loose, folder), False), ((folder, loose), False),
                                ((downloads,), True)):
                with self.subTest(paths=paths, scan=scan):
                    controller = self._controller(root)
                    controller._add_worker(paths, scan)
                    self.assertEqual(
                        {item.current_package for item in controller._model.entries()},
                        {"com.example.loose", "com.example.other"},
                    )
                    self.assertEqual(controller.status, "Added 2 games to the queue.")
            # A folder that is queued as a whole still can't contain another game.
            for paths in ((downloads, folder), (downloads, folder / "game.apk"),
                          (folder, downloads)):
                with self.subTest(paths=paths):
                    controller = self._controller(root)
                    controller._add_worker(paths, False)
                    self.assertEqual(controller.count, 1)
                    self.assertIn("nested queue folders", controller.status)

    def test_scan_skips_copies_of_the_folders_own_game(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            game = root / "Game"
            self._game(game, "com.example.game")
            self._game(game / "Backup", "com.example.game")
            messages: list[str] = []
            controller = self._controller(root)
            controller.activityMessage.connect(messages.append)
            controller._add_worker((game,), True)
            (entry,) = controller._model.entries()
            # Still a whole folder, so Rename in place and nesting checks work as usual.
            self.assertEqual(entry.source.apk, game / "game.apk")
            self.assertFalse(entry.source.selected_as_apk or entry.bundle.selected_as_apk)
            self.assertIn("Backup", messages[0])
            self.assertEqual(controller.status, "Added 1 game to the queue.")

            # A different game beside the copy is still found.
            self._game(game / "Other", "com.example.other")
            controller = self._controller(root)
            controller._add_worker((game,), True)
            self.assertCountEqual(
                [item.source.apk for item in controller._model.entries()],
                [game / "Other" / "game.apk", game / "game.apk"],
            )

    def test_built_detail_says_when_signing_is_off(self) -> None:
        for signing, expected in ((True, "Signed and verified"),
                                  (False, "Verified, not signed")):
            with self.subTest(signing=signing), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self._game(root / "Game", "com.example.game")
                store = JsonSettingsStore(root / "settings.json")
                store.save(store.load().with_value("sign_apks", signing))
                controller = self._controller(root)
                controller._add_worker((root / "Game",), False)
                controller._build_worker(controller._model.entries(), CancellationToken())
                self.assertEqual(controller._model.entries()[0].detail, expected)

    def test_switching_headsets_before_or_during_install_stops_queue(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._game(root / "One", "com.example.one")
            self._game(root / "Two", "com.example.two")
            for installed in (0, 1):
                installer = SelectiveInstaller()
                controller = self._controller(root, installer=installer)
                controller._add_worker((root / "One", root / "Two"), False)
                snapshots = [DeviceSnapshot(True, serial="A")] * (1 + installed)
                snapshots.append(DeviceSnapshot(True, serial="B"))
                with patch.object(controller, "_device_snapshot", side_effect=snapshots):
                    controller.requestInstall()
                    controller.confirmOperation()
                    self._wait_until(lambda current=controller: current.hasOverview)
                self.assertEqual(installer.packages, ["com.example.one"][:installed])
                self.assertEqual(controller._model.entries()[1].status, "Skipped")

    def test_output_failure_counts_in_summary(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._game(root / "Game", "com.example.game")
            controller = self._controller(root)
            controller._add_worker((root / "Game",), False)
            with patch.object(
                controller, "_unique_output", side_effect=PermissionError("denied")
            ):
                controller._build_worker(controller._model.entries(), CancellationToken())
            self.assertIn("0 succeeded • 1 failed", controller.overviewText)
            self.assertIn("denied", controller.overviewText)

    def test_bulk_scan_counts_hdog_data_without_obbs_or_ui_thread_scanning(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            game = root / "Game"
            self._game(game, "com.example.game")
            data = game / "com.example.game"
            data.mkdir()
            for name in ("footlong.base.hdog", "footlong.preorder_meta.hdog"):
                (data / name).write_bytes(b"game data")
            controller = self._controller(root)
            controller._add_worker((game,), False)
            entry = controller._model.entries()[0]
            self.assertEqual(entry.extra_file_count, 2)
            self.assertEqual(entry.source.obbs, ())
            with patch(
                "quest_renamer.domain.models.package_extra_files",
                side_effect=AssertionError("Summary must not scan files on the UI thread"),
            ):
                self.assertEqual(
                    controller._model.data(controller._model.index(0),
                                           controller._model.ObbSummaryRole),
                    "2 extra data files",
                )

    def test_bulk_analysis_rediscovers_obbs_for_actual_package(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            game = root / "Game"
            self._game(game, "com.example.stale")
            (game / "com.example.stale").mkdir()
            data = game / "com.example.actual"
            data.mkdir()
            obb = data / "main.42.com.example.actual.obb"
            obb.write_bytes(b"obb")
            controller = self._controller(root)
            with patch.object(controller, "_analyzer") as analyzer:
                analyzer.analyze.return_value = ApkAnalysis(game / "game.apk", data.name)
                controller._add_worker((game,), False)
            entry = controller._model.entries()[0]
            self.assertEqual(entry.source.obbs, (obb.resolve(),))
            self.assertEqual(entry.data_summary, "1 OBB file")

    def test_bulk_analysis_rejects_instead_of_silently_dropping_wrong_obbs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            game = root / "Game"
            self._game(game, "com.example.stale")
            data = game / "com.example.stale"
            data.mkdir()
            (data / "main.42.com.example.stale.obb").write_bytes(b"wrong obb")
            controller = self._controller(root)
            with patch.object(controller, "_analyzer") as analyzer:
                analyzer.analyze.return_value = ApkAnalysis(
                    game / "game.apk", "com.example.actual"
                )
                controller._add_worker((game,), False)
            self.assertEqual(controller.count, 0)
            self.assertIn("do not match the APK", controller.status)

    @classmethod
    def setUpClass(cls) -> None:
        cls.application = QCoreApplication.instance() or QCoreApplication([])

    def test_bulk_build_runs_sequentially_and_continues_after_one_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            parent = root / "games"
            parent.mkdir()
            self._game(parent / "First", "com.example.first")
            self._game(parent / "Broken", "com.example.broken")
            builder = SelectiveBuilder()
            controller = self._controller(root, builder=builder)
            renames: list[tuple[str, str]] = []
            controller.renameSucceeded.connect(
                lambda source, target: renames.append((source, target))
            )

            controller.scanParent(QUrl.fromLocalFile(str(parent)))
            self._wait_until(lambda: controller.count == 2)
            controller.setSuffix("a")
            confirmations: list[str] = []
            controller.confirmationRequested.connect(
                lambda mode, _title, _body: confirmations.append(mode)
            )
            controller.requestBuild()
            self.assertEqual(confirmations, ["build"])
            controller.confirmOperation()
            self._wait_until(lambda: controller.hasOverview)

            self.assertEqual(
                builder.packages,
                ["com.example.brokena", "com.example.firsta"],
            )
            self.assertIn("1 succeeded • 1 failed", controller.overviewText)
            self.assertEqual(renames, [("com.example.first", "com.example.firsta")])
            states = [entry.status for entry in controller._model.entries()]
            self.assertEqual(states, ["Failed", "Built"])
            self.assertTrue(controller.hasFailedBuilds)
            controller.requestInstall()
            controller.confirmOperation()
            self._wait_until(lambda: not controller.isBusy)
            self.assertEqual(controller._model.entries()[0].status, "Failed")
            self.assertTrue(controller._model.entries()[1].installed)
            self.assertTrue(controller.editTarget(0, "com.example.firsta"))
            self.assertEqual(controller.editTarget(0, "com.custom.game"), "")
            controller.setSuffix("b")
            controller.retryBuilds()
            controller.confirmOperation()
            self._wait_until(lambda: not controller.isBusy)
            self.assertEqual(builder.packages[2:], ["com.custom.game"])
            self.assertFalse(controller.hasFailedBuilds)

    def test_retry_partial_install_never_reinstalls_apk(self) -> None:
        class PartialInstaller(SelectiveInstaller):
            def install_bundle(self, bundle, *args, **kwargs):
                self.packages.append(bundle.package_name)
                raise BundleInstallError(
                    "Transfer interrupted", apk_installed=True, failed_obbs=bundle.obbs
                )

            def retry_obbs(self, bundle, *args, **kwargs):
                self.packages.append(bundle.obbs[0].name)
                return BundleInstallResult(bundle.package_name, bundle.apk, (), True)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            game = root / "Game"
            self._game(game, "com.example.game")
            name = "main.42.com.example.game.obb"
            (game / name).write_bytes(b"game data")
            installer = PartialInstaller()
            controller = self._controller(root, installer=installer)
            controller._add_worker((game,), False)
            controller.requestInstall()
            controller.confirmOperation()
            self._wait_until(lambda: controller.hasOverview)
            self.assertTrue(controller.hasFailedInstalls)
            controller.retryInstalls()
            controller.confirmOperation()
            self._wait_until(lambda: not controller.isBusy)
            self.assertEqual(installer.packages, ["com.example.game", name])
            self.assertFalse(controller.hasFailedInstalls)

    def test_bulk_install_runs_every_item_and_reports_the_overview(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            parent = root / "games"
            parent.mkdir()
            self._game(parent / "First", "com.example.first")
            self._game(parent / "Broken", "com.example.broken")
            installer = SelectiveInstaller()
            controller = self._controller(root, installer=installer)

            controller.scanParent(QUrl.fromLocalFile(str(parent)))
            self._wait_until(lambda: controller.count == 2)
            controller.requestInstall()
            controller.confirmOperation()
            self._wait_until(lambda: controller.hasOverview)

            self.assertEqual(
                installer.packages,
                ["com.example.broken", "com.example.first"],
            )
            self.assertIn("1 succeeded • 1 failed", controller.overviewText)

    def test_bulk_records_builds_and_installs_without_a_headset_key(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            game = root / "Game"
            self._game(game, "com.example.game")
            builder = SelectiveBuilder()
            installer = SelectiveInstaller()
            builds: list[tuple[str, str]] = []
            installs: list[tuple[str, str]] = []
            controller = BulkController(
                inspector=LocalBundleInspector(),
                analyzer=None,
                preflight_service=AutomaticPreflight(tools_ready=True),
                build_engine=builder,
                bundle_installer=installer,
                settings_store=JsonSettingsStore(root / "settings.json"),
                device_snapshot=lambda: DeviceSnapshot(
                    True, "connected", "QUEST123", "Quest 3", 10_000_000_000
                ),
                record_build=lambda source, target, _result, _patches: builds.append(
                    (source.package_name, target)
                ),
                record_install=lambda bundle, _result, serial: installs.append(
                    (bundle.package_name, serial)
                ),
            )

            controller.addFolder(QUrl.fromLocalFile(str(game)))
            self._wait_until(lambda: controller.count == 1)
            controller.requestBuild()
            controller.confirmOperation()
            self._wait_until(lambda: controller.hasOverview)

            self.assertIsNone(builder.requests[0].signing_keystore)
            self.assertEqual(builds, [("com.example.game", "com.example.gamea")])

            controller.requestInstall()
            controller.confirmOperation()
            self._wait_until(lambda: controller.overviewTitle == "Bulk install complete")
            self.assertEqual(installs, [("com.example.gamea", "QUEST123")])

    def _controller(
        self,
        root: Path,
        *,
        builder: SelectiveBuilder | None = None,
        installer: SelectiveInstaller | None = None,
    ) -> BulkController:
        return BulkController(
            inspector=LocalBundleInspector(),
            analyzer=None,
            preflight_service=AutomaticPreflight(tools_ready=True),
            build_engine=builder or SelectiveBuilder(),
            bundle_installer=installer or SelectiveInstaller(),
            settings_store=JsonSettingsStore(root / "settings.json"),
            device_snapshot=lambda: DeviceSnapshot(
                True,
                "connected",
                "QUEST123",
                "Quest 3",
                10_000_000_000,
            ),
        )

    @staticmethod
    def _game(folder: Path, package: str) -> None:
        folder.mkdir()
        (folder / "game.apk").write_bytes(b"apk")
        (folder / "release.manifest").write_text(
            "Game Name;Release Name;Package Name;Version Code\n"
            f"{folder.name};{folder.name};{package};42\n",
            encoding="utf-8",
        )

    def _wait_until(self, condition: object) -> None:
        deadline = time.monotonic() + 2
        while not condition():  # type: ignore[operator]
            self.application.processEvents()
            if time.monotonic() >= deadline:
                self.fail("Timed out waiting for the bulk controller.")
            time.sleep(0.005)


if __name__ == "__main__":
    unittest.main()
