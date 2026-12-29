import json
import shutil
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication, QUrl

from quest_renamer.domain.analysis import ApkAnalysis
from quest_renamer.domain.build import BuildResult, PackageRewriteReport
from quest_renamer.domain.installation import (
    BundleInstallError,
    BundleInstallResult,
    InstalledObb,
    InstalledPackageConflict,
)
from quest_renamer.domain.models import BuildRequest, BundleDraft, DeviceSnapshot
from quest_renamer.domain.settings import AppSettings
from quest_renamer.domain.signers import SignerIdentity
from quest_renamer.infrastructure.app_paths import AppPaths
from quest_renamer.infrastructure.build_recovery import write_build_recovery
from quest_renamer.infrastructure.local_bundles import LocalBundleInspector
from quest_renamer.infrastructure.older_firmware_patch import PATCH_ID
from quest_renamer.infrastructure.settings_store import JsonSettingsStore
from quest_renamer.infrastructure.signing_backup import SigningIdentityManager
from quest_renamer.main import (
    argument_value,
    configure_packaged_rendering,
    initial_folder,
    older_firmware_patch_candidates,
    package_resource_root,
)
from quest_renamer.presentation.app_controller import AppController
from quest_renamer.services.preflight import AutomaticPreflight


class ImmediateAnalyzer:
    def analyze(self, apk: Path, **kwargs: object) -> ApkAnalysis:
        progress = kwargs.get("progress")
        if callable(progress):
            progress(1.0, "APK checked")
        return ApkAnalysis(apk.resolve(), "com.example.game", version_code="42")


class LineageAnalyzer:
    def analyze(self, apk: Path, **kwargs: object) -> ApkAnalysis:
        return ApkAnalysis(
            apk.resolve(),
            "com.example.game",
            signer_identity=SignerIdentity("nif", "NIF", "NothingIsFree"),
            signer_lineage="Previously signed by Meta (META)",
            has_legacy_loader=True,
        )


class ImmediateBuilder:
    def build(self, request: object, **kwargs: object) -> BuildResult:
        output = request.output_root  # type: ignore[union-attr]
        output.mkdir()
        apk = output / "com.dev.example.game.apk"
        manifest = output / "release.manifest"
        report = output / "quest-renamer-report.json"
        apk.write_bytes(b"signed")
        manifest.touch()
        report.write_text(json.dumps({
            "application": {"name": "Quest APK Renamer"},
            "packages": {"output": request.package_name},  # type: ignore[union-attr]
            "apk": {"name": apk.name, "size": apk.stat().st_size},
            "obbs": [], "extra_files": [],
        }))
        return BuildResult(
            output,
            apk,
            (),
            manifest,
            report,
            PackageRewriteReport(1, 1),
        )


class ImmediateBundleInstaller:
    def __init__(self) -> None:
        self.installed: BundleDraft | None = None

    def install_bundle(
        self, bundle: BundleDraft, serial: str, **kwargs: object
    ) -> BundleInstallResult:
        self.installed = bundle
        progress = kwargs.get("progress")
        if callable(progress):
            progress(1.0, "Install verified")
        return BundleInstallResult(
            bundle.package_name,
            bundle.apk,
            tuple(
                InstalledObb(
                    obb,
                    f"/sdcard/Android/obb/{bundle.package_name}/{obb.name}",
                    obb.stat().st_size,
                )
                for obb in bundle.obbs
            ),
            True,
        )

    def retry_obbs(
        self, bundle: BundleDraft, serial: str, **kwargs: object
    ) -> BundleInstallResult:
        return self.install_bundle(bundle, serial, **kwargs)


class RetryBundleInstaller(ImmediateBundleInstaller):
    def __init__(self) -> None:
        super().__init__()
        self.retry_count = 0

    def install_bundle(
        self, bundle: BundleDraft, serial: str, **kwargs: object
    ) -> BundleInstallResult:
        self.installed = bundle
        raise BundleInstallError(
            "Quest reported the wrong size for the OBB.",
            failed_obbs=bundle.obbs,
            apk_installed=True,
        )

    def retry_obbs(
        self, bundle: BundleDraft, serial: str, **kwargs: object
    ) -> BundleInstallResult:
        self.retry_count += 1
        return super().install_bundle(bundle, serial, **kwargs)


class ConflictBundleInstaller(ImmediateBundleInstaller):
    def __init__(self) -> None:
        super().__init__()
        self.confirmed = False

    def install_bundle(
        self,
        bundle: BundleDraft,
        serial: str,
        *,
        allow_existing: bool = False,
        **kwargs: object,
    ) -> BundleInstallResult:
        if not allow_existing:
            raise InstalledPackageConflict(bundle.package_name)
        self.confirmed = True
        return super().install_bundle(bundle, serial, **kwargs)


class ControllerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.application = QCoreApplication.instance() or QCoreApplication([])

    def test_package_resources_resolve_inside_a_frozen_bundle(self) -> None:
        frozen = Path("/app/_internal")
        self.assertEqual(
            package_resource_root(frozen_root=frozen),
            frozen / "quest_renamer",
        )

    def test_developer_argument_value_is_optional_and_bounded_to_one_value(self) -> None:
        arguments = ["--capture-screenshot", "screen.png", "--screenshot-page", "2"]
        self.assertEqual(argument_value(arguments, "--capture-screenshot"), "screen.png")
        self.assertEqual(argument_value(arguments, "--screenshot-page"), "2")
        self.assertEqual(argument_value(arguments, "--missing"), "")

    def test_packaged_firmware_loader_is_a_supported_candidate(self) -> None:
        package_root = Path("/app/_internal/quest_renamer")
        data_root = Path("/home/test/.local/share/quest-renamer")

        candidates = older_firmware_patch_candidates(package_root, data_root)

        self.assertEqual(
            candidates[0], package_root / "tools" / "libovrplatformloader.so"
        )

    def test_packaged_linux_uses_software_rendering(self) -> None:
        environment: dict[str, str] = {}

        configure_packaged_rendering(
            platform_name="linux",
            frozen=True,
            environment=environment,
        )

        self.assertEqual(environment["QT_QUICK_BACKEND"], "software")

    def test_packaged_rendering_preserves_an_explicit_override(self) -> None:
        environment = {"QT_QUICK_BACKEND": "rhi"}

        configure_packaged_rendering(
            platform_name="linux",
            frozen=True,
            environment=environment,
        )

        self.assertEqual(environment["QT_QUICK_BACKEND"], "rhi")

    def test_source_windows_and_macos_runs_keep_the_native_renderer(self) -> None:
        source_environment: dict[str, str] = {}
        windows_environment: dict[str, str] = {}
        macos_environment: dict[str, str] = {}

        configure_packaged_rendering(
            platform_name="linux",
            frozen=False,
            environment=source_environment,
        )
        configure_packaged_rendering(
            platform_name="win32",
            frozen=True,
            environment=windows_environment,
        )
        configure_packaged_rendering(
            platform_name="darwin",
            frozen=True,
            environment=macos_environment,
        )

        self.assertNotIn("QT_QUICK_BACKEND", source_environment)
        self.assertNotIn("QT_QUICK_BACKEND", windows_environment)
        self.assertNotIn("QT_QUICK_BACKEND", macos_environment)

    def test_startup_recovers_an_interrupted_staging_folder(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = AppPaths(root / "data", root / "cache")
            staging = root / ".finished.staging-interrupted"
            staging.mkdir()
            write_build_recovery(
                paths.build_recovery_file,
                staging=staging,
                source=root / "source",
                output=root / "finished",
            )

            controller = AppController(paths=paths)

            self.assertEqual(controller.partialOutputFolder, str(staging.resolve()))
            controller.keepPartialBuild()
            self.assertFalse(paths.build_recovery_file.exists())
            self.assertTrue(staging.is_dir())

    def test_support_text_has_environment_tools_and_only_displays_latest_session(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = AppPaths(root / "data", root / "cache")
            paths.log_file.parent.mkdir(parents=True)
            paths.log_file.write_text(
                "[2026-08-01T10:00:00+00:00] [APP] Session started\n"
                "    Version: old\n"
                "[2026-08-01T10:00:01+00:00] [INFO] Old session detail\n",
                encoding="utf-8",
            )

            controller = AppController(
                paths=paths,
                support_tool_summary="Apktool test (ready)",
            )

            self.assertIn(
                "Earlier sessions remain in the saved log.", controller.activityDisplayText
            )
            self.assertNotIn("Old session detail", controller.activityDisplayText)
            self.assertIn(
                "QUEST APK RENAMER — SUPPORT INFORMATION", controller.supportInformation
            )
            self.assertIn("Apktool test (ready)", controller.supportInformation)
            self.assertIn("Old session detail", controller.supportInformation)

    def test_folder_argument_accepts_an_existing_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            self.assertEqual(
                initial_folder(["--style", "Basic", str(folder)]), folder.resolve()
            )

    def test_slow_source_scan_cannot_overwrite_new_selection(self) -> None:
        started, release = threading.Event(), threading.Event()
        completed: list[int] = []

        class SlowInspector(LocalBundleInspector):
            def inspect_folder(self, folder: Path) -> BundleDraft:
                if folder.name == "first":
                    started.set()
                    if not release.wait(3):
                        raise RuntimeError("Timed out waiting to release the scan")
                return super().inspect_folder(folder)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("first", "second"):
                (root / name).mkdir()
                (root / name / f"{name}.apk").write_bytes(b"apk")
            controller = AppController(paths=AppPaths(root / "data", root / "cache"))
            controller._inspector = SlowInspector()
            controller.sourceScanReady.connect(
                lambda generation, *_: completed.append(generation)
            )
            try:
                controller.chooseFolderPath(str(root / "first"))
                self.assertTrue(started.wait(1))
                self.assertFalse(controller.canBuild)
                controller.chooseFolderPath(str(root / "second"))
                self._wait_until(lambda: controller.apkName == "second.apk")
            finally:
                release.set()
            self._wait_until(lambda: len(completed) == 2)
            self.assertEqual(controller.apkName, "second.apk")

    def test_live_preflight_waits_for_latest_app_id(self) -> None:
        started, release = threading.Event(), threading.Event()
        calls: list[str] = []
        preflight = AutomaticPreflight(tools_ready=True)
        check = preflight.check

        def slow_check(request: BuildRequest, *, device: DeviceSnapshot | None = None):
            calls.append(request.package_name)
            if len(calls) == 1:
                started.set()
                if not release.wait(3):
                    raise RuntimeError("Timed out waiting to release preflight")
            return check(request, device=device)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "game"
            source.mkdir()
            (source / "game.apk").write_bytes(b"apk")
            controller = AppController(
                analyzer=ImmediateAnalyzer(),
                build_engine=ImmediateBuilder(),
                preflight_service=preflight,
                paths=AppPaths(root / "data", root / "cache"),
            )
            with patch.object(preflight, "check", side_effect=slow_check):
                try:
                    controller.chooseFolderPath(str(source))
                    self._wait_until(started.is_set)
                    controller.setPackageId("com.intermediate.example.game")
                    controller.setPackageId("com.latest.example.game")
                    self.assertFalse(controller.canBuild)
                    controller.requestBuild()
                    self.assertFalse(controller.isBuilding)
                finally:
                    release.set()
                self._wait_until(lambda: controller.canBuild)
            self.assertEqual(calls, ["com.mr.example.game", "com.latest.example.game"])

    def test_zip_keeps_original_location_and_uses_sibling_output(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            archive = root / "Game.zip"
            with zipfile.ZipFile(archive, "w") as z:
                z.writestr("game.apk", b"apk")
                z.writestr("release.manifest", "Game Name;Package Name\nGame;com.test.game\n")
            controller = AppController(
                paths=AppPaths(data=root / "data", cache=root / "cache"),
                build_engine=object(),  # type: ignore[arg-type]
            )
            controller.chooseFolderPath(str(archive))
            self._wait_until(lambda: controller.hasBundle)
            self.assertEqual(controller.folderPath, str(archive))
            self.assertEqual(controller.outputFolder, str(root / "Game - Renamed"))
            self.assertTrue(controller.canBuild)

    def test_controller_is_ready_after_a_bundle_is_selected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "game.apk").write_bytes(b"apk")
            (folder / "release.manifest").write_text(
                "Game Name;Release Name;Package Name;Version Code\n"
                "Example;Example;com.studio.game;42\n",
                encoding="utf-8",
            )
            controller = AppController(
                paths=AppPaths(data=folder / "data", cache=folder / "cache"),
                build_engine=object(),  # type: ignore[arg-type]
            )

            controller.chooseFolder(QUrl.fromLocalFile(str(folder)))

            self._wait_until(lambda: controller.hasBundle)
            self.assertTrue(controller.hasBundle)
            self.assertEqual(controller.packageId, "com.mr.studio.game")
            self.assertTrue(controller.canBuild)

    def test_single_apk_selection_is_exact_and_mr_preset_inserts_a_tag(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            selected = folder / "selected.apk"
            selected.write_bytes(b"selected")
            (folder / "other.apk").write_bytes(b"other")
            (folder / "release.manifest").write_text(
                "Game Name;Release Name;Package Name;Version Code\n"
                "Example;Example;com.studio.game;42\n",
                encoding="utf-8",
            )
            controller = AppController(
                paths=AppPaths(data=folder / "data", cache=folder / "cache"),
                build_engine=object(),  # type: ignore[arg-type]
            )

            controller.chooseFolder(QUrl.fromLocalFile(str(selected)))
            self._wait_until(lambda: controller.hasBundle)
            controller.applyTag("mr")

            self.assertTrue(controller.hasBundle)
            self.assertEqual(controller.apkName, "selected.apk")
            self.assertEqual(controller.packageId, "com.mr.studio.game")

    def test_setting_change_is_persisted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = AppPaths(data=root / "data", cache=root / "cache")
            store = JsonSettingsStore(paths.settings_file)
            controller = AppController(paths=paths, settings_store=store)

            controller.setSetting("copy_obbs", False)

            self.assertFalse(store.load().copy_obbs)
            self.assertFalse(controller.settings["copyObbs"])

    def test_output_parent_changes_the_computed_destination(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            destination = root / "exports"
            source.mkdir()
            destination.mkdir()
            (source / "game.apk").write_bytes(b"apk")
            (source / "release.manifest").write_text(
                "Game Name;Release Name;Package Name;Version Code\n"
                "Example;Example;com.example.game;42\n",
                encoding="utf-8",
            )
            controller = AppController(
                build_engine=object(),  # type: ignore[arg-type]
                paths=AppPaths(data=root / "data", cache=root / "cache"),
            )

            controller.chooseFolderPath(str(source))
            self._wait_until(lambda: controller.hasBundle)
            controller.chooseOutputParent(QUrl.fromLocalFile(str(destination)))

            self.assertEqual(
                controller.outputFolder,
                str(destination.resolve() / "source - Renamed"),
            )

    def test_dashboard_reports_signer_lineage_and_allows_patch_only_build(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            (source / "game.apk").write_bytes(b"apk")
            controller = AppController(
                analyzer=LineageAnalyzer(),
                preflight_service=AutomaticPreflight(tools_ready=True),
                build_engine=object(),  # type: ignore[arg-type]
                older_firmware_asset_available=True,
                paths=AppPaths(data=root / "data", cache=root / "cache"),
            )

            controller.chooseFolderPath(str(source))
            self._wait_until(lambda: controller.sourcePackage == "com.example.game")
            controller.setSetting("older_firmware_patch", True)
            controller.setPackageId("com.example.game")

            self._wait_until(lambda: controller.canBuild)
            self.assertTrue(controller.canBuild)
            self.assertEqual(controller.buildActionLabel, "Apply firmware patch")
            self.assertTrue(controller.olderFirmwareSupported)
            self.assertIn("supported", controller.olderFirmwareEligibility.lower())
            request = controller._build_request()
            self.assertIsNotNone(request)
            self.assertEqual(request.patches, (PATCH_ID,))  # type: ignore[union-attr]
            self.assertIn("NothingIsFree", controller.signerLineage)
            self.assertIn("Previously signed by Meta", controller.signerLineage)

    def test_older_firmware_preference_stays_enabled_and_skips_incompatible_apk(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            (source / "game.apk").write_bytes(b"apk")
            controller = AppController(
                analyzer=ImmediateAnalyzer(),
                preflight_service=AutomaticPreflight(tools_ready=True),
                build_engine=object(),  # type: ignore[arg-type]
                older_firmware_asset_available=True,
                paths=AppPaths(data=root / "data", cache=root / "cache"),
            )

            controller.setSetting("older_firmware_patch", True)
            controller.chooseFolderPath(str(source))
            self._wait_until(lambda: controller.sourcePackage == "com.example.game")

            self.assertTrue(controller.settings["olderFirmwarePatch"])
            self.assertFalse(controller.olderFirmwareSupported)
            self.assertIn("unsupported", controller.olderFirmwareEligibility.lower())
            request = controller._build_request()
            self.assertIsNotNone(request)
            self.assertEqual(request.patches, ())  # type: ignore[union-attr]

    def test_older_firmware_toggle_does_not_replace_the_workflow_status(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            controller = AppController(paths=AppPaths(root / "data", root / "cache"))
            original_notice = controller.notice

            controller.setSetting("older_firmware_patch", True)

            self.assertEqual(controller.notice, original_notice)
            self.assertNotIn("firmware patch enabled", controller.notice.lower())

    def test_older_firmware_preference_survives_a_missing_patch_asset(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            (source / "game.apk").write_bytes(b"apk")
            controller = AppController(
                analyzer=LineageAnalyzer(),
                preflight_service=AutomaticPreflight(tools_ready=True),
                build_engine=object(),  # type: ignore[arg-type]
                older_firmware_asset_available=False,
                paths=AppPaths(data=root / "data", cache=root / "cache"),
            )

            controller.setSetting("older_firmware_patch", True)
            controller.chooseFolderPath(str(source))
            self._wait_until(lambda: controller.sourcePackage == "com.example.game")
            controller.set_older_firmware_asset_available(False)

            self.assertTrue(controller.settings["olderFirmwarePatch"])
            self.assertTrue(controller.olderFirmwareSupported)
            self.assertFalse(controller.olderFirmwareAvailable)
            self.assertIn("needs repair", controller.olderFirmwareEligibility.lower())
            request = controller._build_request()
            self.assertIsNotNone(request)
            self.assertEqual(request.patches, ())  # type: ignore[union-attr]

    def test_finished_message_says_when_signing_is_off(self) -> None:
        for signing, expected in ((True, "signed, and verified"), (False, "but not signed")):
            with self.subTest(signing=signing), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                source = root / "source"
                source.mkdir()
                (source / "game.apk").write_bytes(b"apk")
                store = JsonSettingsStore(root / "settings.json")
                store.save(AppSettings(sign_apks=signing))
                controller = AppController(
                    analyzer=ImmediateAnalyzer(),
                    build_engine=ImmediateBuilder(),
                    settings_store=store,
                    paths=AppPaths(data=root / "data", cache=root / "cache"),
                )
                controller.chooseFolderPath(str(source))
                self._wait_until(lambda ready=controller: ready.canBuild)
                controller.requestBuild()
                self._wait_until(lambda ready=controller: ready.hasBuildResult)
                self.assertIn(expected, controller.notice)

    def test_finished_build_uses_cross_desktop_path_opener(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            (source / "game.apk").write_bytes(b"apk")
            opened: list[Path] = []
            controller = AppController(
                analyzer=ImmediateAnalyzer(),
                preflight_service=AutomaticPreflight(tools_ready=True),
                build_engine=ImmediateBuilder(),
                path_opener=lambda path: not opened.append(path),
                paths=AppPaths(data=root / "data", cache=root / "cache"),
            )

            controller.chooseFolderPath(str(source))
            self._wait_until(lambda: controller.canBuild)
            controller.requestBuild()
            self._wait_until(lambda: controller.buildActionLabel == "Open finished folder")
            controller.requestBuild()

            self.assertEqual(opened, [Path(controller.outputFolder)])

    def test_analysis_and_build_complete_without_blocking_the_ui_thread(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            (source / "game.apk").write_bytes(b"apk")
            controller = AppController(
                analyzer=ImmediateAnalyzer(),
                preflight_service=AutomaticPreflight(tools_ready=True),
                build_engine=ImmediateBuilder(),
                paths=AppPaths(data=root / "data", cache=root / "cache"),
            )

            controller.chooseFolder(QUrl.fromLocalFile(str(source)))
            self._wait_until(lambda: controller.canBuild)
            controller.requestBuild()
            self._wait_until(lambda: controller.buildActionLabel == "Open finished folder")

            self.assertEqual(controller.sourcePackage, "com.example.game")
            self.assertEqual(controller.packageId, "com.mr.example.game")
            self.assertIn("built, signed", controller.notice)
            self.assertFalse(controller.showRenameThanks)
            controller.setPackageId("com.test.example.game")
            self._wait_until(lambda: controller.canBuild)
            controller.requestBuild()
            controller.useNumberedOutput()
            self._wait_until(lambda: controller.showRenameThanks)

    def test_repaired_tools_retry_the_selected_apk(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "game.apk"
            source.write_bytes(b"apk")
            analyzer = ImmediateAnalyzer()
            controller = AppController(
                analyzer=analyzer, paths=AppPaths(data=root / "data", cache=root / "cache")
            )
            with patch.object(
                analyzer, "analyze", side_effect=RuntimeError("Apktool is missing")
            ):
                controller.chooseFolder(QUrl.fromLocalFile(str(source)))
                self._wait_until(lambda: controller.noticeTone == "error")
            self.assertFalse(controller.tutorialSourceReady)
            controller.refreshToolchainState(retry_analysis=True)
            self._wait_until(lambda: controller.tutorialSourceReady)
            self.assertEqual(Path(controller.apkPath), source.resolve())

    def test_onboarding_choices_and_rename_threshold_persist(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = AppPaths(data=root / "data", cache=root / "cache")
            controller = AppController(paths=paths)
            self.assertTrue(controller.showTutorialPrompt)
            controller.markTutorialPromptShown()
            controller.record_successful_rename("com.example.game", "com.example.game")
            controller.record_successful_rename("com.example.game", "com.dev.example.game")
            controller = AppController(paths=paths)
            self.assertFalse(controller.showTutorialPrompt)
            self.assertFalse(controller.showRenameThanks)
            controller.record_successful_rename("com.example.game", "com.qa.example.game")
            self.assertTrue(controller.showRenameThanks)
            controller.dismissRenameThanks()
            controller = AppController(paths=paths)
            self.assertFalse(controller.showRenameThanks)

    def test_selected_finished_folder_installs_apk_and_obbs_as_one_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            finished = root / "finished"
            obb_folder = finished / "com.example.game"
            obb_folder.mkdir(parents=True)
            (finished / "game.apk").write_bytes(b"apk")
            (obb_folder / "main.42.com.example.game.obb").write_bytes(b"obb")
            (finished / "release.manifest").write_text(
                "Game Name;Release Name;Package Name;Version Code\n"
                "Example;Example;com.example.game;42\n",
                encoding="utf-8",
            )
            installer = ImmediateBundleInstaller()
            controller = AppController(
                bundle_installer=installer,
                paths=AppPaths(data=root / "data", cache=root / "cache"),
            )
            controller._apply_device_snapshot(
                DeviceSnapshot(True, "connected", "QUEST123", "Quest 3", 1_000_000)
            )

            controller.installFinishedFolder(QUrl.fromLocalFile(str(finished)))
            self._wait_until(lambda: "Install verified" in controller.notice)

            self.assertIsNotNone(installer.installed)
            assert installer.installed is not None
            self.assertEqual(installer.installed.package_name, "com.example.game")
            self.assertEqual(len(installer.installed.obbs), 1)

    def test_finished_folder_install_is_disabled_until_a_quest_is_connected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            controller = AppController(
                bundle_installer=ImmediateBundleInstaller(),
                paths=AppPaths(data=root / "data", cache=root / "cache"),
            )

            self.assertFalse(controller.canInstallFolder)

            controller._apply_device_snapshot(
                DeviceSnapshot(True, "connected", "QUEST123", "Quest 3", 1_000_000)
            )

            self.assertTrue(controller.canInstallFolder)

    def test_cleanup_removes_only_the_folder_that_was_verified_and_installed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            (source / "game.apk").write_bytes(b"apk")
            installer = ImmediateBundleInstaller()
            controller = AppController(
                analyzer=ImmediateAnalyzer(),
                preflight_service=AutomaticPreflight(tools_ready=True),
                build_engine=ImmediateBuilder(),
                bundle_installer=installer,
                paths=AppPaths(data=root / "data", cache=root / "cache"),
            )
            controller._apply_device_snapshot(
                DeviceSnapshot(True, "connected", "QUEST123", "Quest 3", 1_000_000)
            )
            controller.setSetting("delete_source_after_install", True)
            controller.chooseFolder(QUrl.fromLocalFile(str(source)))
            self._wait_until(lambda: controller.canBuild)
            controller.requestBuild()
            self._wait_until(lambda: controller.canInstallBuilt)
            finished = Path(controller.outputFolder)

            controller.installBuiltFolder()
            self._wait_until(lambda: not finished.exists())

            self.assertTrue(source.exists())
            self.assertFalse(finished.exists())
            self._wait_until(lambda: "Cleaned up installed folder" in controller.activityText)
            self.assertIn("deleted", controller.notice)

    def test_replace_source_and_install_cleanup_can_both_be_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            (source / "game.apk").write_bytes(b"apk")
            paths = AppPaths(data=root / "data", cache=root / "cache")
            store = JsonSettingsStore(paths.settings_file)
            controller = AppController(paths=paths, settings_store=store)
            confirmations: list[bool] = []
            controller.replaceSourceConfirmationRequested.connect(
                lambda: confirmations.append(True)
            )
            controller.setSetting("copy_obbs", False)
            controller.setSetting("delete_source_after_install", True)
            controller.chooseFolderPath(str(source))

            self._wait_until(lambda: controller.hasBundle)
            controller.requestReplaceSource(True)

            self.assertEqual(confirmations, [True])
            self.assertFalse(controller.settings["replaceSourceAfterBuild"])
            controller.confirmReplaceSource()

            saved = store.load()
            self.assertTrue(saved.replace_source_after_build)
            self.assertTrue(saved.delete_source_after_install)
            self.assertTrue(saved.copy_obbs)
            self.assertEqual(controller.outputFolder, str(source.resolve()))

    def _install_fixture(self, root: Path) -> tuple[AppController, Mock, BundleDraft]:
        installer = Mock()
        controller = AppController(
            bundle_installer=installer,
            paths=AppPaths(data=root / "data", cache=root / "cache"),
        )
        controller._apply_device_snapshot(DeviceSnapshot(True, serial="A"))
        folder = root / "first"
        folder.mkdir()
        apk = folder / "game.apk"
        apk.write_bytes(b"apk")
        obb = folder / "main.1.com.example.first.obb"
        obb.write_bytes(b"obb")
        return controller, installer, BundleDraft(
            folder, apk, (obb,), package_name="com.example.first"
        )

    def test_downgrade_cancel_and_headset_switch_do_not_install(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            controller, installer, bundle = self._install_fixture(Path(temporary))
            installer.install_bundle.side_effect = InstalledPackageConflict(
                bundle.package_name, ("48", "47")
            )
            prompts = []
            controller.downgradeRequested.connect(lambda *args: prompts.append(args))
            controller._start_bundle_install(bundle)
            self._wait_until(lambda: bool(prompts))
            self.assertEqual(prompts[0], (bundle.package_name, "48", "47"))
            controller.cancelPackageInstall()
            controller.continuePackageInstall()
            installer.install_bundle.assert_called_once()
            controller._start_bundle_install(bundle)
            self._wait_until(lambda: len(prompts) == 2)
            controller._apply_device_snapshot(DeviceSnapshot(True, serial="B"))
            controller.continuePackageInstall()
            self.assertEqual(installer.install_bundle.call_count, 2)
            installer.uninstall_package.assert_not_called()

    def test_replacement_confirmation_cannot_follow_a_headset_switch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            controller, installer, bundle = self._install_fixture(Path(temporary))
            installer.install_bundle.side_effect = BundleInstallError(
                "Version downgrade", downgrade=True
            )
            controller._start_bundle_install(bundle)
            self._wait_until(lambda: controller._uninstall_candidate is not None)
            controller._apply_device_snapshot(DeviceSnapshot(True, serial="B"))
            controller.confirmUninstallAndReinstall()
            self._wait_until(lambda: not controller.isBusy)
            installer.uninstall_package.assert_not_called()
            self.assertIn("Quest changed", controller.notice)

    def test_missing_replacement_files_never_trigger_uninstall(self) -> None:
        for missing in ("apk", "obb"):
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as temporary:
                controller, installer, bundle = self._install_fixture(Path(temporary))
                installer.install_bundle.side_effect = BundleInstallError(
                    "Version downgrade", downgrade=True
                )
                controller._start_bundle_install(bundle)
                self._wait_until(lambda c=controller: c._uninstall_candidate is not None)
                (bundle.apk if missing == "apk" else bundle.obbs[0]).unlink()
                controller.confirmUninstallAndReinstall()
                self._wait_until(lambda c=controller: not c.isBusy)
                installer.uninstall_package.assert_not_called()
                self.assertIn("missing", controller.notice)

    def test_new_install_does_not_clean_up_a_previous_failed_game(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            controller, installer, first = self._install_fixture(root)
            folder = root / "second"
            folder.mkdir()
            apk = folder / "game.apk"
            apk.write_bytes(b"second")
            second = BundleDraft(folder, apk, package_name="com.example.second")
            installer.install_bundle.side_effect = [
                BundleInstallError("failed", failed_obbs=first.obbs, apk_installed=True),
                BundleInstallResult(second.package_name, apk, (), True),
            ]
            with patch.object(controller, "_delete_source_after_verified_install") as cleanup:
                controller._start_bundle_install(first)
                self._wait_until(lambda: controller.canRetryObbs)
                controller._start_bundle_install(second)
                self._wait_until(lambda: cleanup.called)
                self.assertEqual(cleanup.call_args.args[0].root, folder)
                self.assertFalse(controller.canRetryObbs)

    def test_completed_install_records_original_serial_after_switch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            controller, installer, bundle = self._install_fixture(Path(temporary))
            library = Mock()
            library.profile_for_target.return_value = None
            library.record_install.return_value = None
            controller._library_controller = library
            installer.install_bundle.return_value = BundleInstallResult(
                bundle.package_name, bundle.apk, (), True
            )
            controller._start_bundle_install(bundle)
            controller._apply_device_snapshot(DeviceSnapshot(True, serial="B"))
            self._wait_until(lambda: library.record_install.called)
            self.assertEqual(library.record_install.call_args.args[2], "A")

    def test_failed_obb_transfer_can_retry_without_starting_a_new_install(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            finished = root / "finished"
            obb_folder = finished / "com.example.game"
            obb_folder.mkdir(parents=True)
            (finished / "game.apk").write_bytes(b"apk")
            (obb_folder / "main.42.com.example.game.obb").write_bytes(b"obb")
            (finished / "release.manifest").write_text(
                "Game Name;Release Name;Package Name;Version Code\n"
                "Example;Example;com.example.game;42\n",
                encoding="utf-8",
            )
            installer = RetryBundleInstaller()
            controller = AppController(
                bundle_installer=installer,
                paths=AppPaths(data=root / "data", cache=root / "cache"),
            )
            controller._apply_device_snapshot(
                DeviceSnapshot(True, "connected", "QUEST123", "Quest 3", 1_000_000)
            )

            controller.installFinishedFolder(QUrl.fromLocalFile(str(finished)))
            self._wait_until(lambda: controller.canRetryObbs)
            original = controller._device
            controller._apply_device_snapshot(
                DeviceSnapshot(True, "connected", "OTHER", "Quest 2", 1_000_000)
            )
            controller.retryFailedObbs()
            self.assertIn("selected Quest changed", controller.notice)
            self.assertEqual(installer.retry_count, 0)
            self.assertTrue(controller.canRetryObbs)
            controller._apply_device_snapshot(original)
            controller.retryFailedObbs()
            self._wait_until(lambda: "Install verified" in controller.notice)

            self.assertEqual(installer.retry_count, 1)
            self.assertFalse(controller.canRetryObbs)

    def test_install_is_blocked_when_the_bundle_will_not_fit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            finished = root / "finished"
            finished.mkdir()
            (finished / "game.apk").write_bytes(b"larger than one byte")
            (finished / "release.manifest").write_text(
                "Game Name;Release Name;Package Name;Version Code\n"
                "Example;Example;com.example.game;42\n",
                encoding="utf-8",
            )
            installer = ImmediateBundleInstaller()
            controller = AppController(
                bundle_installer=installer,
                paths=AppPaths(data=root / "data", cache=root / "cache"),
            )
            controller._apply_device_snapshot(
                DeviceSnapshot(True, "connected", "QUEST123", "Quest 3", 1)
            )

            controller.installFinishedFolder(QUrl.fromLocalFile(str(finished)))

            self.assertIsNone(installer.installed)
            self.assertIn("only has 1 B free", controller.notice)

    def test_existing_package_requires_confirmation_before_install_continues(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            finished = root / "finished"
            finished.mkdir()
            (finished / "game.apk").write_bytes(b"apk")
            (finished / "release.manifest").write_text(
                "Game Name;Release Name;Package Name;Version Code\n"
                "Example;Example;com.example.game;42\n",
                encoding="utf-8",
            )
            installer = ConflictBundleInstaller()
            controller = AppController(
                bundle_installer=installer,
                paths=AppPaths(data=root / "data", cache=root / "cache"),
            )
            controller._apply_device_snapshot(
                DeviceSnapshot(True, "connected", "QUEST123", "Quest 3", 1_000_000)
            )
            requested: list[str] = []
            controller.packageConflictRequested.connect(requested.append)

            controller.installFinishedFolder(QUrl.fromLocalFile(str(finished)))
            self._wait_until(lambda: bool(requested))
            self.assertFalse(installer.confirmed)
            controller.continuePackageInstall()
            self._wait_until(
                lambda: installer.confirmed and "Install verified" in controller.notice
            )

            self.assertEqual(requested, ["com.example.game"])
            self.assertIn("Install verified", controller.notice)

    def test_manual_key_backup_and_restore_still_work_without_reminders(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            (source / "game.apk").write_bytes(b"apk")
            signing = root / "data" / "signing"
            signing.mkdir(parents=True)
            (signing / "quest-renamer.p12").write_bytes(b"current")
            (signing / "identity.json").write_text(
                json.dumps({"alias": "quest-renamer", "password": "secret"}),
                encoding="utf-8",
            )
            manager = SigningIdentityManager(signing)
            controller = AppController(
                analyzer=ImmediateAnalyzer(),
                preflight_service=AutomaticPreflight(tools_ready=True),
                build_engine=ImmediateBuilder(),
                signing_manager=manager,
                paths=AppPaths(data=root / "data", cache=root / "cache"),
            )
            controller.chooseFolder(QUrl.fromLocalFile(str(source)))
            self._wait_until(lambda: controller.canBuild)

            controller.requestBuild()
            self._wait_until(lambda: controller.hasBuildResult)
            backup_parent = root / "backups"
            backup_parent.mkdir()
            controller.backupSigningKey(QUrl.fromLocalFile(str(backup_parent)))
            self._wait_until(
                lambda: manager.state().backed_up and controller.canRestoreSigningKey
            )

            backup = next(backup_parent.iterdir())
            confirmations: list[str] = []
            controller.signingRestoreConfirmationRequested.connect(confirmations.append)
            controller.restoreSigningKey(QUrl.fromLocalFile(str(backup)))
            self._wait_until(lambda: bool(confirmations))
            self.assertEqual(confirmations, [str(backup.resolve())])
            controller.confirmSigningKeyRestore()
            self._wait_until(lambda: "Signing identity restored" in controller.notice)

            self.assertIn("Signing identity restored", controller.notice)

    def test_existing_output_offers_a_numbered_folder_without_blocking_build(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            (source / "game.apk").write_bytes(b"apk")
            existing = root / "source - Renamed"
            existing.mkdir()
            (existing / "keep.txt").write_text("existing", encoding="utf-8")
            controller = AppController(
                analyzer=ImmediateAnalyzer(),
                preflight_service=AutomaticPreflight(tools_ready=True),
                build_engine=ImmediateBuilder(),
                paths=AppPaths(data=root / "data", cache=root / "cache"),
            )
            prompts: list[tuple[str, str]] = []
            controller.outputConflictRequested.connect(
                lambda current, alternative: prompts.append((current, alternative))
            )

            controller.chooseFolderPath(str(source))
            self._wait_until(lambda: controller.canBuild)
            moved = root / "moved-output"
            existing.rename(moved)
            self.assertTrue(controller.canBuild)
            self.assertTrue(controller.canRecheckBuild)
            controller.recheckBuild()
            self._wait_until(lambda: controller.canBuild)
            self.assertFalse(controller.canRecheckBuild)
            moved.rename(existing)
            controller.requestBuild()

            self.assertEqual(len(prompts), 1)
            self.assertEqual(Path(prompts[0][0]).resolve(), existing.resolve())
            self.assertTrue(prompts[0][1].endswith("source - Renamed (2)"))
            self.assertEqual((existing / "keep.txt").read_text(encoding="utf-8"), "existing")

            controller.useNumberedOutput()
            self._wait_until(lambda: controller.buildActionLabel == "Open finished folder")
            self.assertTrue(
                (root / "source - Renamed (2)" / "com.dev.example.game.apk").is_file()
            )

    def test_existing_output_replacement_is_deferred_to_builder(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            (source / "game.apk").write_bytes(b"apk")
            existing = root / "source - Renamed"
            existing.mkdir()
            (existing / "old.txt").write_text("old", encoding="utf-8")
            trashed = root / "trashed-output"

            def trash(path: Path) -> None:
                path.rename(trashed)

            class ReplacementBuilder(ImmediateBuilder):
                def build(self, request: BuildRequest, **kwargs: object) -> BuildResult:
                    if not request.replace_output or not (existing / "old.txt").is_file():
                        raise AssertionError("The existing output must reach the builder")
                    trash(existing)
                    return super().build(request, **kwargs)

            controller = AppController(
                analyzer=ImmediateAnalyzer(),
                preflight_service=AutomaticPreflight(tools_ready=True),
                build_engine=ReplacementBuilder(),
                move_to_trash=trash,
                paths=AppPaths(data=root / "data", cache=root / "cache"),
            )
            controller.chooseFolderPath(str(source))
            self._wait_until(lambda: controller.canBuild)
            controller.requestBuild()
            controller.replaceExistingOutput()
            self._wait_until(lambda: controller.buildActionLabel == "Open finished folder")

            self.assertEqual((trashed / "old.txt").read_text(encoding="utf-8"), "old")
            self.assertTrue((existing / "com.dev.example.game.apk").is_file())

    def test_default_key_folder_backs_up_after_build_and_reports_location(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            (source / "game.apk").write_bytes(b"apk")
            signing = root / "data" / "signing"
            signing.mkdir(parents=True)
            (signing / "quest-renamer.p12").write_bytes(b"current")
            (signing / "identity.json").write_text(
                json.dumps({"alias": "quest-renamer", "password": "secret"}),
                encoding="utf-8",
            )
            backup_parent = root / "backups"
            backup_parent.mkdir()
            paths = AppPaths(data=root / "data", cache=root / "cache")
            settings_store = JsonSettingsStore(paths.settings_file)
            settings_store.save(AppSettings(key_backup_folder=str(backup_parent)))
            manager = SigningIdentityManager(signing)
            controller = AppController(
                analyzer=ImmediateAnalyzer(),
                preflight_service=AutomaticPreflight(tools_ready=True),
                build_engine=ImmediateBuilder(),
                signing_manager=manager,
                settings_store=settings_store,
                paths=paths,
            )
            completed: list[str] = []
            controller.signingBackupCompletedRequested.connect(completed.append)

            controller.chooseFolderPath(str(source))
            self._wait_until(lambda: controller.canBuild)
            controller.requestBuild()
            self._wait_until(lambda: bool(completed))

            self.assertTrue(manager.state().backed_up)
            self.assertEqual(Path(completed[0]).parent.resolve(), backup_parent.resolve())
            self.assertEqual(controller.settings["keyBackupFolder"], str(backup_parent))

    def test_old_output_cleanup_requires_report_then_moves_folder_to_trash(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "old-output"
            output.mkdir()
            apk = output / "com.example.game.dev.apk"
            apk.write_bytes(b"apk")
            (output / "quest-renamer-report.json").write_text(
                json.dumps(
                    {
                        "application": {
                            "name": "Quest APK Renamer",
                            "version": "1.4.0",
                        },
                        "packages": {"output": "com.example.game.dev"},
                        "apk": {"name": apk.name},
                    }
                ),
                encoding="utf-8",
            )
            trash = root / "trash"
            trash.mkdir()

            def move_to_trash(path: Path) -> None:
                shutil.move(str(path), trash / path.name)

            controller = AppController(
                paths=AppPaths(data=root / "data", cache=root / "cache"),
                move_to_trash=move_to_trash,
            )
            confirmations: list[tuple[str, str, str]] = []
            controller.outputCleanupConfirmationRequested.connect(
                lambda path, size, package: confirmations.append((path, size, package))
            )

            controller.requestOldOutputCleanup(QUrl.fromLocalFile(str(output)))
            self.assertEqual(confirmations[0][2], "com.example.game.dev")
            controller.confirmOldOutputCleanup()
            self._wait_until(lambda: "moved to Trash" in controller.notice)

            self.assertTrue((trash / "old-output").is_dir())
            self.assertIn("moved to Trash", controller.notice)

    def test_log_export_saves_a_readable_copy(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            controller = AppController(paths=AppPaths(data=root / "data", cache=root / "cache"))
            destination = root / "exported" / "support.log"

            controller.exportLog(QUrl.fromLocalFile(str(destination)))

            text = destination.read_text(encoding="utf-8")
            self.assertIn("[APP] Session started", text)
            self.assertIn("Version:", text)

    def _wait_until(self, condition: object) -> None:
        deadline = time.monotonic() + 2
        while not condition():  # type: ignore[operator]
            self.application.processEvents()
            if time.monotonic() >= deadline:
                self.fail("Timed out waiting for an asynchronous controller result.")
            time.sleep(0.005)


if __name__ == "__main__":
    unittest.main()
