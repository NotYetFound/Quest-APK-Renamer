"""Small QML-facing controller; long-running work belongs in workflow services."""

from __future__ import annotations

import datetime as dt
import platform
import shutil
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from PySide6 import __version__ as pyside_version
from PySide6.QtCore import Property, QObject, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices

from quest_renamer import __version__
from quest_renamer.domain.analysis import ApkAnalysis
from quest_renamer.domain.build import BuildError, BuildResult
from quest_renamer.domain.installation import (
    BundleInstallError,
    BundleInstallResult,
    InstalledPackageConflict,
    InstallFailure,
    describe_install_failure,
)
from quest_renamer.domain.models import BuildRequest, BundleDraft, DeviceSnapshot
from quest_renamer.domain.operations import CancellationToken, OperationCancelled
from quest_renamer.domain.package_ids import package_id_error, with_tag
from quest_renamer.domain.preflight import PreflightResult
from quest_renamer.domain.signing import (
    SigningBackupResult,
    SigningIdentityAlreadyExists,
    SigningRestoreResult,
)
from quest_renamer.infrastructure.activity_log import ActivityLog
from quest_renamer.infrastructure.adb_device import (
    AdbDeviceService,
    normalize_wireless_address,
)
from quest_renamer.infrastructure.app_paths import AppPaths, platform_app_paths
from quest_renamer.infrastructure.build_recovery import (
    clear_build_recovery,
    find_finished_backups,
    read_build_recovery,
    restore_interrupted_moves,
    restore_moved_files,
)
from quest_renamer.infrastructure.desktop_open import open_local_path
from quest_renamer.infrastructure.local_bundles import (
    BundleSelectionError,
    LocalBundleInspector,
)
from quest_renamer.infrastructure.managed_outputs import (
    ManagedOutput,
    ManagedOutputError,
    inspect_managed_output,
    verify_build_inventory,
)
from quest_renamer.infrastructure.older_firmware_patch import PATCH_ID
from quest_renamer.infrastructure.settings_store import JsonSettingsStore
from quest_renamer.presentation.library_controller import LibraryController
from quest_renamer.presentation.shared import (
    format_bytes,
    local_path_from_url,
    unique_numbered_path,
    write_system_clipboard,
)
from quest_renamer.services.contracts import (
    ApkAnalyzer,
    BuildEngine,
    BundleInspector,
    BundleInstaller,
    DeviceMonitor,
    PreflightService,
    SigningManager,
)
from quest_renamer.services.preflight import default_output_folder
from quest_renamer.services.update_identity import UpdateIdentity, check_update_identity


@dataclass(frozen=True, slots=True)
class AnalysisOutcome:
    bundle: BundleDraft | None = None
    size: int = 0
    result: ApkAnalysis | None = None
    error: str = ""
    cancelled: bool = False


@dataclass(frozen=True, slots=True)
class BuildOutcome:
    result: BuildResult | None = None
    error: str = ""
    partial_output: Path | None = None


@dataclass(frozen=True, slots=True)
class InstallOutcome:
    bundle: BundleDraft
    result: BundleInstallResult | None = None
    failure: InstallFailure | None = None
    conflict_package: str = ""
    downgrade_versions: tuple[str, str] | None = None


@dataclass(frozen=True, slots=True)
class CleanupOutcome:
    source: Path
    error: str = ""
    moved_to_trash: bool = False


@dataclass(frozen=True, slots=True)
class OldOutputCleanupOutcome:
    output: ManagedOutput
    error: str = ""


@dataclass(frozen=True, slots=True)
class SigningOperationOutcome:
    action: str
    backup: SigningBackupResult | None = None
    restore: SigningRestoreResult | None = None
    source: Path | None = None
    confirmation_required: bool = False
    error: str = ""


class AppController(QObject):
    bundleChanged = Signal()
    packageIdChanged = Signal()
    noticeChanged = Signal()
    readinessChanged = Signal()
    deviceChanged = Signal()
    deviceSnapshotReady = Signal(object)
    analysisProgressReady = Signal(int, float, str)
    analysisOutcomeReady = Signal(int, object)
    sourceScanReady = Signal(int, object, object, str)
    preflightReady = Signal(int, object, str)
    buildProgressReady = Signal(int, float, str)
    buildOutcomeReady = Signal(int, object)
    partialOutputChanged = Signal()
    outputChanged = Signal()
    installProgressReady = Signal(int, float, str)
    installOutcomeReady = Signal(int, object)
    sourceCleanupReady = Signal(object)
    oldOutputCleanupReady = Signal(object)
    outputCleanupConfirmationRequested = Signal(str, str, str)
    outputConflictRequested = Signal(str, str)
    packageConflictRequested = Signal(str)
    downgradeRequested = Signal(str, str, str)
    # Emitted when the Quest refused the APK because of a signing or version
    # conflict that only an uninstall can resolve.
    uninstallSuggested = Signal(str, str)
    jobFinished = Signal(str, str)
    signingBackupCompletedRequested = Signal(str)
    signingRestoreConfirmationRequested = Signal(str)
    replaceSourceConfirmationRequested = Signal()
    signingOutcomeReady = Signal(object)
    signingChanged = Signal()
    workerLogReady = Signal(str)
    settingsChanged = Signal()
    activityChanged = Signal()
    # Progress ticks are frequent; they get their own notify so the readiness
    # bindings (which hash keys and stat folders) are not re-evaluated per tick.
    progressChanged = Signal()
    partialDiscardReady = Signal(object)
    wirelessOutcomeReady = Signal(object)

    def __init__(
        self,
        inspector: BundleInspector | None = None,
        analyzer: ApkAnalyzer | None = None,
        preflight_service: PreflightService | None = None,
        build_engine: BuildEngine | None = None,
        bundle_installer: BundleInstaller | None = None,
        signing_manager: SigningManager | None = None,
        older_firmware_asset_available: bool = False,
        device_service: DeviceMonitor | None = None,
        settings_store: JsonSettingsStore | None = None,
        activity_log: ActivityLog | None = None,
        paths: AppPaths | None = None,
        move_to_trash: Callable[[Path], None] | None = None,
        path_opener: Callable[[Path], bool] | None = None,
        support_tool_summary: str = "Not reported",
        library_controller: LibraryController | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._paths = paths or platform_app_paths()
        self._inspector = inspector or LocalBundleInspector()
        self._analyzer = analyzer
        self._preflight_service = preflight_service
        self._build_engine = build_engine
        self._bundle_installer = bundle_installer
        self._signing_manager = signing_manager
        self._older_firmware_asset_available = older_firmware_asset_available
        self._device_service = device_service or AdbDeviceService()
        self._settings_store = settings_store or JsonSettingsStore(self._paths.settings_file)
        self._activity_log = activity_log or ActivityLog(self._paths.log_file)
        self._move_to_trash = move_to_trash
        self._path_opener = path_opener or open_local_path
        self._support_tool_summary = support_tool_summary
        self._library_controller = library_controller
        if library_controller is not None:
            library_controller.changed.connect(self.readinessChanged.emit)
            library_controller.changed.connect(self._resume_after_key_check)
        self._external_busy_provider: Callable[[], bool] = lambda: False
        self._settings = self._settings_store.load()
        self._bundle: BundleDraft | None = None
        self._package_id = ""
        self._app_label = ""
        self._analysis_state = "idle"
        self._analysis_progress = 0.0
        self._analysis_message = ""
        self._analysis_token: CancellationToken | None = None
        self._analysis_generation = 0
        self._source_scanning = False
        self._bundle_size = 0
        self._analysis_started_at = 0.0
        self._analysis_log_step = ""
        self._preflight: PreflightResult | None = None
        self._preflight_generation = 0
        self._preflight_running = False
        self._pending_preflight: tuple[
            int, PreflightService, BuildRequest, DeviceSnapshot
        ] | None = None
        self._preflight_pending = False
        self._preflight_preserve_notice = False
        self._build_state = "idle"
        self._build_progress = 0.0
        self._build_message = ""
        self._build_token: CancellationToken | None = None
        self._active_build_request: BuildRequest | None = None
        self._build_generation = 0
        self._build_started_at = 0.0
        self._build_log_step = ""
        self._build_result: BuildResult | None = None
        # Reading the record for anything else clears it once its build has finished.
        backups = find_finished_backups(self._paths.build_recovery_file)
        # Put moved game files back before anything can offer to delete their folder.
        restored, unrestored = restore_interrupted_moves(self._paths.build_recovery_file)
        recovery = read_build_recovery(self._paths.build_recovery_file)
        self._partial_output: Path | None = recovery.staging if recovery else None
        self._last_failure_report: Path | None = None
        self._output_parent: Path | None = None
        self._output_override: Path | None = None
        self._pending_output_conflict: Path | None = None
        self._older_firmware_supported = False
        self._install_state = "idle"
        self._install_progress = 0.0
        self._install_message = ""
        self._install_token: CancellationToken | None = None
        self._install_generation = 0
        self._install_serial = ""
        self._install_started_at = 0.0
        self._install_log_step = ""
        self._retry_bundle: BundleDraft | None = None
        self._retry_full_bundle: BundleDraft | None = None
        self._uninstall_candidate: BundleDraft | None = None
        self._library_error = ""
        self._retry_reinstall = False
        # The previous app is already gone, so a full retry must keep saying so.
        self._retry_app_removed = False
        self._built_request: BuildRequest | None = None
        self._preflight_failed = False
        self._signing_state_cache: object | None = None
        self._pending_conflict_bundle: BundleDraft | None = None
        self._pending_library_profile_id = ""
        self._pending_library_package = ""
        self._matched_library_profile_id = ""
        self._library_update = ("", "")
        self._direct_library_update_package = ""
        self._pending_restore: Path | None = None
        self._automatic_signing_backup = False
        self._pending_old_output: ManagedOutput | None = None
        self._old_output_cleanup_busy = False
        self._signing_busy = False
        self._notice = "Choose a game folder to begin."
        self._notice_tone = "neutral"
        startup = []
        if unrestored:
            startup.append(
                "Some game files from an interrupted rename could not be moved back: "
                + "; ".join(unrestored)
            )
        if restored:
            startup.append(
                "An interrupted rename was undone. The game files are back in "
                + ", ".join(path.name for path in restored) + "."
            )
        if backups:
            startup.append(
                "The app closed before it could move the old files to Trash. They are in "
                + ", ".join(str(path) for path in backups)
                + ". You can delete them if you don't need them."
            )
        if startup:
            self._notice = " ".join(startup)
            self._notice_tone = "error" if unrestored else "warning"
        self._device = DeviceSnapshot(
            False,
            status="checking",
            detail="Looking for a connected headset.",
        )
        self._device_check_running = False
        self._device_refresh_pending = False
        self._wireless_busy = False
        self._wireless_status = ""
        self._wireless_tone = "neutral"
        preferred = getattr(self._device_service, "set_preferred_serial", None)
        if callable(preferred) and self._settings.preferred_device_serial:
            preferred(self._settings.preferred_device_serial)
        self._activity: deque[str] = deque(self._activity_log.tail(), maxlen=400)
        self._device_timer = QTimer(self)
        self._device_timer.setInterval(12_000)
        self._device_timer.timeout.connect(self.refreshDevice)
        # Coalesce bursts of worker log lines into one QML refresh.
        self._activity_timer = QTimer(self)
        self._activity_timer.setInterval(80)
        self._activity_timer.setSingleShot(True)
        self._activity_timer.timeout.connect(self.activityChanged.emit)
        # Drives the elapsed-time label while an operation runs.
        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(1_000)
        self._elapsed_timer.timeout.connect(self.progressChanged.emit)
        self.partialDiscardReady.connect(self._apply_partial_discard)
        self.wirelessOutcomeReady.connect(self._apply_wireless_outcome)
        self.deviceSnapshotReady.connect(self._apply_device_snapshot)
        self.analysisProgressReady.connect(self._apply_analysis_progress)
        self.analysisOutcomeReady.connect(self._apply_analysis_outcome)
        self.sourceScanReady.connect(self._apply_source_scan)
        self.preflightReady.connect(self._apply_preflight)
        self.buildProgressReady.connect(self._apply_build_progress)
        self.buildOutcomeReady.connect(self._apply_build_outcome)
        self.installProgressReady.connect(self._apply_install_progress)
        self.installOutcomeReady.connect(self._apply_install_outcome)
        self.sourceCleanupReady.connect(self._apply_source_cleanup)
        self.oldOutputCleanupReady.connect(self._apply_old_output_cleanup)
        self.signingOutcomeReady.connect(self._apply_signing_outcome)
        self.workerLogReady.connect(self._record_activity)
        self._record_event(
            "APP",
            "Session started",
            (
                ("Version", __version__),
                ("System", f"{platform.system()} {platform.release()} ({platform.machine()})"),
                ("Data folder", str(self._paths.data)),
                ("Log file", str(self._paths.log_file)),
            ),
        )

    @Property(bool, notify=readinessChanged)
    def canBuild(self) -> bool:
        return self._can_build()

    def _can_build(self) -> bool:
        if self._source_scanning or self._preflight_pending:
            return False
        if self._direct_library_update_package:
            return self._can_install_direct_library_update()
        if (
            self._build_state == "running"
            or self._install_state == "running"
            or self._signing_busy
            or self._external_busy_provider()
            or self._build_engine is None
        ):
            return False
        if self._bundle is None or self._package_error():
            return False
        if self._library_identity_error():
            return False
        if self._analyzer is not None and self._analysis_state != "ready":
            return False
        if self._preflight_failed:
            return False
        if self._preflight is None or self._preflight.ready:
            return True
        failures = self._preflight.failures
        return len(failures) == 1 and failures[0].key == "output" and (
            failures[0].detail == "The output folder already exists and is not empty."
        )

    @Property(bool, notify=readinessChanged)
    def canRecheckBuild(self) -> bool:
        return self._bundle is not None and not self.isBusy and not self.hasBuildResult and (
            self._preflight_failed
            or (self._preflight is not None and not self._preflight.ready)
            or self._build_state == "failed"
        )

    @Slot()
    def recheckBuild(self) -> None:
        if not self.canRecheckBuild:
            return
        if self._build_state == "failed":
            self._build_state = "idle"
        self._refresh_preflight()

    def _can_install_direct_library_update(self) -> bool:
        return bool(
            self._bundle is not None
            and self._bundle_installer is not None
            and self._device.connected
            and self._device.serial
            and self._analysis_state == "ready"
            and self._package_id == self._direct_library_update_package
            and self._bundle.package_name == self._direct_library_update_package
            and self._build_state != "running"
            and self._install_state in {"idle", "failed"}
            and not self._signing_busy
            and not self._external_busy_provider()
        )

    @Property(bool, notify=readinessChanged)
    def isBuilding(self) -> bool:
        return self._build_state == "running"

    @Property(bool, notify=readinessChanged)
    def isBusy(self) -> bool:
        return self.has_active_work() or self._external_busy_provider()

    def has_active_work(self) -> bool:
        return (
            self._source_scanning
            or self._analysis_state == "running"
            or self._build_state == "running"
            or self._install_state == "running"
            or self._signing_busy
            or self._old_output_cleanup_busy
        )

    def current_device(self) -> DeviceSnapshot:
        return self._device

    def set_external_busy_provider(self, provider: Callable[[], bool]) -> None:
        self._external_busy_provider = provider

    def set_older_firmware_asset_available(self, available: bool) -> None:
        if available == self._older_firmware_asset_available:
            return
        self._older_firmware_asset_available = available
        self.settingsChanged.emit()
        self.readinessChanged.emit()

    @Slot()
    def refreshExternalBusy(self) -> None:
        self.readinessChanged.emit()

    @Slot()
    def refreshToolchainState(self, *, retry_analysis: bool = False) -> None:
        """Re-run readiness after repaired tool adapters have been activated."""
        self._preflight = None
        if (
            retry_analysis and self._analysis_state == "error" and self._bundle is not None
            and self._analyzer is not None and not self.isBusy
        ):
            self._begin_analysis(self._bundle)
            return
        self._refresh_preflight()
        self.readinessChanged.emit()

    @Property(bool, notify=readinessChanged)
    def isInstalling(self) -> bool:
        return self._install_state == "running"

    @Property(float, notify=progressChanged)
    def installProgress(self) -> float:
        return self._install_progress

    @Property(str, notify=progressChanged)
    def installLabel(self) -> str:
        return self._install_message or "Installing APK"

    @Property(str, notify=readinessChanged)
    def installActionLabel(self) -> str:
        return "Installing…" if self._install_state == "running" else "Install finished folder…"

    @Property(bool, notify=readinessChanged)
    def canInstallBuilt(self) -> bool:
        return (
            self._build_result is not None
            and not self.isBusy
            and self._device.connected
            and bool(self._device.serial)
            and self._bundle_installer is not None
        )

    @Property(bool, notify=readinessChanged)
    def canInstallFolder(self) -> bool:
        return (
            not self.isBusy
            and self._device.connected
            and bool(self._device.serial)
            and self._bundle_installer is not None
        )

    @Property(bool, notify=readinessChanged)
    def canRetryObbs(self) -> bool:
        return self._retry_bundle is not None and not self.isBusy

    @Property(str, notify=readinessChanged)
    def retryFilesLabel(self) -> str:
        bundle = self._retry_bundle
        if bundle is None:
            return "Retry failed files"
        if self._retry_reinstall:
            return "Retry installation"
        if bundle.obbs and bundle.extra_files:
            return "Retry failed files"
        return "Retry failed OBBs" if bundle.obbs else "Retry failed extra files"

    @Property(bool, notify=readinessChanged)
    def hasBuildResult(self) -> bool:
        return self._build_result is not None

    @Property(str, notify=progressChanged)
    def operationElapsed(self) -> str:
        """Elapsed time of the running analysis, build, or install; empty when idle."""
        if self._install_state == "running":
            started = self._install_started_at
        elif self._build_state == "running":
            started = self._build_started_at
        elif self._analysis_state == "running":
            started = self._analysis_started_at
        else:
            return ""
        seconds = int(max(0.0, time.monotonic() - started))
        minutes, rest = divmod(seconds, 60)
        return f"{minutes}:{rest:02d}"

    def _sync_elapsed_timer(self) -> None:
        running = (
            self._install_state == "running"
            or self._build_state == "running"
            or self._analysis_state == "running"
        )
        if running and not self._elapsed_timer.isActive():
            self._elapsed_timer.start()
        elif not running and self._elapsed_timer.isActive():
            self._elapsed_timer.stop()
        self.progressChanged.emit()

    @Property(str, notify=settingsChanged)
    def lastSourceFolder(self) -> str:
        return self._settings.last_source_folder

    @Property(str, notify=settingsChanged)
    def lastOutputParent(self) -> str:
        return self._settings.last_output_parent

    def _remember_folder(self, name: str, folder: Path | None) -> None:
        """Persist a dialog start folder quietly; failures only reach the log."""
        if folder is None:
            return
        try:
            updated = self._settings.with_value(name, str(folder))
        except (KeyError, TypeError):
            return
        if updated == self._settings:
            return
        try:
            self._settings_store.save(updated)
        except OSError as exc:
            self._record_activity(f"Recent folder could not be saved: {exc}")
            return
        self._settings = updated
        self.settingsChanged.emit()

    def _signing_state(self) -> object | None:
        """Cached signing state; hashing the keystore on every binding pass is costly."""
        if self._signing_manager is None:
            return None
        if self._signing_state_cache is None:
            self._signing_state_cache = self._signing_manager.state()
        return self._signing_state_cache

    def _emit_signing_changed(self) -> None:
        self._signing_state_cache = None
        self.signingChanged.emit()

    @Property(str, notify=signingChanged)
    def signingStatus(self) -> str:
        if self._signing_busy:
            return "Working with the signing identity…"
        state = self._signing_state()
        if state is None:
            return "Signing-key management is unavailable"
        return str(getattr(state, "detail", ""))

    @Property(bool, notify=readinessChanged)
    def canBackupSigningKey(self) -> bool:
        state = self._signing_state()
        return bool(state is not None and getattr(state, "complete", False) and not self.isBusy)

    @Property(bool, notify=readinessChanged)
    def canRestoreSigningKey(self) -> bool:
        return self._signing_manager is not None and not self.isBusy

    @Property(float, notify=progressChanged)
    def buildProgress(self) -> float:
        return self._build_progress

    @Property(str, notify=progressChanged)
    def buildLabel(self) -> str:
        if self._build_message:
            return self._build_message
        if self._direct_library_update_package:
            return "Installing selected update"
        if self._patch_only_build():
            return "Applying older-firmware patch"
        if self._settings.replace_source_after_build:
            return "Renaming in place"
        return "Building renamed copy"

    @Property(str, notify=readinessChanged)
    def buildActionLabel(self) -> str:
        if self._build_state == "running":
            return "Cancel safely"
        if self._build_result is not None:
            return "Open finished folder"
        if self._direct_library_update_package:
            return "Update installed" if self._install_state == "complete" else "Install update"
        if self._patch_only_build():
            return (
                "Patch in place"
                if self._settings.replace_source_after_build
                else "Apply firmware patch"
            )
        if self._settings.replace_source_after_build:
            return "Rename in place"
        return "Build renamed copy"

    @Property(str, notify=partialOutputChanged)
    def partialOutputFolder(self) -> str:
        return str(self._partial_output) if self._partial_output else ""

    @Property(bool, notify=readinessChanged)
    def isAnalyzing(self) -> bool:
        return self._source_scanning or self._analysis_state == "running"

    @Property(float, notify=progressChanged)
    def analysisProgress(self) -> float:
        return self._analysis_progress

    @Property(bool, notify=readinessChanged)
    def scanningSource(self) -> bool:
        return self._source_scanning

    @Property(str, notify=progressChanged)
    def analysisLabel(self) -> str:
        if self._source_scanning:
            return self._analysis_message or "Looking for game files"
        if self._analysis_state == "running":
            return self._analysis_message or "Reading APK"
        if self._analysis_state == "ready":
            return "APK checked"
        if self._analysis_state == "error":
            return "APK check failed"
        return "Waiting for a game"

    @Property(bool, notify=bundleChanged)
    def hasBundle(self) -> bool:
        return self._bundle is not None

    @Property(str, notify=bundleChanged)
    def folderName(self) -> str:
        return self._bundle.source_path.name if self._bundle else ""

    @Property(str, notify=bundleChanged)
    def folderPath(self) -> str:
        return str(self._bundle.source_path) if self._bundle else ""

    @Property(str, notify=bundleChanged)
    def apkPath(self) -> str:
        return str(self._bundle.apk) if self._bundle else ""

    @Property(str, notify=bundleChanged)
    def apkName(self) -> str:
        return self._bundle.apk.name if self._bundle else ""

    @Property(str, notify=bundleChanged)
    def bundleSize(self) -> str:
        return format_bytes(self._bundle_size) if self._bundle else ""

    @Property(str, notify=bundleChanged)
    def obbSummary(self) -> str:
        if not self._bundle:
            return ""
        count = len(self._bundle.obbs)
        extras = len(self._bundle.auxiliary_files or ())
        if extras:
            return f"{count} OBBs • {extras} extra file{'s' if extras != 1 else ''}"
        return "No OBB files" if not count else f"{count} OBB file{'s' if count != 1 else ''}"

    @Property(str, notify=bundleChanged)
    def sourcePackage(self) -> str:
        if not self._bundle:
            return ""
        return self._bundle.package_name or "Will be read from the APK during analysis"

    @Property(str, notify=bundleChanged)
    def versionSummary(self) -> str:
        if not self._bundle or not self._bundle.version_code:
            return ""
        return f"Version {self._bundle.version_code}"

    @Property(str, notify=bundleChanged)
    def signerLineage(self) -> str:
        if not self._bundle:
            return "Signer appears after APK analysis"
        identity = self._bundle.signer_identity
        signer = identity.full_name if identity is not None else "Unrecognized signer"
        if self._bundle.signer_lineage:
            return f"Current: {signer}  •  {self._bundle.signer_lineage}"
        return f"Current: {signer}"

    @Property(str, notify=bundleChanged)
    def libraryMatch(self) -> str:
        if self._direct_library_update_package:
            version = (
                self._library_controller.installed_version(self._direct_library_update_package)
                if self._library_controller is not None
                else ""
            )
            current = self._bundle.version_code if self._bundle else ""
            if version and current:
                return f"Quest update  •  {version} → {current}"
            return "Direct update for the selected Quest app"
        if self._library_controller is None or not self._matched_library_profile_id:
            return ""
        profile = self._library_controller.profile(self._matched_library_profile_id)
        if profile is None:
            return ""
        version = self._library_controller.installed_version(profile.target_package)
        if self._bundle and self._bundle.version_code and version:
            return f"Saved signing identity  •  Quest {version} → {self._bundle.version_code}"
        return "Saved signing identity restored automatically"

    @Property(bool, notify=readinessChanged)
    def isDirectLibraryUpdate(self) -> bool:
        return bool(self._direct_library_update_package)

    @Property(str, notify=readinessChanged)
    def libraryUpdateSummary(self) -> str:
        if self._bundle is None or not (
            self._matched_library_profile_id or self._direct_library_update_package
        ):
            return ""
        if self.isAnalyzing or self._analysis_state != "ready":
            return ""
        count = len(self._bundle.obbs)
        if self._bundle.auxiliary_files:
            return f"Update: 1 APK • {self.obbSummary}"
        if not count:
            return (
                "Update: 1 APK, no OBB files found. "
                "If this game needs OBBs, choose its complete update folder before continuing."
            )
        if self.isDirectLibraryUpdate:
            return f"Update: 1 APK and {count} OBB file(s) will be installed together."
        return (
            f"Update: 1 APK and {count} OBB file(s) will be renamed together. "
            "Then use Install to Quest to update the Quest."
        )

    @Property(str, notify=outputChanged)
    def outputFolder(self) -> str:
        output = self._output_folder()
        return str(output) if output is not None else ""

    def _output_folder(self) -> Path | None:
        if not self._bundle:
            return None
        if self._settings.replace_source_after_build:
            return self._bundle.root
        if self._output_override is not None:
            return self._output_override
        name = default_output_folder(self._bundle.output_base).name
        parent = self._output_parent or self._bundle.source_path.parent
        return parent / name

    def _output_conflict(self) -> Path | None:
        output = self._output_folder()
        if output is None or self._settings.replace_source_after_build or not output.exists():
            return None
        try:
            occupied = not output.is_dir() or any(output.iterdir())
        except OSError:
            occupied = True
        return output if occupied else None

    @staticmethod
    def _numbered_output(output: Path) -> Path:
        return unique_numbered_path(output)

    @Property(bool, notify=readinessChanged)
    def olderFirmwareAvailable(self) -> bool:
        return self._older_firmware_available()

    def _older_firmware_available(self) -> bool:
        return self._older_firmware_supported and self._older_firmware_asset_available

    @Property(bool, notify=readinessChanged)
    def olderFirmwareSupported(self) -> bool:
        """Whether the selected APK contains the loader the patch can replace."""
        return self._older_firmware_supported

    @Property(str, notify=readinessChanged)
    def olderFirmwareEligibility(self) -> str:
        if self._bundle is None:
            return "Older firmware patch compatibility is checked after selecting a source"
        if self._analysis_state == "running":
            return "Checking older firmware patch compatibility…"
        if self._analysis_state == "error":
            return "Older firmware patch compatibility could not be checked"
        if self._older_firmware_supported:
            if self._older_firmware_asset_available:
                return "Older firmware patch supported — required ARM64 loader found"
            return "Older firmware patch supported — patch asset needs repair"
        return "Older firmware patch unsupported — compatible ARM64 loader not found"

    @Property(str, notify=readinessChanged)
    def olderFirmwareDetail(self) -> str:
        return self._older_firmware_detail()

    def _older_firmware_detail(self) -> str:
        if self._older_firmware_available():
            return "Enabled only for APKs containing the compatible loader"
        if self._analysis_state == "running":
            return "Enabled preference; checking this APK automatically"
        if self._bundle is None:
            return "Applies automatically when a compatible APK is selected"
        if not self._older_firmware_supported:
            return "Skipped for this APK because its compatible loader is absent"
        return "Compatible APK found; repair tools to install the patch asset"

    @Property(str, notify=packageIdChanged)
    def packageId(self) -> str:
        return self._package_id

    @Slot(str)
    def setPackageId(self, value: str) -> None:
        if self._build_state == "running":
            return
        value = value.strip()
        if value == self._package_id:
            return
        self._package_id = value
        self.readinessChanged.emit()
        if self._build_result is not None:
            # The finished folder belongs to the previous ID; a new ID means a new build.
            self._reset_build_presentation()
            self.readinessChanged.emit()
        chosen, target = self._library_update
        if chosen:
            # Another ID makes this a normal rename. Going back resumes the update.
            self._matched_library_profile_id = chosen if value == target else ""
            self.bundleChanged.emit()
        self.packageIdChanged.emit()
        self._refresh_preflight()

    @Property(str, notify=readinessChanged)
    def copyMode(self) -> str:
        library = self._library_controller
        if not self._bundle or not library or not library.isConnected:
            return ""
        if library.isLoading:
            return "Checking installed apps…"
        if library.errorMessage:
            return "Refresh Library to check this ID."
        current = library.installed_app(self._package_id)
        if not current:
            return "New copy"
        if not (
            self._matched_library_profile_id or self._direct_library_update_package
        ) and library.headset_has_key(self._package_id):
            return "Already installed • Update it from Library"
        return f"Update • {current.version_code or '?'} → {self._bundle.version_code or '?'}"

    @Property(str, notify=packageIdChanged)
    def displayNamePreview(self) -> str:
        """Ghost text for the Display name field: the game's name plus the suffix."""
        name = (self._bundle.game_name if self._bundle is not None else "") or "Game name"
        suffix = self._settings.label_suffix.strip()
        return f"{name} {suffix}" if suffix else name

    @Property(str, notify=packageIdChanged)
    def appLabel(self) -> str:
        """Optional display name for the copy; empty keeps the original (plus suffix)."""
        return self._app_label

    @Slot(str)
    def setAppLabel(self, value: str) -> None:
        if self._build_state == "running":
            return
        value = value.strip()
        if value == self._app_label:
            return
        self._app_label = value
        if self._build_result is not None:
            self._reset_build_presentation()
            self.readinessChanged.emit()
        self.packageIdChanged.emit()

    @Property(str, notify=packageIdChanged)
    def packageError(self) -> str:
        return self._package_error()

    def _package_error(self) -> str:
        return package_id_error(
            self._package_id,
            self._bundle.package_name if self._bundle else "",
            allow_same=bool(self._patch_only_build() or self._direct_library_update_package),
        )

    def _library_identity_error(self) -> str:
        if self._direct_library_update_package:
            if self._bundle is None:
                return "Choose an update APK or folder."
            if self._bundle.package_name != self._direct_library_update_package:
                return "The selected update does not match the app chosen from the Quest."
            return ""
        if self._library_controller is None or not self._matched_library_profile_id:
            return ""
        identity = self._update_identity()
        if identity.error:
            return identity.error
        if identity.profile is None:
            return "Reconnect the headset and refresh Library to load the saved key."
        return ""

    def _update_identity(self) -> UpdateIdentity:
        """The saved key for an update started from Library. Other renames have none."""
        if (
            self._library_controller is None
            or self._bundle is None
            or not self._matched_library_profile_id
        ):
            return UpdateIdentity()
        return check_update_identity(
            self._library_controller, self._bundle, self._package_id,
            signing=self._settings.sign_apks,
        )

    def _patch_only_build(self) -> bool:
        return bool(
            self._bundle
            and self._settings.older_firmware_patch
            and self._older_firmware_available()
            and self._package_id == self._bundle.package_name
        )

    @Property(str, notify=noticeChanged)
    def notice(self) -> str:
        return self._notice

    @Property(str, notify=noticeChanged)
    def noticeTone(self) -> str:
        return self._notice_tone

    def _set_notice(self, message: str, tone: str = "neutral") -> None:
        self._notice = message
        self._notice_tone = tone
        self.noticeChanged.emit()

    @Property(str, notify=deviceChanged)
    def deviceTitle(self) -> str:
        return self._device_title()

    def _device_title(self) -> str:
        titles = {
            "checking": "Checking for Quest",
            "connected": self._device.model or "Quest connected",
            "tools_missing": "ADB not available",
            "permission": "USB permission needed",
            "unauthorized": "Approve USB debugging",
            "multiple": "Choose a device",
            "offline": "Quest is offline",
            "error": "Device check failed",
            "disconnected": "Quest not connected",
        }
        return titles.get(self._device.status, "Quest not connected")

    @Property(str, notify=deviceChanged)
    def deviceLabel(self) -> str:
        title = self._device_title()
        if self._device.connected and ":" in self._device.serial:
            title += "  •  Wi-Fi"
        if self._device.connected and self._device.free_bytes is not None:
            return f"{title}  •  {format_bytes(self._device.free_bytes)} free"
        return title

    @Property(str, notify=deviceChanged)
    def deviceDetail(self) -> str:
        return self._device.detail

    @Property(str, notify=deviceChanged)
    def deviceTone(self) -> str:
        if self._device.status == "connected":
            return "success"
        if self._device.status in {"permission", "unauthorized", "multiple", "offline"}:
            return "warning"
        if self._device.status == "error":
            return "error"
        return "neutral"

    def notifications_enabled(self) -> bool:
        return self._settings.desktop_notifications

    @Property(dict, notify=settingsChanged)
    def settings(self) -> dict[str, bool | str]:
        return {
            "copyObbs": self._settings.copy_obbs,
            "signApks": self._settings.sign_apks,
            "olderFirmwarePatch": self._settings.older_firmware_patch,
            "deleteSourceAfterInstall": self._settings.delete_source_after_install,
            "replaceSourceAfterBuild": self._settings.replace_source_after_build,
            "desktopNotifications": self._settings.desktop_notifications,
            "checkUpdates": self._settings.check_updates,
            "keyBackupFolder": self._settings.key_backup_folder,
            "dismissedUpdate": self._settings.dismissed_update,
            "defaultTag": self._settings.default_tag,
            "changeDisplayName": self._settings.change_display_name,
            "labelSuffix": self._settings.label_suffix,
            "renameJavaPackages": self._settings.rename_java_packages,
            "preferredDeviceSerial": self._settings.preferred_device_serial,
            "lastWirelessAddress": self._settings.last_wireless_address,
        }

    def update_preferences(self) -> tuple[bool, str]:
        return self._settings.check_updates, self._settings.dismissed_update

    def dismiss_update_version(self, version: str) -> None:
        updated = self._settings.with_value("dismissed_update", version)
        self._commit_settings(updated)

    @Property(str, notify=activityChanged)
    def activityText(self) -> str:
        return "\n".join(self._activity)

    @Property(str, notify=activityChanged)
    def activityDisplayText(self) -> str:
        lines = tuple(self._activity)
        latest_session = next(
            (
                index
                for index in range(len(lines) - 1, -1, -1)
                if "[APP] Session started" in lines[index]
            ),
            0,
        )
        visible = lines[latest_session:]
        if latest_session > 0:
            visible = ("Earlier sessions remain in the saved log.", "", *visible)
        return "\n".join(visible)

    @Property(str, notify=activityChanged)
    def supportInformation(self) -> str:
        return self._support_information()

    def _support_information(self) -> str:
        bundle = self._bundle
        recent = self._activity_log.tail()[-80:]
        return "\n".join(
            [
                "QUEST APK RENAMER — SUPPORT INFORMATION",
                f"App version: {__version__}",
                f"System: {platform.platform()}",
                f"Python: {platform.python_version()}",
                f"PySide: {pyside_version}",
                f"Device: {self._device_title()} — {self._device.detail}",
                f"Tools: {self._support_tool_summary}",
                f"Selected folder: {bundle.root if bundle else 'None'}",
                f"Package: {bundle.package_name if bundle else 'None'}",
                f"Requested package: {self._package_id or 'None'}",
                f"Build state: {self._build_state}",
                f"Install state: {self._install_state}",
                f"Log file: {self._paths.log_file}",
                "",
                "RECENT LOG",
                "----------",
                *(recent or ("No log entries.",)),
            ]
        )

    @Slot(str)
    def setSupportToolSummary(self, summary: str) -> None:
        self._support_tool_summary = summary

    @Slot()
    def copySupportInformation(self) -> None:
        if not write_system_clipboard(self._support_information()):
            self._set_notice("The clipboard is unavailable in this session.", "warning")
            return
        self._set_notice(
            "Support information copied. Review local paths before sharing it.",
            "success",
        )
        self._record_event("SUPPORT", "Support information copied to the clipboard")

    @Slot(str)
    def copyText(self, value: str) -> None:
        """Copy any short piece of UI text (package IDs, paths, errors) to the clipboard."""
        if not value:
            return
        if not write_system_clipboard(value):
            self._set_notice("The clipboard is unavailable in this session.", "warning")
            return
        self._set_notice("Copied to the clipboard.", "success")

    @Slot()
    def openSourceFolder(self) -> None:
        if self._bundle is None:
            return
        root = self._bundle.source_path
        self._open_local_path(root if root.is_dir() else root.parent, "source folder")

    @Slot()
    def openOutputFolder(self) -> None:
        """Open the finished output, or its parent while the build does not exist yet."""
        if self._build_result is not None and self._build_result.output_root.is_dir():
            self._open_local_path(self._build_result.output_root, "finished folder")
            return
        output = self._output_folder()
        if output is None:
            return
        if output.is_dir():
            self._open_local_path(output, "save location")
        else:
            self._open_local_path(output.parent, "save location")

    def _record_activity(self, message: str) -> None:
        prefixes = {
            "Build": "BUILD",
            "Install": "INSTALL",
            "APK analysis": "ANALYSIS",
            "Signing": "SIGNING",
        }
        prefix, separator, detail = message.partition(": ")
        if separator and prefix in prefixes:
            self._record_event(prefixes[prefix], detail)
            return
        self._activity.append(self._activity_log.append(message))
        self._schedule_activity_refresh()

    def _record_event(
        self,
        category: str,
        title: str,
        details: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self._activity.extend(self._activity_log.append_event(category, title, details))
        self._schedule_activity_refresh()

    def _schedule_activity_refresh(self) -> None:
        if not self._activity_timer.isActive():
            self._activity_timer.start()

    @staticmethod
    def _elapsed(started_at: float) -> str:
        elapsed = max(0.0, time.monotonic() - started_at)
        if elapsed < 60:
            return f"{elapsed:.1f} seconds"
        minutes, seconds = divmod(int(elapsed), 60)
        return f"{minutes} min {seconds} sec"

    @Slot(str)
    def recordActivity(self, message: str) -> None:
        self._record_activity(message)

    def report_startup_warning(self, message: str) -> None:
        if not message:
            return
        self._set_notice(message, "warning")
        self._record_event("RECOVERY", "User state needed recovery", (("Detail", message),))

    @Slot()
    def startDeviceMonitoring(self) -> None:
        self.refreshDevice()
        self._device_timer.start()

    @Slot()
    def refreshDevice(self) -> None:
        if self._device_check_running:
            # The in-flight snapshot predates whatever just changed (device choice,
            # wireless connect); poll again as soon as it lands.
            self._device_refresh_pending = True
            return
        self._device_check_running = True
        self._device_refresh_pending = False
        threading.Thread(target=self._device_worker, daemon=True).start()

    def _device_worker(self) -> None:
        try:
            snapshot = self._device_service.snapshot()
        except Exception as exc:  # the poll must never wedge the "checking" state
            snapshot = DeviceSnapshot(
                False,
                status="error",
                detail=f"The device check failed: {exc}",
            )
        self.deviceSnapshotReady.emit(snapshot)

    @Slot(object)
    def _apply_device_snapshot(self, snapshot: object) -> None:
        self._device_check_running = False
        refresh_again = self._device_refresh_pending
        self._device_refresh_pending = False
        if not isinstance(snapshot, DeviceSnapshot):
            if refresh_again:
                QTimer.singleShot(0, self.refreshDevice)
            return
        previous = (self._device.status, self._device.serial)
        current = (snapshot.status, snapshot.serial)
        previous_free = self._device.free_bytes
        self._device = snapshot
        if snapshot.connected and ":" in snapshot.serial and snapshot.model:
            saved = next(
                (
                    item
                    for item in self._settings.wireless_devices
                    if item["address"] == snapshot.serial
                ),
                None,
            )
            if saved is not None and not saved.get("label"):  # Keep a name the user chose.
                self._commit_settings(
                    self._settings.with_wireless_device(snapshot.serial, snapshot.model)
                )
        self.deviceChanged.emit()
        if self._library_controller is not None:
            self._library_controller.setDevice(snapshot)
        # A routine poll must not overwrite whatever result the user is reading.
        if current != previous or previous_free != snapshot.free_bytes:
            self._refresh_preflight(preserve_notice=True)
        else:
            self.readinessChanged.emit()
        if current != previous:
            self._record_activity(f"Device: {self._device_title()}. {snapshot.detail}")
        # A timer tick or user action may have requested another check while this
        # one was in flight. Keep the useful result we just received, then start a
        # fresh poll on the next event-loop turn. Discarding the result here could
        # starve the UI indefinitely when every ADB snapshot takes longer than the
        # polling interval.
        if refresh_again:
            QTimer.singleShot(0, self.refreshDevice)

    @Slot(str, bool)
    def setSetting(self, name: str, value: bool) -> None:
        if name == "replace_source_after_build":
            self.requestReplaceSource(value)
            return
        try:
            updated = self._settings.with_value(name, value)
        except (KeyError, TypeError):
            self._record_activity(f"Ignored unknown setting: {name}")
            return
        if updated == self._settings:
            return
        if not self._commit_settings(updated):
            return
        self._refresh_preflight(preserve_notice=self._build_result is not None)
        self._record_activity(f"Setting changed: {name} = {value}")

    @Property(bool, notify=settingsChanged)
    def showTutorialPrompt(self) -> bool:
        return not self._settings.tutorial_prompt_seen

    @Property(bool, notify=readinessChanged)
    def tutorialSourceReady(self) -> bool:
        return not self._source_scanning and self._analysis_state == "ready" and bool(
            self._package_id
        )

    @Property(bool, notify=settingsChanged)
    def showRenameThanks(self) -> bool:
        return self._settings.successful_renames >= 2 and not self._settings.rename_thanks_seen

    @Slot()
    def markTutorialPromptShown(self) -> None:
        if not self._settings.tutorial_prompt_seen:
            self._commit_settings(replace(self._settings, tutorial_prompt_seen=True))

    @Slot()
    def dismissRenameThanks(self) -> None:
        self._commit_settings(replace(self._settings, rename_thanks_seen=True))

    def record_successful_rename(self, source_package: str, target_package: str) -> None:
        count = self._settings.successful_renames
        if source_package and source_package != target_package and count < 2:
            self._commit_settings(replace(self._settings, successful_renames=count + 1))

    @Slot()
    def reportBug(self) -> None:
        QDesktopServices.openUrl(QUrl(
            "https://github.com/NotYetFound/Quest-APK-Renamer/issues/new?template=bug_report.yml"
        ))

    def _commit_settings(self, updated: object) -> bool:
        """Persist a settings change; on failure show the error and keep the old value."""
        try:
            self._settings_store.save(updated)  # type: ignore[arg-type]
        except OSError as exc:
            self._set_notice(f"Settings could not be saved: {exc}", "error")
            self._record_activity(f"Settings save failed: {exc}")
            self.settingsChanged.emit()
            return False
        self._settings = updated  # type: ignore[assignment]
        self.settingsChanged.emit()
        return True

    @Slot(QUrl)
    def setDefaultKeyBackupFolder(self, url: QUrl) -> None:
        local_path = local_path_from_url(url)
        if local_path is None:
            return
        local = str(local_path)
        folder = Path(local).expanduser().resolve()
        if not folder.is_dir():
            self._set_notice("Choose an existing folder for automatic key backups.", "error")
            return
        if self._signing_manager is not None:
            signing_root = self._signing_manager.root.resolve()
            if folder == signing_root or signing_root in folder.parents:
                self._set_notice(
                    "Choose a backup folder outside the app's live signing folder.",
                    "error",
                )
                return
        updated = self._settings.with_value("key_backup_folder", str(folder))
        if not self._commit_settings(updated):
            return
        self._set_notice("Automatic signing-key backup location saved.", "success")
        self._record_activity(f"Automatic signing-key backup folder set: {folder}")
        if self._signing_manager is not None:
            state = self._signing_manager.state()
            if state.complete:
                self._start_signing_operation(
                    "backup",
                    folder,
                    replace_existing=False,
                    automatic=True,
                )

    @Slot()
    def clearDefaultKeyBackupFolder(self) -> None:
        updated = self._settings.with_value("key_backup_folder", "")
        if not self._commit_settings(updated):
            return
        self._set_notice("Automatic signing-key backup location cleared.")
        self._record_activity("Automatic signing-key backup folder cleared.")

    @Slot(bool)
    def requestReplaceSource(self, value: bool) -> None:
        if self.isBusy:
            self.settingsChanged.emit()
            return
        if value == self._settings.replace_source_after_build:
            self.settingsChanged.emit()
            return
        if value:
            self.replaceSourceConfirmationRequested.emit()
            return
        self._set_replace_source(False)

    @Slot()
    def confirmReplaceSource(self) -> None:
        self._set_replace_source(True)

    @Slot()
    def cancelReplaceSource(self) -> None:
        self.settingsChanged.emit()

    def _set_replace_source(self, enabled: bool) -> None:
        updated = self._settings.with_value("replace_source_after_build", enabled)
        if enabled:
            # A replacement must carry every expansion file forward.
            updated = updated.with_value("copy_obbs", True)
        if not self._commit_settings(updated):
            return
        self._reset_build_presentation()
        self._output_override = None
        self._pending_output_conflict = None
        self.outputChanged.emit()
        self.readinessChanged.emit()
        self._refresh_preflight()
        mode = "rename in place" if enabled else "create a separate folder"
        self._set_notice(f"Output mode set to {mode}.")
        self._record_activity(f"Output mode changed: {mode}.")

    @Slot()
    def clearActivity(self) -> None:
        self._activity.clear()
        self._activity_log.clear()
        self._record_activity("Activity view cleared.")

    @Slot()
    def openDataFolder(self) -> None:
        self._paths.data.mkdir(parents=True, exist_ok=True)
        self._open_local_path(self._paths.data, "app data folder")

    @Slot(str)
    def openKeyBackupFolder(self, path: str) -> None:
        folder = Path(path).expanduser()
        if folder.is_dir():
            self._open_local_path(folder, "signing-key backup folder")
            return
        self._set_notice("That signing-key backup folder is no longer available.", "warning")

    def _open_local_path(self, path: Path, label: str) -> bool:
        if not path.exists():
            self._set_notice(f"The {label} no longer exists.", "warning")
            return False
        if self._path_opener(path):
            return True
        if QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            return True
        self._set_notice(f"No application is available to open the {label}.", "warning")
        self._record_activity(f"Could not open {label}: {path}")
        return False

    @Property(str, constant=True)
    def logPath(self) -> str:
        return str(self._paths.log_file)

    @Property(str, notify=activityChanged)
    def logExportFileName(self) -> str:
        return f"Quest-APK-Renamer-{dt.datetime.now():%Y%m%d-%H%M%S}.log"

    @Slot()
    def openLogFile(self) -> None:
        try:
            self._paths.log_file.parent.mkdir(parents=True, exist_ok=True)
            self._paths.log_file.touch(exist_ok=True)
        except OSError as exc:
            self._set_notice(f"The log file could not be opened: {exc}", "error")
            return
        self._open_local_path(self._paths.log_file, "saved log file")

    @Property(bool, notify=readinessChanged)
    def hasFailureReport(self) -> bool:
        return self._last_failure_report is not None and self._last_failure_report.is_file()

    @Slot()
    def openFailureReport(self) -> None:
        report = self._last_failure_report
        if report is None or not report.is_file():
            self._set_notice("No build report is available for this failure.", "warning")
            return
        self._open_local_path(report, "build report")

    @staticmethod
    def _report_in(folder: Path) -> Path | None:
        for name in ("RENAME-REPORT.txt", "quest-renamer-report.txt"):
            candidate = folder / name
            if candidate.is_file():
                return candidate
        return None

    @Slot(QUrl)
    def exportLog(self, url: QUrl) -> None:
        local_path = local_path_from_url(url)
        if local_path is None:
            return
        local = str(local_path)
        destination = Path(local).expanduser()
        try:
            self._activity_log.export(destination)
        except OSError as exc:
            self._set_notice(f"The log copy could not be saved: {exc}", "error")
            self._record_event("LOG", "Export failed", (("Reason", str(exc)),))
            return
        self._record_event("LOG", "Readable log exported", (("Saved to", str(destination)),))
        self._set_notice(f"Log saved as {destination.name}.", "success")

    @Slot(QUrl)
    def requestOldOutputCleanup(self, url: QUrl) -> None:
        if self.isBusy:
            return
        local_path = local_path_from_url(url)
        if local_path is None:
            return
        local = str(local_path)
        try:
            output = inspect_managed_output(Path(local))
        except (ManagedOutputError, OSError) as exc:
            self._set_notice(str(exc), "error")
            self._record_event(
                "CLEANUP",
                "Old-output safety check rejected a folder",
                (("Folder", local), ("Reason", str(exc))),
            )
            return
        self._pending_old_output = output
        self.outputCleanupConfirmationRequested.emit(
            str(output.root),
            format_bytes(output.total_size),
            output.package_name,
        )

    @Slot()
    def confirmOldOutputCleanup(self) -> None:
        output = self._pending_old_output
        self._pending_old_output = None
        if output is None or self.has_active_work():
            return
        self._old_output_cleanup_busy = True
        self._set_notice("Moving the verified old output to Trash…")
        self.readinessChanged.emit()
        self._record_event(
            "CLEANUP",
            "Moving an old app-created output to Trash",
            (
                ("Folder", str(output.root)),
                ("Package", output.package_name),
                ("Files", str(output.file_count)),
                ("Size", format_bytes(output.total_size)),
            ),
        )
        threading.Thread(
            target=self._old_output_cleanup_worker,
            args=(output,),
            daemon=True,
        ).start()

    @Slot()
    def cancelOldOutputCleanup(self) -> None:
        self._pending_old_output = None

    def _old_output_cleanup_worker(self, output: ManagedOutput) -> None:
        try:
            if self._move_to_trash is None:
                raise OSError("Desktop Trash integration is unavailable on this system.")
            self._move_to_trash(output.root)
            outcome = OldOutputCleanupOutcome(output)
        except Exception as exc:  # platform Trash adapters may use different errors
            outcome = OldOutputCleanupOutcome(output, error=str(exc))
        self.oldOutputCleanupReady.emit(outcome)

    @Slot(object)
    def _apply_old_output_cleanup(self, raw_outcome: object) -> None:
        if not isinstance(raw_outcome, OldOutputCleanupOutcome):
            return
        self._old_output_cleanup_busy = False
        output = raw_outcome.output
        if raw_outcome.error:
            self._set_notice(
                f"The old output could not be moved to Trash: {raw_outcome.error}", "error"
            )
            self._record_event(
                "CLEANUP",
                "Old-output cleanup failed",
                (("Folder", str(output.root)), ("Reason", raw_outcome.error)),
            )
            self.readinessChanged.emit()
            return
        if self._build_result is not None and (
            self._build_result.output_root.resolve() == output.root
        ):
            self._build_result = None
            self._build_state = "idle"
            self._build_progress = 0.0
        if self._bundle is not None and self._bundle.root.resolve() == output.root:
            self._bundle = None
            self._package_id = ""
            self._app_label = ""
            self._analysis_state = "idle"
            self._preflight = None
            self.bundleChanged.emit()
            self.packageIdChanged.emit()
            self.outputChanged.emit()
        self._set_notice("Old output moved to Trash. It can be restored from there.", "success")
        self._record_event(
            "CLEANUP",
            "Old output moved to Trash",
            (("Folder", str(output.root)), ("Size", format_bytes(output.total_size))),
        )
        self.readinessChanged.emit()

    @Slot(str)
    def chooseFolderPath(self, value: str) -> None:
        value = value.strip().strip("\"'")
        if not value:
            return
        if value.startswith("file:"):
            self.chooseFolder(QUrl(value))
            return
        self.chooseFolder(QUrl.fromLocalFile(value))

    @Slot(str)
    def prepareLibraryUpdate(self, entry_id: str) -> None:
        if self._library_controller is None:
            return
        app = self._library_controller.installed_app(entry_id)
        if app is None:
            self._pending_library_profile_id = ""
            self._pending_library_package = ""
            self._set_notice(
                "Choose an app from Installed on headset before selecting its update.",
                "warning",
            )
            return
        identity_error = self._library_controller.identity_error(app.package_name)
        if identity_error:
            self._pending_library_profile_id = ""
            self._pending_library_package = ""
            self._set_notice(
                "This app's QAPKR update key needs attention. Restore or remove it "
                "from Library before choosing an update.",
                "error",
            )
            return
        profile = self._library_controller.profile_for_installed(app.package_name)
        self._pending_library_package = app.package_name
        self._pending_library_profile_id = profile.id if profile is not None else ""
        self._library_controller.select(app.package_name)

    @Slot(QUrl)
    def chooseLibraryUpdate(self, url: QUrl) -> None:
        if not self._pending_library_package:
            self._set_notice(
                "Choose an app from Installed on headset before selecting its update.",
                "warning",
            )
            return
        self._choose_source(url)

    @Slot()
    def cancelLibraryUpdateSelection(self) -> None:
        self._pending_library_profile_id = ""
        self._pending_library_package = ""

    @Slot(QUrl)
    def chooseOutputParent(self, url: QUrl) -> None:
        if self._bundle is None or self._build_state == "running":
            return
        if self._settings.replace_source_after_build:
            self._set_notice(
                "Turn off Rename in place to choose a separate save location.",
                "warning",
            )
            return
        local_path = local_path_from_url(url)
        if local_path is None:
            return
        local = str(local_path)
        parent = Path(local).expanduser().resolve()
        if not parent.is_dir():
            self._set_notice("Choose an existing folder to save the renamed copy in.", "error")
            return
        self._output_parent = parent
        self._output_override = None
        self._pending_output_conflict = None
        self._reset_build_presentation()
        self._remember_folder("last_output_parent", parent)
        self.outputChanged.emit()
        self.readinessChanged.emit()
        self._refresh_preflight()
        self._record_activity(f"Output location changed: {parent}")

    @Slot(QUrl)
    def chooseFolder(self, url: QUrl) -> None:
        self._choose_source(url, library_update=False)

    def _choose_source(self, url: QUrl, *, library_update: bool = True) -> None:
        if (
            self._analysis_state == "running"
            or self._build_state == "running"
            or self._install_state == "running"
            or self._signing_busy
            or self._old_output_cleanup_busy
            or self._external_busy_provider()
        ):
            self._set_notice(
                "Wait for the current operation to finish before choosing another source.",
                "warning",
            )
            return
        local_path = local_path_from_url(url)
        if local_path is None:
            return
        if not library_update:
            # An update whose file picker failed must not claim the next game.
            self.cancelLibraryUpdateSelection()
        self._analysis_generation += 1
        self._preflight_generation += 1
        self._pending_preflight = None
        self._preflight_pending = False
        self._source_scanning = True
        if self._analysis_token:
            self._analysis_token.cancel()
        self._analysis_token = CancellationToken()
        self._analysis_progress = 0.0
        self._analysis_message = ""
        self._set_notice("Looking for the APK and game files…")
        self.readinessChanged.emit()
        self.progressChanged.emit()
        threading.Thread(
            target=self._scan_source,
            args=(self._analysis_generation, local_path, self._analysis_token),
            daemon=True,
        ).start()

    def _scan_source(self, generation: int, source: Path, token: CancellationToken) -> None:
        try:
            bundle = (
                self._inspector.inspect_apk(
                    source, token=token,
                    progress=lambda value, message: self.analysisProgressReady.emit(
                        generation, value, message
                    ),
                )
                if source.suffix.lower() == ".zip" else
                self._inspector.inspect_apk(source)
                if source.is_file() and source.suffix.lower() in {".apk", ".zip"}
                else self._inspector.inspect_folder(source)
            )
            token.raise_if_cancelled()
            size = bundle.total_size
        except Exception as exc:
            self.sourceScanReady.emit(generation, None, 0, str(exc))
            return
        self.sourceScanReady.emit(generation, bundle, size, "")

    @Slot(int, object, object, str)
    def _apply_source_scan(
        self, generation: int, bundle: BundleDraft | None, size: int, error: str
    ) -> None:
        if generation != self._analysis_generation:
            return
        self._source_scanning = False
        self.progressChanged.emit()
        if bundle is None:
            self._set_notice(error or "The source could not be read.", "error")
            self._record_activity(f"Source rejected: {error}")
            self.readinessChanged.emit()
            self._refresh_preflight(preserve_notice=True)
            return
        self._bundle = bundle
        self._bundle_size = size
        self._preflight = None
        self._preflight_failed = False
        self._reset_build_presentation()
        self._install_state = "idle"
        self._install_progress = 0.0
        self._install_message = ""
        self._retry_bundle = None
        self._retry_full_bundle = None
        self._last_failure_report = None
        self._output_parent = bundle.source_path.parent
        self._remember_folder(
            "last_source_folder",
            bundle.source_path.parent,
        )
        self._output_override = None
        self._pending_output_conflict = None
        self._older_firmware_supported = False
        self._matched_library_profile_id = ""
        self._library_update = ("", "")
        self._direct_library_update_package = ""
        self._package_id = self._suggested_package(bundle.package_name)
        self._app_label = ""
        self.bundleChanged.emit()
        self.outputChanged.emit()
        self.packageIdChanged.emit()
        self.readinessChanged.emit()
        self._record_event(
            "SOURCE",
            "Game bundle selected",
            (
                ("Folder", str(bundle.root)),
                ("APK", bundle.apk.name),
                ("Expansion files", str(len(bundle.obbs))),
                ("Total size", format_bytes(size)),
                ("Detected package", bundle.package_name or "Waiting for APK analysis"),
            ),
        )
        if self._analyzer is None:
            self._analysis_state = "ready"
            library_handled = self._restore_library_identity(bundle.package_name)
            self._refresh_preflight(preserve_notice=library_handled)
            if not library_handled:
                self._set_notice("Bundle found. Nothing has been changed.", "success")
        else:
            self._begin_analysis(bundle)

    def _begin_analysis(self, bundle: BundleDraft) -> None:
        if self._analysis_token is not None:
            self._analysis_token.cancel()
        self._analysis_generation += 1
        generation = self._analysis_generation
        token = CancellationToken()
        self._analysis_token = token
        self._analysis_started_at = time.monotonic()
        self._analysis_log_step = "Reading APK"
        self._analysis_state = "running"
        self._analysis_progress = 0.0
        self._analysis_message = "Reading APK"
        self._last_failure_report = None
        self._set_notice("Checking the APK and preparing a safe build…")
        self._record_event("ANALYSIS", "APK analysis started", (("APK", str(bundle.apk)),))
        self.readinessChanged.emit()
        self._sync_elapsed_timer()
        threading.Thread(
            target=self._analysis_worker,
            args=(generation, bundle, token),
            daemon=True,
        ).start()

    def _analysis_worker(
        self, generation: int, bundle: BundleDraft, token: CancellationToken
    ) -> None:
        assert self._analyzer is not None
        try:
            result = self._analyzer.analyze(
                bundle.apk,
                token=token,
                progress=lambda value, message: self.analysisProgressReady.emit(
                    generation, value, message
                ),
                log=lambda message: self.workerLogReady.emit(f"APK analysis: {message}"),
            )
            token.raise_if_cancelled()
            analyzed_bundle = self._inspector.apply_apk_identity(bundle, result.package_name)
            analyzed_bundle = replace(
                analyzed_bundle, auxiliary_files=analyzed_bundle.extra_files
            )
            outcome = AnalysisOutcome(
                result=result, bundle=analyzed_bundle, size=analyzed_bundle.total_size
            )
        except OperationCancelled:
            outcome = AnalysisOutcome(cancelled=True)
        except Exception as exc:  # adapter failures become a controlled UI result
            outcome = AnalysisOutcome(error=str(exc))
        self.analysisOutcomeReady.emit(generation, outcome)

    @Slot(int, float, str)
    def _apply_analysis_progress(self, generation: int, value: float, message: str) -> None:
        if generation != self._analysis_generation:
            return
        self._analysis_progress = min(1.0, max(0.0, value))
        self._analysis_message = message
        if message != self._analysis_log_step:
            self._analysis_log_step = message
            self._record_event(
                "ANALYSIS",
                message,
                (("Progress", f"{round(self._analysis_progress * 100)}%"),),
            )
        self.progressChanged.emit()

    @Slot(int, object)
    def _apply_analysis_outcome(self, generation: int, raw_outcome: object) -> None:
        if generation != self._analysis_generation or not isinstance(
            raw_outcome, AnalysisOutcome
        ):
            return
        self._analysis_token = None
        if raw_outcome.cancelled:
            self._analysis_state = "idle"
            self._sync_elapsed_timer()
            self.readinessChanged.emit()
            return
        if raw_outcome.result is None:
            self._analysis_state = "error"
            self._analysis_progress = 0.0
            detail = raw_outcome.error or "The APK could not be analyzed."
            self._set_notice(detail, "error")
            self._record_event(
                "ANALYSIS",
                "APK analysis failed",
                (("After", self._elapsed(self._analysis_started_at)), ("Reason", detail)),
            )
            self._sync_elapsed_timer()
            self.readinessChanged.emit()
            return
        if self._bundle is None or not self._same_file(
            self._bundle.apk, raw_outcome.result.apk
        ):
            # The generation matched, so this is the current bundle; never leave the
            # dashboard stuck in "analyzing" because the adapter resolved a symlink.
            self._analysis_state = "error"
            self._analysis_progress = 0.0
            self._set_notice("The analyzed APK no longer matches the selected source.", "error")
            self._sync_elapsed_timer()
            self.readinessChanged.emit()
            return

        result = raw_outcome.result
        analyzed_bundle = raw_outcome.bundle
        assert analyzed_bundle is not None
        self._bundle_size = raw_outcome.size
        self._older_firmware_supported = result.has_legacy_loader
        self._bundle = replace(
            analyzed_bundle,
            package_name=result.package_name,
            version_code=result.version_code,
            game_name=(
                result.app_label
                if result.app_label and not result.app_label.startswith("@")
                else self._bundle.game_name
            ),
            signer_identity=result.signer_identity,
            signer_lineage=result.signer_lineage,
        )
        self._package_id = self._suggested_package(result.package_name)
        self._app_label = ""
        library_handled = self._restore_library_identity(result.package_name)
        self._analysis_state = "ready"
        self._analysis_progress = 1.0
        self._analysis_message = "APK checked"
        self._sync_elapsed_timer()
        self.bundleChanged.emit()
        self.packageIdChanged.emit()
        self._record_event(
            "ANALYSIS",
            "APK analysis complete",
            (
                ("Duration", self._elapsed(self._analysis_started_at)),
                ("Package", result.package_name),
                ("Version code", result.version_code or "Not reported"),
                ("CPU architectures", ", ".join(result.abis) or "None detected"),
                (
                    "Source signer",
                    result.signer_identity.full_name
                    if result.signer_identity is not None
                    else "Unrecognized or unavailable",
                ),
                ("SHA-256", result.sha256),
                (
                    "Older-firmware patch",
                    "Available for this APK" if result.has_legacy_loader else "Not applicable",
                ),
            ),
        )
        self._refresh_preflight(preserve_notice=library_handled)

    def _suggested_package(self, original: str) -> str:
        """Original package plus the user's default tag (``.mr`` unless changed)."""
        if not original:
            return ""
        for tag in (self._settings.default_tag, "mr"):
            try:
                return with_tag(original, tag)
            except ValueError:
                continue
        return ""

    @Slot(str)
    def setDefaultTag(self, value: str) -> None:
        tag = value.strip().lstrip(".").strip()
        if not tag:
            self._set_notice("Enter a tag such as mr, dev, or test.", "warning")
            self.settingsChanged.emit()
            return
        try:
            with_tag("com.example.game", tag)
        except ValueError as exc:
            self._set_notice(str(exc), "error")
            self.settingsChanged.emit()
            return
        if tag == self._settings.default_tag:
            return
        if not self._commit_settings(self._settings.with_value("default_tag", tag)):
            return
        self._set_notice(f"New games will be suggested with the .{tag} tag.", "success")
        self._record_activity(f"Default app ID tag set: .{tag}")

    @Slot(str)
    def setLabelSuffix(self, value: str) -> None:
        suffix = " ".join(value.split())
        if suffix == self._settings.label_suffix:
            self.settingsChanged.emit()
            return
        if not self._commit_settings(self._settings.with_value("label_suffix", suffix)):
            return
        self.packageIdChanged.emit()  # the Display name ghost text shows the suffix
        if suffix:
            self._set_notice(f"Renamed copies will be shown as “Game {suffix}”.", "success")
        else:
            self._set_notice("Renamed copies keep the original display name.", "success")
        self._record_activity(f"Display-name suffix set: {suffix!r}")

    @Property(list, notify=deviceChanged)
    def deviceChoices(self) -> list[dict[str, str]]:
        return [{"serial": serial, "label": label} for serial, label in self._device.candidates]

    @Property(list, notify=settingsChanged)
    def savedWirelessDevices(self) -> list[dict[str, str]]:
        return [dict(item) for item in self._settings.wireless_devices]

    @Property(list, notify=deviceChanged)
    def deviceMenuEntries(self) -> list[dict[str, object]]:
        """Rows for the connection dropdown: attached, saved wireless Quests, actions."""
        entries: list[dict[str, object]] = []
        current_serial = self._device.serial
        if self._device.candidates:
            entries.append({"kind": "header", "label": "Attached devices", "value": ""})
            for serial, label in self._device.candidates:
                entries.append(
                    {
                        "kind": "attached",
                        "label": label,
                        "value": serial,
                        "checked": serial == self._settings.preferred_device_serial,
                    }
                )
        elif self._device.connected:
            entries.append({"kind": "header", "label": "Connected", "value": ""})
            label = self._device_title()
            if ":" in current_serial:
                label += f"  •  Wi-Fi {current_serial}"
            elif current_serial:
                label += f"  •  {current_serial}"
            entries.append(
                {"kind": "attached", "label": label, "value": current_serial, "checked": True}
            )
        else:
            entries.append({"kind": "header", "label": "Quest", "value": ""})
            entries.append(
                {
                    "kind": "hint",
                    "label": f"{self._device_title()} — {self._device.detail}".rstrip(" —"),
                    "value": "",
                }
            )
        saved = self._settings.wireless_devices
        if self.wirelessSupported:
            entries.append({"kind": "header", "label": "Saved wireless Quests", "value": ""})
            if saved:
                for item in saved:
                    address = item["address"]
                    name = item.get("label") or "Quest"
                    entries.append(
                        {
                            "kind": "wireless",
                            "label": name,
                            "detail": address,
                            "value": address,
                            "checked": address == current_serial,
                        }
                    )
            else:
                entries.append(
                    {
                        "kind": "hint",
                        "label": "None saved yet. Connect once and it appears here.",
                        "value": "",
                    }
                )
            entries.append({"kind": "separator", "label": "", "value": ""})
            if self._device.connected and ":" not in current_serial:
                entries.append(
                    {"kind": "enable", "label": "Enable wireless ADB over USB", "value": ""}
                )
            if ":" in current_serial:
                entries.append(
                    {"kind": "disconnect", "label": "Disconnect wireless", "value": ""}
                )
            entries.append({"kind": "settings", "label": "Connect to an address…", "value": ""})
        for entry in entries:
            entry.setdefault("checked", False)
            entry.setdefault("detail", "")
        return entries

    @Slot(str, str)
    def activateDeviceMenuEntry(self, kind: str, value: str) -> None:
        if kind == "attached":
            self.selectDevice(value)
        elif kind == "wireless":
            if value == self._device.serial and self._device.connected:
                return
            self.connectWireless(value)
        elif kind == "enable":
            self.enableWirelessOverUsb()
        elif kind == "disconnect":
            self.disconnectWireless()
        elif kind == "refresh":
            self.refreshDevice()

    @Slot(str)
    def forgetWirelessDevice(self, address: str) -> None:
        if not address.strip():
            return
        self._commit_settings(self._settings.without_wireless_device(address))
        self._record_activity(f"Saved wireless Quest forgotten: {address.strip()}")
        self.deviceChanged.emit()

    @Slot(str, str)
    def renameWirelessDevice(self, address: str, label: str) -> None:
        if not address.strip():
            return
        self._commit_settings(self._settings.with_wireless_device(address, label))
        self.deviceChanged.emit()

    @Slot(str)
    def selectDevice(self, serial: str) -> None:
        """Pin one of several attached devices; remembered for future sessions."""
        serial = serial.strip()
        setter = getattr(self._device_service, "set_preferred_serial", None)
        if callable(setter):
            setter(serial)
        self._commit_settings(self._settings.with_value("preferred_device_serial", serial))
        self._record_activity(f"Preferred device selected: {serial or 'automatic'}")
        self.refreshDevice()

    # ------------------------------------------------------------ wireless ADB

    @Property(bool, notify=deviceChanged)
    def wirelessBusy(self) -> bool:
        return self._wireless_busy

    @Property(str, notify=deviceChanged)
    def wirelessStatus(self) -> str:
        return self._wireless_status

    @Property(str, notify=deviceChanged)
    def wirelessTone(self) -> str:
        return self._wireless_tone

    @Property(bool, notify=deviceChanged)
    def wirelessSupported(self) -> bool:
        return callable(getattr(self._device_service, "connect_wireless", None))

    @Property(bool, notify=deviceChanged)
    def isWirelessDevice(self) -> bool:
        return ":" in self._device.serial

    @Property(str, notify=deviceChanged)
    def currentSerial(self) -> str:
        return self._device.serial

    @Slot(str)
    def connectWireless(self, address: str) -> None:
        self._start_wireless("connect", address)

    @Slot()
    def disconnectWireless(self) -> None:
        address = (
            self._device.serial if ":" in self._device.serial else ""
        ) or self._settings.last_wireless_address
        if not address:
            self._set_wireless_status("No wireless headset is connected.", "warning")
            return
        self._start_wireless("disconnect", address)

    @Slot(str)
    def disconnectWirelessAddress(self, address: str) -> None:
        if address.strip():
            self._start_wireless("disconnect", address.strip())

    @Slot()
    def disconnectAllWireless(self) -> None:
        self._start_wireless("disconnect", "")

    @Slot()
    def forgetAllWirelessDevices(self) -> None:
        if not self._settings.wireless_devices:
            return
        self._commit_settings(self._settings.with_value("wireless_devices", []))
        self._record_activity("All saved wireless Quests forgotten.")
        self.deviceChanged.emit()

    @Slot(str)
    def copyWirelessCommand(self, address: str) -> None:
        """Copy an ``adb connect`` line for use in a terminal or another tool."""
        if address.strip():
            self.copyText(f"adb connect {address.strip()}")

    @Slot()
    def enableWirelessOverUsb(self) -> None:
        if not self._device.connected or not self._device.serial or ":" in self._device.serial:
            self._set_wireless_status(
                "Connect the headset by USB first, then enable wireless ADB.", "warning"
            )
            return
        self._start_wireless("enable", self._device.serial)

    def _set_wireless_status(self, message: str, tone: str = "neutral") -> None:
        self._wireless_status = message
        self._wireless_tone = tone
        self.deviceChanged.emit()

    def _start_wireless(self, action: str, value: str) -> None:
        service = self._device_service
        if self._wireless_busy or not callable(getattr(service, "connect_wireless", None)):
            return
        self._wireless_busy = True
        labels = {
            "connect": f"Connecting to {value.strip()}…",
            "disconnect": f"Disconnecting {value or 'all wireless devices'}…",
            "enable": "Switching the headset to wireless ADB…",
        }
        self._set_wireless_status(labels[action])

        def worker() -> None:
            try:
                if action == "connect":
                    # Save the address the way ADB reports it, not the way it was typed.
                    address = normalize_wireless_address(value)
                    detail = service.connect_wireless(address)  # type: ignore[attr-defined]
                elif action == "disconnect":
                    detail = service.disconnect_wireless(value)  # type: ignore[attr-defined]
                    address = value
                else:
                    address = service.enable_wireless(value)  # type: ignore[attr-defined]
                    detail = f"Connected wirelessly at {address}. You can unplug the cable."
                self.wirelessOutcomeReady.emit((action, address, detail, ""))
            except Exception as exc:  # the UI must always leave the busy state
                self.wirelessOutcomeReady.emit((action, value, "", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    @Slot(object)
    def _apply_wireless_outcome(self, raw: object) -> None:
        if not isinstance(raw, tuple) or len(raw) != 4:
            return
        action, address, detail, error = raw
        self._wireless_busy = False
        if error:
            self._set_wireless_status(str(error), "error")
            self._record_event("DEVICE", f"Wireless ADB {action} failed", (("Reason", error),))
            return
        if action in {"connect", "enable"}:
            normalized = str(address).strip()
            updated = self._settings.with_value("last_wireless_address", normalized)
            label = ""
            for item in self._settings.wireless_devices:
                # Older versions saved the typed text, which never matched the headset.
                try:
                    same = normalize_wireless_address(item["address"]) == normalized
                except OSError:
                    continue
                if same and item["address"] != normalized:
                    label = label or item.get("label", "")
                    updated = updated.without_wireless_device(item["address"])
            if any(item["address"] == normalized and item.get("label")
                   for item in updated.wireless_devices):
                label = ""
            updated = updated.with_wireless_device(
                normalized,
                label,
                last_connected=dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M"),
            )
            self._commit_settings(updated)
            setter = getattr(self._device_service, "set_preferred_serial", None)
            if callable(setter):
                setter(normalized)
                self._commit_settings(
                    self._settings.with_value("preferred_device_serial", normalized)
                )
        self._set_wireless_status(str(detail), "success")
        self._record_event("DEVICE", f"Wireless ADB {action}", (("Address", str(address)),))
        self.refreshDevice()

    @staticmethod
    def _same_file(first: Path, second: Path) -> bool:
        if first == second:
            return True
        try:
            return first.resolve() == second.resolve()
        except OSError:
            return False

    def _reset_build_presentation(self) -> None:
        """Forget a finished/failed build so labels and progress describe the new target."""
        self._build_result = None
        self._built_request = None
        self._build_state = "idle"
        self._build_progress = 0.0
        self._build_message = ""

    def _restore_library_identity(self, original_package: str) -> bool:
        library = self._library_controller
        if library is None or not original_package:
            self._pending_library_profile_id = ""
            self._pending_library_package = ""
            return False
        requested_id = self._pending_library_profile_id
        requested = library.profile(requested_id)
        requested_package = self._pending_library_package
        self._pending_library_profile_id = ""
        self._pending_library_package = ""
        if requested_id and requested is None:
            self._package_id = ""
            self._set_notice(
                "Reconnect the headset and refresh Library to load the saved key.", "error"
            )
            return True
        if requested_package and requested is None:
            if original_package != requested_package:
                self._matched_library_profile_id = ""
                self._direct_library_update_package = requested_package
                self._package_id = ""
                self._set_notice(
                    "That APK belongs to a different app than the one selected on the Quest.",
                    "error",
                )
                self._record_event(
                    "LIBRARY",
                    "Direct update package did not match",
                    (("Expected", requested_package), ("Selected", original_package)),
                )
                return True
            self._matched_library_profile_id = ""
            self._direct_library_update_package = requested_package
            self._package_id = requested_package
            installed = library.installed_version(requested_package)
            current = self._bundle.version_code if self._bundle else ""
            detail = f" {installed} → {current}." if installed and current else "."
            self._set_notice(
                "Update matched the selected Quest app; it will be installed with its "
                "original signature" + detail,
                "success",
            )
            self._record_event(
                "LIBRARY",
                "Direct Quest app update matched",
                (
                    ("Package", requested_package),
                    ("Installed version", installed or "Not reported"),
                    ("Selected version", current or "Not reported"),
                ),
            )
            return True
        if requested is None:
            return False
        if requested.original_package != original_package:
            self._matched_library_profile_id = ""
            self._direct_library_update_package = ""
            self._package_id = ""
            self._set_notice(
                "That update belongs to a different game, so the saved identity was not used.",
                "error",
            )
            self._record_event(
                "LIBRARY",
                "Update source did not match the selected game",
                (
                    ("Expected", requested.original_package),
                    ("Selected", original_package),
                ),
            )
            return True
        profile = requested
        current_signer = (
            self._bundle.signer_identity.id
            if self._bundle is not None and self._bundle.signer_identity is not None
            else ""
        )
        if profile.source_signer_id not in {"", "unknown"} and current_signer not in {
            "",
            "unknown",
            profile.source_signer_id,
        }:
            self._matched_library_profile_id = ""
            self._direct_library_update_package = ""
            self._package_id = ""
            self._set_notice(
                "This update has a different original signer, so it can't update the installed "
                "game. Enter a new app ID to install it as a separate copy.",
                "error",
            )
            self._record_event(
                "LIBRARY",
                "Update signer did not match the saved game",
                (
                    ("Expected signer", profile.source_signer_id),
                    ("Selected signer", current_signer),
                ),
            )
            return True
        self._matched_library_profile_id = profile.id
        self._library_update = (profile.id, profile.target_package)
        self._direct_library_update_package = ""
        self._package_id = profile.target_package
        if profile.output_path and not self._settings.replace_source_after_build:
            self._output_parent = Path(profile.output_path).expanduser().parent
            self._output_override = None
        library.select(profile.target_package)
        current = self._bundle.version_code if self._bundle else ""
        previous = library.installed_version(profile.target_package)
        detail = f" Quest {previous} → {current}." if previous and current else "."
        self._set_notice(
            "Saved app ID and signing identity restored automatically" + detail,
            "success",
        )
        self._record_event(
            "LIBRARY",
            "Saved game identity restored",
            (
                ("Game", profile.game_name),
                ("Original package", profile.original_package),
                ("Renamed package", profile.target_package),
                ("Installed Quest version", previous or "Not currently detected"),
                ("Selected version", current or "Not reported"),
            ),
        )
        return True

    def _build_request(self) -> BuildRequest | None:
        output = self._output_folder()
        if self._bundle is None or output is None:
            return None
        identity = self._update_identity()
        return BuildRequest(
            source=self._bundle,
            package_name=self._package_id,
            output_root=output,
            copy_obbs=self._settings.copy_obbs or bool(identity.keystore),
            sign_apk=self._settings.sign_apks,
            patches=(PATCH_ID,)
            if self._settings.older_firmware_patch and self._older_firmware_available()
            else (),
            replace_source=self._settings.replace_source_after_build,
            signing_keystore=identity.keystore,
            signing_metadata=identity.metadata,
            app_label=self._app_label if self._settings.change_display_name else "",
            app_label_suffix=(
                self._settings.label_suffix if self._settings.change_display_name else ""
            ),
            rename_java_packages=self._settings.rename_java_packages,
        )

    @Slot()
    def installBuiltFolder(self) -> None:
        if self._build_result is None:
            self._set_notice("Build a renamed copy before installing it.", "warning")
            return
        result = self._build_result
        built = self._built_request
        bundle = BundleDraft(
            root=result.output_root,
            apk=result.apk,
            obbs=result.obbs,
            manifest=result.manifest,
            game_name=self._bundle.game_name if self._bundle else result.output_root.name,
            package_name=built.package_name if built is not None else self._package_id,
            version_code=self._bundle.version_code if self._bundle else "",
        )
        self._start_bundle_install(bundle)

    @Slot(QUrl)
    def installFinishedFolder(self, url: QUrl) -> None:
        if self._install_state == "running":
            return
        local_path = local_path_from_url(url)
        if local_path is None:
            return
        local = str(local_path)
        try:
            bundle = self._inspector.inspect_folder(Path(local))
        except (BundleSelectionError, OSError) as exc:
            self._set_notice(f"That finished folder cannot be installed: {exc}", "error")
            self._record_activity(f"Install folder rejected: {exc}")
            return
        self._start_bundle_install(bundle)

    @Slot()
    def confirmUninstallAndReinstall(self) -> None:
        """Remove the conflicting Quest app, then install the bundle that was refused."""
        bundle = self._uninstall_candidate
        self._uninstall_candidate = None
        if bundle is None:
            return
        self._start_bundle_install(bundle, allow_existing=True, uninstall_first=True)

    @Slot()
    def cancelUninstallAndReinstall(self) -> None:
        self._uninstall_candidate = None

    def _start_bundle_install(
        self,
        bundle: BundleDraft,
        *,
        retry_only: bool = False,
        allow_existing: bool = False,
        keep_obb_names: tuple[str, ...] = (),
        uninstall_first: bool = False,
        app_removed: bool = False,
    ) -> None:
        if self._install_state == "running":
            return
        if self._library_controller is not None and not bundle.managed_obb_names:
            profile = self._library_controller.profile_for_target(bundle.package_name)
            managed_names = tuple(obb.name for obb in profile.obbs) if profile else ()
            if managed_names:
                bundle = replace(bundle, managed_obb_names=managed_names)
        if self._bundle_installer is None:
            self._set_notice(
                "Finished-folder installation is unavailable in this build.", "error"
            )
            return
        if not bundle.package_name:
            self._set_notice(
                "The finished folder needs a release.manifest with its package ID.",
                "error",
            )
            return
        if not self._device.connected or not self._device.serial:
            self._set_notice("Connect and authorize one Quest before installing.", "warning")
            return
        # Updates, retries and destructive confirmations belong to the Quest
        # that returned the original result, not the latest device poll.
        if (allow_existing or retry_only) and self._device.serial != self._install_serial:
            self._set_notice("The selected Quest changed. Start the install again.", "warning")
            return
        try:
            bundle = replace(bundle, auxiliary_files=bundle.extra_files)
            total_size = bundle.total_size
            required = total_size - (bundle.apk.stat().st_size if retry_only else 0)
        except (OSError, ValueError) as exc:
            self._set_notice(f"Could not check the install files: {exc}", "error")
            return
        if self._device.free_bytes is not None and required > self._device.free_bytes:
            self._set_notice(
                f"This transfer needs {format_bytes(required)}, but the Quest only has "
                f"{format_bytes(self._device.free_bytes)} free.",
                "error",
            )
            return
        if not retry_only:
            self._retry_full_bundle = None
        self._retry_bundle = None
        self._pending_conflict_bundle = None
        self._uninstall_candidate = None
        self._install_serial = self._device.serial
        self._install_generation += 1
        generation = self._install_generation
        token = CancellationToken()
        self._install_token = token
        self._install_started_at = time.monotonic()
        self._install_state = "running"
        self._install_progress = 0.0
        self._last_failure_report = None
        action = "Retrying" if retry_only else "Replacing" if uninstall_first else "Installing"
        self._install_message = f"{action} {bundle.game_name or bundle.root.name}"
        self._install_log_step = self._install_message
        if retry_only:
            self._set_notice(
                f"Retrying {len(bundle.obbs)} OBBs and {len(bundle.extra_files)} extra files…"
            )
        else:
            self._set_notice(
                f"Installing the APK and {len(bundle.obbs)} OBB file"
                f"{'s' if len(bundle.obbs) != 1 else ''} and "
                f"{len(bundle.auxiliary_files or ())} extra files on "
                f"{self._device.model or 'Quest'}…"
            )
        self._record_event(
            "INSTALL",
            "OBB retry started" if retry_only else "Bundle install started",
            (
                ("Folder", str(bundle.root)),
                ("Package", bundle.package_name),
                ("APK", bundle.apk.name),
                ("OBB files", str(len(bundle.obbs))),
                ("Total size", format_bytes(total_size)),
                ("Quest", self._device.model or self._device.serial or "Connected Quest"),
            ),
        )
        self.readinessChanged.emit()
        self._sync_elapsed_timer()
        threading.Thread(
            target=self._install_worker,
            args=(
                generation,
                bundle,
                self._install_serial,
                token,
                retry_only,
                allow_existing,
                keep_obb_names,
                uninstall_first,
                app_removed,
            ),
            daemon=True,
        ).start()

    def _install_worker(
        self,
        generation: int,
        bundle: BundleDraft,
        serial: str,
        token: CancellationToken,
        retry_only: bool,
        allow_existing: bool,
        keep_obb_names: tuple[str, ...] = (),
        uninstall_first: bool = False,
        app_removed: bool = False,
    ) -> None:
        assert self._bundle_installer is not None
        try:

            def progress(value: float, message: str) -> None:
                self.installProgressReady.emit(generation, value, message)

            def log(message: str) -> None:
                self.workerLogReady.emit(f"Install: {message}")

            if uninstall_first:
                # The source may have changed while the confirmation was open.
                # Check every input before removing the existing app and saves.
                verify_build_inventory(bundle)
                for path in (bundle.apk, *bundle.obbs, *bundle.extra_files):
                    token.raise_if_cancelled()
                    if not path.is_file():
                        raise BundleInstallError(f"Replacement file missing: {path.name}")
                    with path.open("rb") as stream:
                        if not stream.read(1) and path == bundle.apk:
                            raise BundleInstallError("The replacement APK is empty.")
                token.raise_if_cancelled()
                self._bundle_installer.verify_replacement(bundle, serial, token)
                progress(0.01, f"Uninstalling {bundle.package_name} from the Quest")
                self._bundle_installer.uninstall_package(bundle.package_name, serial, log=log)
                app_removed = True
                token.raise_if_cancelled()
            if retry_only:
                result = self._bundle_installer.retry_obbs(
                    bundle,
                    serial,
                    token=token,
                    progress=progress,
                    log=log,
                    keep_obb_names=keep_obb_names,
                )
            else:
                result = self._bundle_installer.install_bundle(
                    bundle,
                    serial,
                    token=token,
                    progress=progress,
                    log=log,
                    allow_existing=allow_existing,
                )
            outcome = InstallOutcome(bundle, result=result)
        except InstalledPackageConflict as exc:
            outcome = InstallOutcome(
                bundle,
                conflict_package=exc.package_name,
                downgrade_versions=exc.downgrade_versions,
            )
        except Exception as exc:
            outcome = InstallOutcome(bundle, failure=describe_install_failure(
                bundle, exc, files_only=retry_only, app_removed=app_removed
            ))
        self.installOutcomeReady.emit(generation, outcome)

    @Slot()
    def retryFailedObbs(self) -> None:
        bundle = self._retry_bundle
        full = self._retry_full_bundle
        if bundle is None:
            return
        if self._retry_reinstall or full is None:
            # The APK was never installed: rerun the whole install. Unchanged OBBs are
            # detected by hash and skipped, so only the failed files are transferred.
            self._start_bundle_install(
                bundle, allow_existing=True, app_removed=self._retry_app_removed
            )
            return
        self._start_bundle_install(
            bundle,
            retry_only=True,
            keep_obb_names=tuple(obb.name for obb in full.obbs),
        )

    @Slot()
    def _resume_after_key_check(self) -> None:
        """Repeat a Library update's readiness check when the headset's keys change."""
        library = self._library_controller
        if (
            library is None
            or not self._matched_library_profile_id
            or self._build_result
            or self.isBusy
            or self._library_identity_error() == self._library_error
        ):
            return
        if library.isLoading and not self._library_error:
            return  # A routine refresh. Only its outcome is worth reporting.
        self._refresh_preflight(preserve_notice=self._showing_result())

    def _showing_result(self) -> bool:
        """Whether the notice belongs to a build or install, not to a readiness check."""
        states = {"running", "complete", "failed"}
        return self._build_state in states or self._install_state in states

    @Slot()
    def continuePackageInstall(self) -> None:
        bundle = self._pending_conflict_bundle
        self._pending_conflict_bundle = None
        if bundle is not None:
            self._start_bundle_install(bundle, allow_existing=True)

    @Slot()
    def cancelPackageInstall(self) -> None:
        if self._pending_conflict_bundle is None:
            return
        self._pending_conflict_bundle = None
        self._set_notice("Install cancelled. The existing Quest app was not changed.")
        self._record_activity("Existing-package install cancelled by the user.")
        self.readinessChanged.emit()

    @Slot()
    def cancelInstall(self) -> None:
        if self._install_token is None:
            return
        self._install_token.cancel()
        self._install_message = "Stopping safely"
        self._set_notice("Stopping the install after the current file…", "warning")
        self.readinessChanged.emit()
        self.progressChanged.emit()

    @Slot(int, float, str)
    def _apply_install_progress(self, generation: int, value: float, message: str) -> None:
        if generation != self._install_generation:
            return
        self._install_progress = min(1.0, max(0.0, value))
        self._install_message = message
        if message != self._install_log_step:
            self._install_log_step = message
            self._record_event(
                "INSTALL",
                message,
                (("Progress", f"{round(self._install_progress * 100)}%"),),
            )
        self.progressChanged.emit()

    @Slot(int, object)
    def _apply_install_outcome(self, generation: int, raw_outcome: object) -> None:
        if generation != self._install_generation or not isinstance(
            raw_outcome, InstallOutcome
        ):
            return
        self._install_token = None
        if raw_outcome.conflict_package:
            self._install_state = "idle"
            self._install_progress = 0.0
            versions = raw_outcome.downgrade_versions
            self._pending_conflict_bundle = replace(
                raw_outcome.bundle, confirmed_downgrade=versions
            )
            self._set_notice(
                f"{raw_outcome.conflict_package} is already installed on the Quest.",
                "warning",
            )
            self._record_activity(f"Existing package detected: {raw_outcome.conflict_package}.")
            if versions:
                self.downgradeRequested.emit(raw_outcome.conflict_package, *versions)
            else:
                self.packageConflictRequested.emit(raw_outcome.conflict_package)
        elif raw_outcome.failure is not None:
            self._apply_install_failure(raw_outcome.bundle, raw_outcome.failure)
        else:
            full_bundle = self._retry_full_bundle
            self._retry_bundle = None
            self._retry_full_bundle = None
            assert raw_outcome.result is not None
            self._install_state = "complete"
            self.jobFinished.emit("Install verified", raw_outcome.bundle.package_name)
            self._install_progress = 1.0
            self._last_failure_report = None
            obb_count = len(raw_outcome.result.obbs)
            if full_bundle is not None:
                # A retry re-sends only the failed subset; report the whole game.
                obb_count = max(obb_count, len(full_bundle.obbs))
                raw_outcome = replace(raw_outcome, bundle=full_bundle)
            assert raw_outcome.result is not None
            uploaded_obbs = sum(item.action == "uploaded" for item in raw_outcome.result.obbs)
            reused_obbs = sum(
                item.action == "renamed on Quest" for item in raw_outcome.result.obbs
            )
            unchanged_obbs = sum(item.action == "unchanged" for item in raw_outcome.result.obbs)
            link_warning = raw_outcome.bundle.skipped_links_warning
            self._set_notice(
                f"Install verified: APK and {obb_count} OBB file"
                f"{'s' if obb_count != 1 else ''} and "
                f"{len(raw_outcome.bundle.extra_files)} extra files synchronized on the Quest."
                + (f" {link_warning}" if link_warning else ""),
                "warning" if link_warning else "success",
            )
            self._record_event(
                "INSTALL",
                "Install completed and verified on Quest",
                (
                    ("Duration", self._elapsed(self._install_started_at)),
                    ("Package", raw_outcome.result.package_name),
                    ("APK verification", "Installed package confirmed"),
                    (
                        "OBB verification",
                        f"{obb_count} remote file sizes confirmed; "
                        f"{uploaded_obbs} upload checksum-verified",
                    ),
                    ("OBBs uploaded", str(uploaded_obbs)),
                    ("OBBs reused on Quest", str(reused_obbs)),
                    ("OBBs already current", str(unchanged_obbs)),
                    ("Local source", str(raw_outcome.bundle.root)),
                ),
            )
            if self._library_controller is not None:
                original_package = ""
                if (
                    self._matched_library_profile_id
                    and self._install_serial == self._device.serial
                ):
                    matched = self._library_controller.profile(self._matched_library_profile_id)
                    # "Install finished folder" may have installed another game meanwhile.
                    if (
                        matched is not None
                        and matched.target_package == raw_outcome.bundle.package_name
                    ):
                        original_package = matched.original_package
                try:
                    profile = self._library_controller.record_install(
                        raw_outcome.bundle,
                        raw_outcome.result,
                        self._install_serial,
                        original_package=original_package,
                    )
                    if profile is not None:
                        self.bundleChanged.emit()
                except Exception as exc:
                    self._record_event(
                        "LIBRARY",
                        "Installed game profile could not be saved",
                        (("Reason", str(exc)),),
                    )
            if not self._direct_library_update_package:
                self._delete_source_after_verified_install(raw_outcome.bundle)
        self._sync_elapsed_timer()
        self.readinessChanged.emit()

    def _apply_install_failure(self, bundle: BundleDraft, failure: InstallFailure) -> None:
        self._install_progress = 0.0
        self._retry_bundle = failure.retry
        self._retry_reinstall = not failure.files_only
        self._retry_app_removed = failure.app_removed
        if failure.retry is None:
            self._retry_full_bundle = None
        else:
            # A partial retry must still report on, and clean up after, the whole game.
            previous = self._retry_full_bundle
            if previous is None or (
                previous.root != bundle.root
                or previous.apk != bundle.apk
                or previous.package_name != bundle.package_name
            ):
                self._retry_full_bundle = bundle
        if failure.cancelled:
            self._install_state = "idle"
            self._set_notice(
                "Install cancelled safely. Existing source files were kept.", "warning"
            )
            self._record_event(
                "INSTALL",
                "Install cancelled safely",
                (("After", self._elapsed(self._install_started_at)),),
            )
            return
        if failure.downgrade:
            self._uninstall_candidate = bundle
            self.uninstallSuggested.emit(bundle.package_name, failure.message)
        self._install_state = "failed"
        self._last_failure_report = self._report_in(bundle.root)
        title = "Install incomplete" if failure.apk_installed else "Install failed"
        self._set_notice(f"{title}: {failure.message}", "error")
        self.jobFinished.emit(title, failure.message)
        pending = failure.retry if failure.files_only else None
        self._record_event(
            "INSTALL",
            "Install failed",
            (
                ("After", self._elapsed(self._install_started_at)),
                ("Reason", failure.message),
                ("Pending OBB files", str(len(pending.obbs) if pending else 0)),
                (
                    "Pending extra files",
                    str(len(pending.auxiliary_files or ()) if pending else 0),
                ),
            ),
        )

    @Slot(QUrl)
    def backupSigningKey(self, url: QUrl) -> None:
        local = url.toLocalFile() if url.isLocalFile() else url.toString()
        if local:
            self._start_signing_operation("backup", Path(local), replace_existing=False)

    @Slot(QUrl)
    def restoreSigningKey(self, url: QUrl) -> None:
        if self._signing_manager is None or self._signing_busy:
            return
        local_path = local_path_from_url(url)
        if local_path is None:
            return
        local = str(local_path)
        source = Path(local).expanduser().resolve()
        self._start_signing_operation("restore", source, replace_existing=False)

    @Slot()
    def confirmSigningKeyRestore(self) -> None:
        source = self._pending_restore
        self._pending_restore = None
        if source is not None:
            self._start_signing_operation("restore", source, replace_existing=True)

    @Slot()
    def cancelSigningKeyRestore(self) -> None:
        self._pending_restore = None

    def _start_signing_operation(
        self,
        action: str,
        folder: Path,
        *,
        replace_existing: bool,
        automatic: bool = False,
    ) -> None:
        if self._signing_manager is None or self.isBusy:
            return
        self._signing_busy = True
        self._automatic_signing_backup = automatic and action == "backup"
        self._emit_signing_changed()
        self.readinessChanged.emit()
        self._set_notice(
            "Creating a private signing-key backup…"
            if action == "backup"
            else "Validating and restoring the signing identity…"
        )
        threading.Thread(
            target=self._signing_operation_worker,
            args=(action, folder, replace_existing),
            daemon=True,
        ).start()

    def _signing_operation_worker(
        self,
        action: str,
        folder: Path,
        replace_existing: bool,
    ) -> None:
        assert self._signing_manager is not None
        try:
            if action == "backup":
                backup = self._signing_manager.backup_to(
                    folder,
                    log=lambda message: self.workerLogReady.emit(f"Signing: {message}"),
                )
                outcome = SigningOperationOutcome(action, backup=backup)
            else:
                restore = self._signing_manager.restore_from(
                    folder,
                    replace_existing=replace_existing,
                    log=lambda message: self.workerLogReady.emit(f"Signing: {message}"),
                )
                outcome = SigningOperationOutcome(action, restore=restore)
        except SigningIdentityAlreadyExists:
            outcome = SigningOperationOutcome(
                action,
                source=folder,
                confirmation_required=True,
            )
        except Exception as exc:
            outcome = SigningOperationOutcome(action, error=str(exc))
        self.signingOutcomeReady.emit(outcome)

    @Slot(object)
    def _apply_signing_outcome(self, raw_outcome: object) -> None:
        if not isinstance(raw_outcome, SigningOperationOutcome):
            return
        automatic_backup = self._automatic_signing_backup
        self._automatic_signing_backup = False
        self._signing_busy = False
        self._emit_signing_changed()
        self.readinessChanged.emit()
        if raw_outcome.confirmation_required:
            assert raw_outcome.source is not None
            self._pending_restore = raw_outcome.source
            self._set_notice(
                "The backup is valid. Confirm whether it should replace the current identity.",
                "warning",
            )
            self.signingRestoreConfirmationRequested.emit(str(raw_outcome.source))
            return
        if raw_outcome.error:
            self._set_notice(raw_outcome.error, "error")
            self._record_activity(f"Signing {raw_outcome.action} failed: {raw_outcome.error}")
            return
        if raw_outcome.backup is not None:
            destination = raw_outcome.backup.destination
            self._set_notice(f"Signing key backed up to {destination.name}.", "success")
            self._record_activity(f"Signing-key backup created: {destination}")
            if automatic_backup:
                self.signingBackupCompletedRequested.emit(str(destination))
            return
        assert raw_outcome.restore is not None
        if self._library_controller is not None:
            self._library_controller.refreshKeyHealth()
        recovery = raw_outcome.restore.recovery
        message = "Signing identity restored and ready for future builds."
        if recovery is not None:
            message += f" The previous identity was kept in {recovery.name}."
        self._set_notice(message, "success")
        self._record_activity(f"Signing identity restored from {raw_outcome.restore.source}")

    def _delete_source_after_verified_install(self, installed: BundleDraft) -> None:
        if not self._settings.delete_source_after_install:
            return
        source = installed.root.resolve()
        report = source / "quest-renamer-report.json"
        if (
            source == Path.home().resolve()
            or source.parent == source
            or installed.apk.parent.resolve() != source
            or not installed.apk.is_file()
            or not report.is_file()
        ):
            self._set_notice(
                "Install succeeded, but the local folder was kept because it is not a "
                "verified Quest APK Renamer output.",
                "warning",
            )
            self._record_activity(f"Installed-folder cleanup safety check rejected: {source}")
            return
        self._set_notice("Install verified. Moving the installed folder to Trash…")
        threading.Thread(
            target=self._source_cleanup_worker,
            args=(source, installed),
            daemon=True,
        ).start()

    def _source_cleanup_worker(self, source: Path, installed: BundleDraft) -> None:
        try:
            output = inspect_managed_output(installed.root, installed=installed)
            if output.root != source:
                raise ManagedOutputError("The installed folder changed during cleanup.")
            if self._move_to_trash is not None:
                self._move_to_trash(source)
                outcome = CleanupOutcome(source, moved_to_trash=True)
            else:
                shutil.rmtree(source)
                outcome = CleanupOutcome(source)
        except (OSError, ValueError) as exc:
            outcome = CleanupOutcome(source, str(exc))
        self.sourceCleanupReady.emit(outcome)

    @Slot(object)
    def _apply_source_cleanup(self, raw_outcome: object) -> None:
        if not isinstance(raw_outcome, CleanupOutcome):
            return
        if raw_outcome.error:
            self._set_notice(
                "Install succeeded, but the source folder could not be deleted: "
                f"{raw_outcome.error}",
                "warning",
            )
            self._record_activity(f"Source cleanup failed: {raw_outcome.error}")
            return
        if self._build_result is not None and (
            self._build_result.output_root.resolve() == raw_outcome.source.resolve()
        ):
            self._build_result = None
            self._build_state = "idle"
            self._build_progress = 0.0
        if self._bundle is not None and (
            self._bundle.root.resolve() == raw_outcome.source.resolve()
        ):
            self._bundle = None
            self._package_id = ""
            self._app_label = ""
            self._analysis_state = "idle"
            self._preflight = None
            self.bundleChanged.emit()
            self.packageIdChanged.emit()
            self.outputChanged.emit()
        self._set_notice(
            f"Install verified. {raw_outcome.source.name} was "
            + ("moved to Trash." if raw_outcome.moved_to_trash else "deleted."),
            "success",
        )
        self._record_activity(
            f"Cleaned up installed folder after verified install: {raw_outcome.source}"
        )
        self.readinessChanged.emit()

    def _refresh_preflight(self, *, preserve_notice: bool = False) -> None:
        self._preflight_generation += 1
        self._pending_preflight = None
        self._preflight_pending = False
        self._preflight = None
        if self._direct_library_update_package:
            self._preflight = None
            library_error = self._library_identity_error()
            if library_error:
                self._set_notice(library_error, "warning")
            self.readinessChanged.emit()
            return
        request = self._build_request()
        library_error = self._library_identity_error()
        self._library_error = library_error
        if library_error:
            self._preflight = None
            # The finished build is what matters now, not whether it could be repeated.
            if self._build_result is None and not (preserve_notice and self._showing_result()):
                self._set_notice(library_error, "warning")
            self.readinessChanged.emit()
            return
        if self._source_scanning or self._preflight_service is None or request is None:
            self.readinessChanged.emit()
            return
        self._preflight_pending = True
        self._preflight_preserve_notice = preserve_notice
        self._pending_preflight = (
            self._preflight_generation, self._preflight_service, request, self._device
        )
        self.readinessChanged.emit()
        self._start_pending_preflight()

    def _start_pending_preflight(self) -> None:
        if self._preflight_running or self._pending_preflight is None:
            return
        pending, self._pending_preflight = self._pending_preflight, None
        self._preflight_running = True
        threading.Thread(target=self._check_preflight, args=pending, daemon=True).start()

    def _check_preflight(
        self, generation: int, service: PreflightService, request: BuildRequest,
        device: DeviceSnapshot,
    ) -> None:
        try:
            result = service.check(request, device=device)
        except Exception as exc:
            self.preflightReady.emit(generation, None, str(exc))
        else:
            self.preflightReady.emit(generation, result, "")

    @Slot(int, object, str)
    def _apply_preflight(
        self, generation: int, result: PreflightResult | None, error: str
    ) -> None:
        self._preflight_running = False
        self._start_pending_preflight()
        if generation != self._preflight_generation or self._bundle is None:
            return
        self._preflight_pending = False
        if result is None:
            self._preflight = None
            self._preflight_failed = True
            self._set_notice(f"The build checks could not finish: {error}", "error")
            self._record_activity(f"Preflight failed: {error}")
            self.readinessChanged.emit()
            return
        self._preflight_failed = False
        self._preflight = result
        tone = (
            "success" if self._preflight.ready and not self._preflight.warnings else "warning"
        )
        busy_or_done = self._showing_result()
        if not self._preflight_preserve_notice and not busy_or_done:
            self._set_notice(self._preflight.summary, tone)
        elif not busy_or_done:
            # Keep the Library's message, but never hide that files will be left out.
            for check in result.warnings:
                if check.key == "linked_files" and check.detail not in self._notice:
                    self._set_notice(
                        f"{self._notice} {check.detail}",
                        "error" if self._notice_tone == "error" else "warning",
                    )
        self.readinessChanged.emit()

    @Slot(str)
    def applyTag(self, tag: str) -> None:
        if not self._bundle or not self._bundle.package_name:
            self._set_notice(
                "APK analysis must identify the original package first.",
                "warning",
            )
            return
        try:
            self.setPackageId(with_tag(self._bundle.package_name, tag))
        except ValueError as exc:
            self._set_notice(str(exc), "error")

    @Slot()
    def requestBuild(self) -> None:
        self._request_build()

    def _request_build(self, *, replace_output: bool = False) -> None:
        if self._build_state == "running":
            assert self._build_token is not None
            self._build_token.cancel()
            self._build_message = "Stopping after the current safe point"
            self._set_notice("Cancelling safely…", "warning")
            self.readinessChanged.emit()
            self.progressChanged.emit()
            return
        if self._build_result is not None:
            self._open_local_path(self._build_result.output_root, "finished folder")
            return
        if self._direct_library_update_package:
            if not self._can_install_direct_library_update():
                self._set_notice(
                    self._library_identity_error()
                    or "Connect and authorize one Quest before installing the update.",
                    "warning",
                )
                return
            assert self._bundle is not None
            self._start_bundle_install(self._bundle)
            return
        conflict = self._output_conflict()
        if not replace_output and conflict is not None and self._can_build():
            alternative = self._numbered_output(conflict)
            self._pending_output_conflict = conflict
            self.outputConflictRequested.emit(str(conflict), str(alternative))
            return
        if not self._can_build():
            if self._source_scanning or self._preflight_pending:
                return
            self._set_notice(
                self._library_identity_error()
                or self._package_error()
                or "Choose a game folder first.",
                "warning",
            )
            return
        assert self._build_engine is not None
        request = self._build_request()
        assert request is not None
        request = replace(request, replace_output=replace_output)
        self._build_generation += 1
        generation = self._build_generation
        token = CancellationToken()
        self._build_token = token
        self._active_build_request = request
        self._build_started_at = time.monotonic()
        self._build_log_step = "Preparing isolated workspace"
        self._build_state = "running"
        self._build_progress = 0.0
        self._build_message = "Preparing isolated workspace"
        self._last_failure_report = None
        patch_only = self._patch_only_build()
        if patch_only and request.replace_source:
            self._set_notice(
                "Building and verifying the patched APK before changing the folder."
            )
        elif patch_only:
            self._set_notice(
                "Applying the patch in a separate copy. The source stays untouched."
            )
        elif request.replace_source:
            self._set_notice(
                "Building and verifying the new APK before changing the folder."
            )
        else:
            self._set_notice("Building a separate copy. The source stays untouched.")
        self._record_event(
            "BUILD",
            "Renamed bundle build started",
            (
                ("Source", str(request.source.root)),
                ("Output", str(request.output_root)),
                (
                    "Package ID",
                    f"{request.source.package_name} → {request.package_name}",
                ),
                (
                    "Output mode",
                    "Rename in place" if request.replace_source else "Separate copy",
                ),
                ("Signing", "Enabled" if request.sign_apk else "Disabled"),
                ("OBB files", str(len(request.source.obbs) if request.copy_obbs else 0)),
                ("Patches", ", ".join(request.patches) or "None"),
            ),
        )
        self.readinessChanged.emit()
        self._sync_elapsed_timer()
        threading.Thread(
            target=self._build_worker,
            args=(generation, request, token, self._preflight_service, self._device),
            daemon=True,
        ).start()

    @Slot()
    def cancelOutputConflict(self) -> None:
        if self._pending_output_conflict is None:
            return
        self._pending_output_conflict = None
        self._set_notice("Build cancelled. The existing output folder was not changed.")
        self._record_activity("Build cancelled at the existing-output prompt.")

    @Slot()
    def useNumberedOutput(self) -> None:
        conflict = self._pending_output_conflict
        self._pending_output_conflict = None
        if conflict is None or conflict != self._output_folder():
            return
        self._output_override = self._numbered_output(conflict)
        self.outputChanged.emit()
        self._record_activity(f"Using available output folder: {self._output_override}")
        self.requestBuild()

    @Slot()
    def replaceExistingOutput(self) -> None:
        conflict = self._pending_output_conflict
        self._pending_output_conflict = None
        if conflict is None or conflict != self._output_conflict():
            self._set_notice("The output folder changed. Nothing was replaced.", "warning")
            self._refresh_preflight()
            return
        self._request_build(replace_output=True)

    def _build_worker(
        self,
        generation: int,
        request: BuildRequest,
        token: CancellationToken,
        preflight: PreflightService | None,
        device: DeviceSnapshot,
    ) -> None:
        assert self._build_engine is not None
        try:
            if preflight is not None:
                checks = preflight.check(request, device=device)
                if not checks.ready:
                    raise BuildError(checks.summary)
            token.raise_if_cancelled()
            result = self._build_engine.build(
                request,
                token=token,
                progress=lambda value, message: self.buildProgressReady.emit(
                    generation, value, message
                ),
                log=lambda message: self.workerLogReady.emit(f"Build: {message}"),
            )
            outcome = BuildOutcome(result=result)
        except BuildError as exc:
            outcome = BuildOutcome(error=str(exc), partial_output=exc.partial_output)
        except OperationCancelled:
            outcome = BuildOutcome(error="Build cancelled safely.")
        except Exception as exc:  # adapter failures become a controlled UI result
            outcome = BuildOutcome(error=str(exc))
        self.buildOutcomeReady.emit(generation, outcome)

    @Slot(int, float, str)
    def _apply_build_progress(self, generation: int, value: float, message: str) -> None:
        if generation != self._build_generation:
            return
        self._build_progress = min(1.0, max(0.0, value))
        self._build_message = message
        if message != self._build_log_step:
            self._build_log_step = message
            self._record_event(
                "BUILD",
                message,
                (("Progress", f"{round(self._build_progress * 100)}%"),),
            )
        self.progressChanged.emit()

    @Slot(int, object)
    def _apply_build_outcome(self, generation: int, raw_outcome: object) -> None:
        if generation != self._build_generation or not isinstance(raw_outcome, BuildOutcome):
            return
        self._build_token = None
        if raw_outcome.result is None:
            self._active_build_request = None
            self._build_state = "failed"
            self._build_progress = 0.0
            message = raw_outcome.error or "The build did not finish."
            tone = "warning" if "cancelled" in message.lower() else "error"
            if tone == "error":
                self.jobFinished.emit("Build failed", message)
            if raw_outcome.partial_output is not None:
                self._last_failure_report = self._report_in(raw_outcome.partial_output)
            self._set_notice(message, tone)
            self._record_event(
                "BUILD",
                "Build stopped",
                (
                    ("After", self._elapsed(self._build_started_at)),
                    ("Reason", message),
                    (
                        "Partial output",
                        str(raw_outcome.partial_output)
                        if raw_outcome.partial_output
                        else "None",
                    ),
                ),
            )
            if raw_outcome.partial_output is not None or self._partial_output is not None:
                self._partial_output = raw_outcome.partial_output
                self.partialOutputChanged.emit()
            self._sync_elapsed_timer()
            self.readinessChanged.emit()
            return
        completed_request = self._active_build_request
        self._active_build_request = None
        self._built_request = completed_request
        self._build_result = raw_outcome.result
        self._last_failure_report = None
        self._build_state = "complete"
        self.jobFinished.emit("Build complete", raw_outcome.result.apk.name)
        self._build_progress = 1.0
        self._build_message = "Build complete"
        self._sync_elapsed_timer()
        signed = completed_request is None or completed_request.sign_apk
        source_was_replaced = self._bundle is not None and (
            raw_outcome.result.output_root.resolve() == self._bundle.root.resolve()
        )
        if source_was_replaced:
            if self._bundle is not None:
                self._bundle = replace(
                    self._bundle,
                    root=raw_outcome.result.output_root,
                    apk=raw_outcome.result.apk,
                    obbs=raw_outcome.result.obbs,
                    manifest=raw_outcome.result.manifest,
                    package_name=self._package_id,
                    data_parent=None,
                    auxiliary_files=None,
                )
                self.bundleChanged.emit()
                self.outputChanged.emit()
            if raw_outcome.result.recovery_root is None:
                self._set_notice(
                    "Folder renamed in place. The new APK is signed and verified."
                    if signed
                    else "Folder renamed in place. The new APK is verified but not signed.",
                    "success",
                )
            else:
                self._set_notice(
                    "Folder renamed in place. Trash was unavailable, so the original "
                    f"APK was kept as {raw_outcome.result.recovery_root.name}.",
                    "warning",
                )
                self._record_activity(
                    f"Original source recovery folder: {raw_outcome.result.recovery_root}"
                )
        else:
            kind = "Patched" if self._patch_only_build() else "Renamed"
            self._set_notice(
                f"{kind} copy built, signed, and verified."
                if signed
                else f"{kind} copy built and verified, but not signed.",
                "success",
            )
        text_report = raw_outcome.result.text_report or (
            raw_outcome.result.output_root / "RENAME-REPORT.txt"
        )
        self._record_event(
            "BUILD",
            "Build completed and verified",
            (
                ("Duration", self._elapsed(self._build_started_at)),
                ("Output", str(raw_outcome.result.output_root)),
                ("APK", raw_outcome.result.apk.name),
                ("OBB files", str(len(raw_outcome.result.obbs))),
                ("References changed", str(raw_outcome.result.rewrite.changed_occurrences)),
                ("Decoded files changed", str(raw_outcome.result.rewrite.changed_files)),
                ("Readable report", str(text_report)),
                ("JSON report", str(raw_outcome.result.report)),
            ),
        )
        if self._library_controller is not None and completed_request is not None:
            try:
                self._library_controller.record_build(
                    completed_request.source,
                    completed_request.package_name,
                    raw_outcome.result,
                    completed_request.patches,
                )
                self.bundleChanged.emit()
            except OSError as exc:
                self._record_event(
                    "LIBRARY",
                    "Game profile could not be saved",
                    (("Reason", str(exc)),),
                )
        self._emit_signing_changed()
        self.readinessChanged.emit()
        self._handle_post_build_key_backup()
        if completed_request is not None:
            self.record_successful_rename(
                completed_request.source.package_name, completed_request.package_name
            )

    def _handle_post_build_key_backup(self) -> None:
        if not self._settings.sign_apks or self._signing_manager is None:
            return
        state = self._signing_manager.state()
        if not state.complete or state.backed_up:
            return
        if self._settings.key_backup_folder:
            folder = Path(self._settings.key_backup_folder).expanduser()
            if folder.is_dir():
                self._start_signing_operation(
                    "backup",
                    folder,
                    replace_existing=False,
                    automatic=True,
                )
                return
            self._record_activity(
                f"Automatic signing-key backup folder is unavailable: {folder}"
            )

    @Property(str, notify=partialOutputChanged)
    def partialBackupFolder(self) -> str:
        recovery = read_build_recovery(self._paths.build_recovery_file)
        if recovery and recovery.staging == self._partial_output and recovery.backup:
            return str(recovery.backup)
        return ""

    def _next_partial(self) -> None:
        recovery = read_build_recovery(self._paths.build_recovery_file)
        self._partial_output = recovery.staging if recovery else None
        self.partialOutputChanged.emit()

    @Slot()
    def discardPartialBuild(self) -> None:
        partial = self._partial_output
        if partial is None:
            return
        # Only engine-created, explicitly returned staging folders are eligible.
        if ".staging-" not in partial.name:
            self._set_notice(
                "The partial folder was not removed because it was not recognized.", "error"
            )
            return
        self._set_notice("Removing the partial build…")

        def worker() -> None:
            try:
                # Never delete a folder that still holds the only copy of a game file.
                restore_moved_files(self._paths.build_recovery_file, partial)
                shutil.rmtree(partial)
                self.partialDiscardReady.emit((partial, ""))
            except OSError as exc:
                self.partialDiscardReady.emit((partial, str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    @Slot(object)
    def _apply_partial_discard(self, raw: object) -> None:
        if not isinstance(raw, tuple) or len(raw) != 2:
            return
        partial, error = raw
        if error:
            self._set_notice(f"The partial folder could not be removed: {error}", "error")
            return
        clear_build_recovery(self._paths.build_recovery_file, partial)
        self._record_activity(f"Removed partial build: {partial}")
        if self._partial_output == partial:
            self._next_partial()
        self._set_notice("Partial build removed.", "success")

    def _return_moved_files(self, partial: Path) -> bool:
        """Keep the recovery record, and say why, while files are still in ``partial``."""
        try:
            restore_moved_files(self._paths.build_recovery_file, partial)
        except OSError as exc:
            self._set_notice(
                f"Some game files are still in {partial} and could not be moved back: {exc}",
                "error",
            )
            return False
        return True

    @Slot()
    def keepPartialBuild(self) -> None:
        if self._partial_output is not None:
            if not self._return_moved_files(self._partial_output):
                return
            self._record_activity(f"Kept partial build: {self._partial_output}")
            clear_build_recovery(
                self._paths.build_recovery_file,
                self._partial_output,
            )
        self._next_partial()

    @Slot()
    def openPartialBuild(self) -> None:
        partial = self._partial_output
        if partial is None or not partial.is_dir():
            self._set_notice("The partial build folder is no longer available.", "warning")
            self.keepPartialBuild()
            return
        if not self._open_local_path(partial, "partial build folder"):
            return
        if not self._return_moved_files(partial):
            return
        self._record_activity(f"Opened and kept partial build: {partial}")
        clear_build_recovery(self._paths.build_recovery_file, partial)
        self._next_partial()

    @Slot()
    def startOver(self) -> None:
        self._source_scanning = False
        self._preflight_generation += 1
        self._pending_preflight = None
        self._preflight_pending = False
        if self._analysis_token is not None:
            self._analysis_token.cancel()
            self._analysis_token = None
        self._analysis_generation += 1
        if self._build_token is not None:
            self._build_token.cancel()
            self._build_token = None
        self._build_generation += 1
        self._bundle = None
        self._package_id = ""
        self._app_label = ""
        self._analysis_state = "idle"
        self._analysis_progress = 0.0
        self._preflight = None
        self._preflight_failed = False
        self._reset_build_presentation()
        self._output_parent = None
        self._output_override = None
        self._pending_output_conflict = None
        self._older_firmware_supported = False
        if self._install_token is not None:
            self._install_token.cancel()
            self._install_token = None
        self._install_generation += 1
        self._install_state = "idle"
        self._install_progress = 0.0
        self._install_message = ""
        self._retry_bundle = None
        self._retry_full_bundle = None
        self._pending_conflict_bundle = None
        self._uninstall_candidate = None
        self._pending_library_profile_id = ""
        self._pending_library_package = ""
        self._matched_library_profile_id = ""
        self._library_update = ("", "")
        self._direct_library_update_package = ""
        self._pending_restore = None
        self._sync_elapsed_timer()
        self.bundleChanged.emit()
        self.packageIdChanged.emit()
        self.outputChanged.emit()
        self.readinessChanged.emit()
        self._set_notice("Choose a game folder to begin.")
        self._record_activity("Workspace cleared.")
