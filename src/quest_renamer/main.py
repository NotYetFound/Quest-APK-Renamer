"""Application entry point."""

from __future__ import annotations

import os
import sys
from collections.abc import MutableMapping
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QLockFile, QTimer, QUrl
from PySide6.QtGui import QFont, QIcon
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuick import QQuickWindow
from PySide6.QtQuickControls2 import QQuickStyle
from PySide6.QtWidgets import QApplication, QMessageBox, QSystemTrayIcon

from quest_renamer import __version__
from quest_renamer.infrastructure.activity_log import ActivityLog
from quest_renamer.infrastructure.adb_device import AdbDeviceService
from quest_renamer.infrastructure.adb_installer import AdbApkInstaller
from quest_renamer.infrastructure.apk_analyzer import ApktoolAnalyzer
from quest_renamer.infrastructure.apk_build_engine import StagedApkBuildEngine
from quest_renamer.infrastructure.apk_verification import InstallGuard
from quest_renamer.infrastructure.app_paths import build_workspace_root, platform_app_paths
from quest_renamer.infrastructure.detailed_apk_inspector import FullDecodeApkInspector
from quest_renamer.infrastructure.github_releases import (
    GitHubReleaseChecker,
    load_update_channel,
)
from quest_renamer.infrastructure.legacy_identity import (
    MIGRATION_ERROR_NAME,
    LegacyIdentityMigrationError,
    migrate_legacy_signing_identity,
)
from quest_renamer.infrastructure.library_store import GameLibraryStore
from quest_renamer.infrastructure.local_bundles import LocalBundleInspector
from quest_renamer.infrastructure.older_firmware_patch import verified_older_firmware_asset
from quest_renamer.infrastructure.quest_identity_store import QuestIdentityStore
from quest_renamer.infrastructure.settings_store import JsonSettingsStore
from quest_renamer.infrastructure.signing_backup import SigningIdentityManager
from quest_renamer.infrastructure.signing_identity import PendingKeys
from quest_renamer.infrastructure.tool_manager import PinnedToolManager
from quest_renamer.infrastructure.toolchain import (
    Toolchain,
    load_tool_catalog,
    resolve_toolchain,
)
from quest_renamer.infrastructure.trash import move_to_trash
from quest_renamer.presentation.app_controller import AppController
from quest_renamer.presentation.bulk_controller import BulkController
from quest_renamer.presentation.desktop import Desktop
from quest_renamer.presentation.file_dialog_controller import FileDialogController
from quest_renamer.presentation.inspector_controller import InspectorController
from quest_renamer.presentation.library_controller import LibraryController
from quest_renamer.presentation.tool_controller import ToolController
from quest_renamer.presentation.update_controller import UpdateController
from quest_renamer.services.preflight import AutomaticPreflight


def initial_folder(arguments: list[str]) -> Path | None:
    """Return the first existing folder passed by a launcher or file association."""
    for value in arguments:
        if value.startswith("-"):
            continue
        candidate = Path(value).expanduser()
        if candidate.is_dir():
            return candidate.resolve()
    return None


def argument_value(arguments: list[str], name: str) -> str:
    """Return one developer CLI option value without introducing a parser dependency."""
    try:
        index = arguments.index(name)
    except ValueError:
        return ""
    return arguments[index + 1] if index + 1 < len(arguments) else ""


def package_resource_root(
    *,
    module_file: Path | None = None,
    frozen_root: Path | None = None,
) -> Path:
    """Resolve package data in source installs and PyInstaller onedir bundles."""
    if frozen_root is not None:
        return frozen_root / "quest_renamer"
    return (module_file or Path(__file__)).resolve().parent


def configure_packaged_rendering(
    *,
    platform_name: str,
    frozen: bool,
    environment: MutableMapping[str, str] | None = None,
) -> None:
    """Use Qt's dependable software scene graph in packaged Linux apps.

    Some Wayland and driver combinations cannot create the OpenGL context selected
    by Qt Quick. That failure happens before a window can be shown. The dashboard
    is lightweight enough for Qt's software scene graph, and an explicit
    environment override still wins.
    """
    if not frozen or not platform_name.startswith("linux"):
        return
    target = os.environ if environment is None else environment
    target.setdefault("QT_QUICK_BACKEND", "software")


def older_firmware_patch_candidates(
    package_root: Path,
    data_root: Path,
    *,
    override: str = "",
) -> tuple[Path, ...]:
    """Return supported packaged, source-tree, and repaired loader locations."""
    candidates: list[Path] = []
    if override:
        candidates.append(Path(override).expanduser())
    candidates.extend(
        (
            package_root / "tools" / "libovrplatformloader.so",
            package_root
            / "assets"
            / "patches"
            / "ovrplatform"
            / "libovrplatformloader.so",
            data_root / "tools" / "libovrplatformloader.so",
        )
    )
    return tuple(candidates)


def support_tool_summary(
    package_root: Path,
    toolchain: Toolchain,
    *,
    older_firmware_ready: bool,
) -> str:
    catalog = load_tool_catalog(package_root / "resources" / "toolchain.json")
    return "; ".join(
        (
            f"Apktool {catalog['apktool'].version} "
            f"({'ready' if toolchain.apktool else 'missing'})",
            f"APK signer {catalog['uber_apk_signer'].version} "
            f"({'ready' if toolchain.signer else 'missing'})",
            f"Event Horizon {catalog['older_firmware_patch'].version} "
            f"({'ready' if older_firmware_ready else 'missing'})",
            f"Java {'ready' if toolchain.java else 'missing'}",
            f"keytool {'ready' if toolchain.keytool else 'missing'}",
        )
    )


def main() -> int:
    QCoreApplication.setOrganizationName("Quest APK Renamer")
    QCoreApplication.setApplicationName("Quest APK Renamer")
    QCoreApplication.setApplicationVersion(__version__)

    # The packaged QML set deliberately includes only the Basic control style.
    # Use it consistently on every desktop while still allowing an explicit
    # developer override before startup. Don't export our style to host apps
    # launched by the file manager integration.
    if "QT_QUICK_CONTROLS_STYLE" not in os.environ:
        QQuickStyle.setStyle("Basic")

    arguments = sys.argv[1:]
    smoke_test = "--smoke-test" in arguments
    screenshot_value = argument_value(arguments, "--capture-screenshot")
    screenshot_path = Path(screenshot_value).expanduser() if screenshot_value else None
    screenshot_page_value = argument_value(arguments, "--screenshot-page")
    try:
        screenshot_page = max(0, min(4, int(screenshot_page_value or "0")))
    except ValueError:
        screenshot_page = 0
    launch_folder = initial_folder(arguments)
    frozen = getattr(sys, "_MEIPASS", None)
    configure_packaged_rendering(
        platform_name=sys.platform,
        frozen=isinstance(frozen, str),
    )
    app = QApplication(sys.argv)
    # Use desktop glyph rasterization without snapping horizontal advances.
    QQuickWindow.setTextRenderType(QQuickWindow.TextRenderType.NativeTextRendering)
    font = app.font()
    font.setHintingPreference(QFont.HintingPreference.PreferVerticalHinting)
    # Grayscale edges also work on scaled displays and non-RGB pixel layouts.
    font.setStyleStrategy(font.styleStrategy() | QFont.StyleStrategy.NoSubpixelAntialias)
    app.setFont(font)
    package_root = package_resource_root(
        frozen_root=Path(frozen) if isinstance(frozen, str) else None
    )
    paths = platform_app_paths()
    paths.data.mkdir(parents=True, exist_ok=True)
    instance_lock = QLockFile(str(paths.data / "application.lock"))
    instance_lock.setStaleLockTime(0)
    if not instance_lock.tryLock(0):
        if not smoke_test and screenshot_path is None:
            QMessageBox.information(
                None, "Quest APK Renamer",
                "Could not lock the app data folder. Close any other copy of "
                "Quest APK Renamer and check folder permissions.",
            )
        return 1
    toolchain = resolve_toolchain(
        resource_root=package_root,
        executable=Path(sys.executable),
        data_root=paths.data,
    )
    patch_candidates = older_firmware_patch_candidates(
        package_root,
        paths.data,
        override=os.environ.get("QAR_OLDER_FIRMWARE_PATCH", ""),
    )
    older_firmware_asset = next(
        (
            verified
            for candidate in patch_candidates
            if (verified := verified_older_firmware_asset(candidate)) is not None
        ),
        None,
    )
    icon = package_root / "assets" / "app-icon.svg"
    if icon.is_file():
        app.setWindowIcon(QIcon(str(icon)))

    engine = QQmlApplicationEngine()
    inspector = LocalBundleInspector(paths.cache / "imports")
    analyzer = ApktoolAnalyzer(
        toolchain,
        signer_registry=package_root / "resources" / "known-signers.json",
    )
    build_root = build_workspace_root(paths.cache / "build")
    preflight = AutomaticPreflight(
        tools_ready=toolchain.build_ready,
        unsigned_ready=toolchain.analysis_ready,
        tool_problems=toolchain.problems,
        cache_root=build_root,
    )
    settings_store = JsonSettingsStore(paths.settings_file)
    activity_log = ActivityLog(paths.log_file)
    signing_root = paths.data / "signing"
    library_store = GameLibraryStore(paths.library_file)

    def log_migration(message: str) -> None:
        activity_log.append(message)

    try:
        migrate_legacy_signing_identity(
            paths.data,
            signing_root,
            toolchain.keytool,
            log=log_migration,
        )
    except LegacyIdentityMigrationError as exc:
        activity_log.append_event(
            "ERROR",
            "Legacy signing-key migration failed",
            (("Reason", str(exc)),),
        )
        try:
            signing_root.mkdir(parents=True, exist_ok=True)
            (signing_root / MIGRATION_ERROR_NAME).write_text(str(exc) + "\n", encoding="utf-8")
        except OSError:
            return 1
    device_service = AdbDeviceService(
        resource_root=package_root,
        executable=Path(sys.executable),
    )
    identity_store = QuestIdentityStore(
        paths.cache / "device-identities",
        resource_root=package_root,
        executable=Path(sys.executable),
    )
    # A new key stays here only until the headset is confirmed to have it.
    pending_signing = paths.cache / "pending-signing"
    library_controller = LibraryController(
        library_store,
        signing_root=signing_root,
        installed_apps=device_service.installed_apps,
        device_identities=identity_store,
        pending_keys=PendingKeys(pending_signing),
        parent=engine,
    )
    installer = AdbApkInstaller(
        guard=InstallGuard(
            analyzer, library_controller.install_profile, identity_store.save,
            library_controller.wait_for_inventory, identity_store.cached,
        ),
        receipt_root=paths.data / "transfer-receipts",
        resource_root=package_root,
        executable=Path(sys.executable),
    )
    build_engine = StagedApkBuildEngine(
        toolchain,
        verifier=analyzer,
        signing_root=pending_signing,
        cache_root=paths.cache / "build",
        older_firmware_asset=older_firmware_asset,
        move_to_trash=move_to_trash,
        recovery_record=paths.build_recovery_file,
    )
    controller = AppController(
        inspector=inspector,
        analyzer=analyzer,
        preflight_service=preflight,
        build_engine=build_engine,
        bundle_installer=installer,
        signing_manager=SigningIdentityManager(
            signing_root,
            keytool=toolchain.keytool,
        ),
        older_firmware_asset_available=older_firmware_asset is not None,
        device_service=device_service,
        settings_store=settings_store,
        activity_log=activity_log,
        move_to_trash=move_to_trash,
        paths=paths,
        support_tool_summary=support_tool_summary(
            package_root,
            toolchain,
            older_firmware_ready=older_firmware_asset is not None,
        ),
        library_controller=library_controller,
        parent=engine,
    )
    for warning in (settings_store.warning, library_store.warning):
        controller.report_startup_warning(warning)
    detailed_inspector = FullDecodeApkInspector(
        toolchain,
        signer_registry=package_root / "resources" / "known-signers.json",
        temporary_root=paths.cache / "inspector",
        framework_root=paths.cache / "build" / "apktool-framework",
    )
    inspector_controller = InspectorController(
        detailed_inspector,
        parent=engine,
    )

    def activate_repaired_tools() -> None:
        nonlocal toolchain, older_firmware_asset
        analysis_was_ready = toolchain.analysis_ready
        toolchain = resolve_toolchain(
            resource_root=package_root,
            executable=Path(sys.executable),
            data_root=paths.data,
        )
        analyzer.toolchain = toolchain
        build_engine.toolchain = toolchain
        detailed_inspector.toolchain = toolchain
        older_firmware_asset = verified_older_firmware_asset(
            paths.data / "tools" / "libovrplatformloader.so"
        )
        build_engine.older_firmware_asset = older_firmware_asset
        controller.set_older_firmware_asset_available(older_firmware_asset is not None)
        controller.setSupportToolSummary(
            support_tool_summary(
                package_root,
                toolchain,
                older_firmware_ready=older_firmware_asset is not None,
            )
        )
        preflight.tools_ready = toolchain.build_ready
        preflight.unsigned_ready = toolchain.analysis_ready
        preflight.tool_problems = toolchain.problems
        controller.refreshToolchainState(
            retry_analysis=not analysis_was_ready and toolchain.analysis_ready
        )

    tool_controller = ToolController(
        PinnedToolManager(
            catalog_path=package_root / "resources" / "toolchain.json",
            resource_root=package_root,
            data_root=paths.data,
        ),
        activate_tools=activate_repaired_tools,
        parent=engine,
    )
    file_dialog_controller = FileDialogController(parent=engine)
    update_controller = UpdateController(
        GitHubReleaseChecker(
            load_update_channel(package_root / "resources" / "update-channel.json"),
            app_version=__version__,
        ),
        current_version=__version__,
        preferences=controller.update_preferences,
        save_dismissal=controller.dismiss_update_version,
        parent=engine,
    )

    bulk_controller = BulkController(
        inspector=inspector,
        analyzer=analyzer,
        preflight_service=preflight,
        build_engine=build_engine,
        bundle_installer=installer,
        settings_store=settings_store,
        device_snapshot=controller.current_device,
        external_busy=lambda: (
            controller.has_active_work()
            or inspector_controller.has_active_work()
            or tool_controller.has_active_work()
        ),
        move_to_trash=move_to_trash,
        record_build=library_controller.record_build,
        record_install=library_controller.record_install,
        parent=engine,
    )
    controller.set_external_busy_provider(
        lambda: (
            bulk_controller.has_active_work()
            or inspector_controller.has_active_work()
            or tool_controller.has_active_work()
        )
    )
    inspector_controller.set_external_busy_provider(
        lambda: (
            controller.has_active_work()
            or bulk_controller.has_active_work()
            or tool_controller.has_active_work()
        )
    )
    tool_controller.set_external_busy_provider(
        lambda: (
            controller.has_active_work()
            or bulk_controller.has_active_work()
            or inspector_controller.has_active_work()
        )
    )
    bulk_controller.busyChanged.connect(controller.refreshExternalBusy)
    bulk_controller.renameSucceeded.connect(controller.record_successful_rename)
    inspector_controller.busyChanged.connect(controller.refreshExternalBusy)
    tool_controller.busyChanged.connect(controller.refreshExternalBusy)
    bulk_controller.busyChanged.connect(tool_controller.refreshExternalBusy)
    inspector_controller.busyChanged.connect(tool_controller.refreshExternalBusy)
    bulk_controller.activityMessage.connect(controller.recordActivity)
    inspector_controller.activityMessage.connect(controller.recordActivity)
    tool_controller.activityMessage.connect(controller.recordActivity)
    update_controller.activityMessage.connect(controller.recordActivity)
    library_controller.activityMessage.connect(controller.recordActivity)
    controller.settingsChanged.connect(update_controller.refreshPreference)
    desktop = Desktop(
        paths.cache,
        lambda: controller.has_active_work() or bulk_controller.has_active_work(),
        build_root,
    )
    desktop.setParent(engine)
    engine.rootContext().setContextProperty("desktopActions", desktop)
    engine.rootContext().setContextProperty("appController", controller)
    engine.rootContext().setContextProperty("bulkController", bulk_controller)
    engine.rootContext().setContextProperty("inspectorController", inspector_controller)
    engine.rootContext().setContextProperty("toolController", tool_controller)
    engine.rootContext().setContextProperty("fileDialogController", file_dialog_controller)
    engine.rootContext().setContextProperty("libraryController", library_controller)
    engine.rootContext().setContextProperty("updateController", update_controller)
    engine.rootContext().setContextProperty("appVersion", __version__)
    engine.rootContext().setContextProperty(
        "onboardingPromptsEnabled", not smoke_test and screenshot_path is None
    )
    engine.load(QUrl.fromLocalFile(str(package_root / "qml" / "Main.qml")))
    if not engine.rootObjects():
        return 1
    root_window = engine.rootObjects()[0]
    if not smoke_test and screenshot_path is None and isinstance(root_window, QQuickWindow):
        tray = QSystemTrayIcon(app.windowIcon(), app)
        hide = QTimer(app)
        hide.setSingleShot(True)
        hide.timeout.connect(tray.hide)

        def notify(title: str, message: str) -> None:
            if (root_window.isActive() or not controller.notifications_enabled()
                    or not QSystemTrayIcon.supportsMessages()):
                return
            tray.show()
            tray.showMessage(title, message[:240])
            hide.start(15000)

        tray.messageClicked.connect(root_window.requestActivate)
        controller.jobFinished.connect(notify)
        bulk_controller.jobFinished.connect(notify)
    if screenshot_path is not None and isinstance(root_window, QQuickWindow):
        root_window.setProperty("pageIndex", screenshot_page)

        def capture_screenshot() -> None:
            assert screenshot_path is not None
            screenshot_path.parent.mkdir(parents=True, exist_ok=True)
            saved = root_window.grabWindow().save(str(screenshot_path))
            app.exit(0 if saved else 2)

        QTimer.singleShot(700, capture_screenshot)
    if launch_folder is not None:
        controller.chooseFolder(QUrl.fromLocalFile(str(launch_folder)))
    if screenshot_path is not None:
        pass
    elif smoke_test:
        QTimer.singleShot(250, app.quit)
    else:
        controller.startDeviceMonitoring()
        QTimer.singleShot(1400, update_controller.startAutomatic)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
