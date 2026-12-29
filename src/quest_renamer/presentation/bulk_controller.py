"""Independent QML-facing controller for sequential bulk build and install jobs."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, ClassVar

from PySide6.QtCore import (
    Property,
    QAbstractListModel,
    QByteArray,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    Qt,
    QUrl,
    Signal,
    Slot,
)

from quest_renamer.domain.analysis import ApkAnalysis
from quest_renamer.domain.build import BuildError, BuildResult
from quest_renamer.domain.bulk import package_with_suffix
from quest_renamer.domain.installation import (
    BundleInstallResult,
    describe_install_failure,
)
from quest_renamer.domain.models import BuildRequest, BundleDraft, DeviceSnapshot
from quest_renamer.domain.operations import CancellationToken, OperationCancelled
from quest_renamer.domain.package_files import mac_metadata
from quest_renamer.domain.package_ids import package_id_error
from quest_renamer.infrastructure.desktop_open import open_local_path
from quest_renamer.infrastructure.local_bundles import BundleSelectionError
from quest_renamer.infrastructure.managed_outputs import inspect_managed_output
from quest_renamer.infrastructure.older_firmware_patch import PATCH_ID
from quest_renamer.infrastructure.settings_store import JsonSettingsStore
from quest_renamer.presentation.shared import write_system_clipboard
from quest_renamer.services.contracts import (
    ApkAnalyzer,
    BuildEngine,
    BulkBundleInspector,
    BundleInstaller,
    PreflightService,
)
from quest_renamer.services.preflight import default_output_folder


@dataclass(frozen=True, slots=True)
class BulkEntry:
    source: BundleDraft
    bundle: BundleDraft
    current_package: str
    target_package: str
    has_legacy_loader: bool = False
    status: str = "Ready"
    detail: str = "Ready for the queue"
    tone: str = "neutral"
    progress: float = 0.0
    built: bool = False
    installed: bool = False
    extra_file_count: int = 0
    custom_id: bool = False
    pending_files: BundleDraft | None = None
    pending_serial: str = ""
    failed_stage: str = ""
    archive_stamp: tuple[int, ...] = ()
    archive_bytes: int = 0
    link_warning: str = ""

    @property
    def data_summary(self) -> str:
        parts: list[str] = []
        if self.source.obbs:
            count = len(self.source.obbs)
            parts.append(f"{count} OBB file{'s' if count != 1 else ''}")
        if self.extra_file_count:
            count = self.extra_file_count
            parts.append(f"{count} extra data file{'s' if count != 1 else ''}")
        return " • ".join(parts) or "APK only"


@dataclass(frozen=True, slots=True)
class BulkOperationOutcome:
    mode: str
    successes: int
    failures: int
    cancelled: bool
    details: tuple[str, ...] = ()


def _apks(paths: Iterable[Path]) -> list[Path]:
    return [
        path for path in paths
        if path.suffix.lower() == ".apk" and not mac_metadata(path.name) and path.is_file()
    ]


def _has_apk(folder: Path) -> bool:
    try:
        return bool(_apks(folder.iterdir()))
    except OSError:
        return False


def _whole_folder(source: BundleDraft) -> bool:
    return not source.selected_as_apk and not source.archive


def _without_copies(entries: list[BulkEntry]) -> tuple[list[BulkEntry], list[BulkEntry]]:
    """Split off copies of a scanned folder's own game, such as a backup subfolder."""
    own = [item for item in entries if item.source.selected_as_apk]
    ids = {item.current_package for item in own}
    others = [item for item in entries if not item.source.selected_as_apk]
    copies = [item for item in others if item.current_package in ids]
    if len(own) == 1 and len(copies) == len(others):
        # Nothing else is in there, so this is one ordinary game folder.
        whole = replace(own[0].source, selected_as_apk=False)
        return [replace(own[0], source=whole, bundle=whole)], copies
    return [item for item in entries if item not in copies], copies


class BulkQueueModel(QAbstractListModel):
    FolderNameRole = int(Qt.ItemDataRole.UserRole) + 1
    FolderPathRole = FolderNameRole + 1
    ApkNameRole = FolderNameRole + 2
    ObbSummaryRole = FolderNameRole + 3
    CurrentPackageRole = FolderNameRole + 4
    TargetPackageRole = FolderNameRole + 5
    StatusRole = FolderNameRole + 6
    DetailRole = FolderNameRole + 7
    ToneRole = FolderNameRole + 8
    ProgressRole = FolderNameRole + 9
    BuiltRole = FolderNameRole + 10
    InstalledRole = FolderNameRole + 11

    _role_names: ClassVar[dict[int, QByteArray]] = {
        FolderNameRole: QByteArray(b"folderName"),
        FolderPathRole: QByteArray(b"folderPath"),
        ApkNameRole: QByteArray(b"apkName"),
        ObbSummaryRole: QByteArray(b"obbSummary"),
        CurrentPackageRole: QByteArray(b"currentPackage"),
        TargetPackageRole: QByteArray(b"targetPackage"),
        StatusRole: QByteArray(b"itemStatus"),
        DetailRole: QByteArray(b"itemDetail"),
        ToneRole: QByteArray(b"itemTone"),
        ProgressRole: QByteArray(b"itemProgress"),
        BuiltRole: QByteArray(b"itemBuilt"),
        InstalledRole: QByteArray(b"itemInstalled"),
    }

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._entries: list[BulkEntry] = []

    def roleNames(self) -> dict[int, QByteArray]:
        return self._role_names

    def rowCount(
        self,
        parent: QModelIndex | QPersistentModelIndex = QModelIndex(),  # noqa: B008
    ) -> int:
        return 0 if parent.isValid() else len(self._entries)

    def data(
        self,
        index: QModelIndex | QPersistentModelIndex,
        role: int = int(Qt.ItemDataRole.DisplayRole),
    ) -> Any:
        if not index.isValid() or not 0 <= index.row() < len(self._entries):
            return None
        entry = self._entries[index.row()]
        values: dict[int, Any] = {
            self.FolderNameRole: entry.source.source_path.name,
            self.FolderPathRole: str(entry.source.source_path),
            self.ApkNameRole: entry.source.apk.name,
            self.ObbSummaryRole: entry.data_summary,
            self.CurrentPackageRole: entry.current_package,
            self.TargetPackageRole: entry.target_package,
            self.StatusRole: entry.status,
            self.DetailRole: entry.detail,
            self.ToneRole: entry.tone,
            self.ProgressRole: entry.progress,
            self.BuiltRole: entry.built,
            self.InstalledRole: entry.installed,
        }
        return values.get(role)

    def entries(self) -> tuple[BulkEntry, ...]:
        return tuple(self._entries)

    def append_many(self, entries: Iterable[BulkEntry]) -> int:
        additions = list(entries)
        if not additions:
            return 0
        first = len(self._entries)
        self.beginInsertRows(QModelIndex(), first, first + len(additions) - 1)
        self._entries.extend(additions)
        self.endInsertRows()
        return len(additions)

    def replace_entry(self, row: int, entry: BulkEntry) -> None:
        if not 0 <= row < len(self._entries):
            return
        self._entries[row] = entry
        index = self.index(row, 0)
        self.dataChanged.emit(index, index, list(self._role_names))

    def remove(self, row: int) -> bool:
        if not 0 <= row < len(self._entries):
            return False
        self.beginRemoveRows(QModelIndex(), row, row)
        self._entries.pop(row)
        self.endRemoveRows()
        return True

    def clear(self) -> None:
        if not self._entries:
            return
        self.beginResetModel()
        self._entries.clear()
        self.endResetModel()


def _stamp(path: Path) -> tuple[int, ...]:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _relocate(bundle: BundleDraft, root: Path) -> BundleDraft:
    """Rebase a validated ZIP selection (including a retry subset) into a fresh workspace."""
    def move(path: Path) -> Path:
        return root / path.relative_to(bundle.root)

    return replace(
        bundle, root=root, apk=move(bundle.apk), workspace=None,
        data_parent=move(bundle.data_parent) if bundle.data_parent else None,
        manifest=move(bundle.manifest) if bundle.manifest else None,
        obbs=tuple(map(move, bundle.obbs)),
        auxiliary_files=tuple(map(move, bundle.auxiliary_files or ())),
    )


class BulkController(QObject):
    queueChanged = Signal()
    busyChanged = Signal()
    statusChanged = Signal()
    optionsChanged = Signal()
    overviewChanged = Signal()
    confirmationRequested = Signal(str, str, str)
    entriesReady = Signal(object, object)
    itemReady = Signal(int, object)
    progressReady = Signal(float, str)
    operationReady = Signal(object)
    libraryBuildReady = Signal(object)
    libraryInstallReady = Signal(object)
    activityMessage = Signal(str)
    renameSucceeded = Signal(str, str)
    jobFinished = Signal(str, str)

    def __init__(
        self,
        *,
        inspector: BulkBundleInspector,
        analyzer: ApkAnalyzer | None,
        preflight_service: PreflightService,
        build_engine: BuildEngine,
        bundle_installer: BundleInstaller,
        settings_store: JsonSettingsStore,
        device_snapshot: Callable[[], DeviceSnapshot],
        external_busy: Callable[[], bool] | None = None,
        move_to_trash: Callable[[Path], None] | None = None,
        path_opener: Callable[[Path], bool] | None = None,
        clipboard_writer: Callable[[str], bool] | None = None,
        record_build: (
            Callable[[BundleDraft, str, BuildResult, tuple[str, ...]], object] | None
        ) = None,
        record_install: (
            Callable[[BundleDraft, BundleInstallResult, str], object] | None
        ) = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._model = BulkQueueModel(self)
        self._path_opener = path_opener or open_local_path
        self._clipboard_writer = clipboard_writer or write_system_clipboard
        self._inspector = inspector
        self._analyzer = analyzer
        self._preflight_service = preflight_service
        self._build_engine = build_engine
        self._bundle_installer = bundle_installer
        self._settings_store = settings_store
        self._device_snapshot = device_snapshot
        self._external_busy = external_busy or (lambda: False)
        self._move_to_trash = move_to_trash
        self._record_build = record_build
        self._record_install = record_install
        self._suffix = "a"
        self._suffix_error = ""
        self._replace_sources = False
        self._cleanup_after_install = False
        self._busy = False
        self._adding = False
        self._status = "Add several APKs or game folders to begin."
        self._progress = 0.0
        self._retry_stage = ""
        self._pending_mode = ""
        self._pending_serial = ""
        self._token: CancellationToken | None = None
        self._overview_title = ""
        self._overview_text = ""
        self.entriesReady.connect(self._apply_entries)
        self.itemReady.connect(self._apply_item)
        self.progressReady.connect(self._apply_progress)
        self.operationReady.connect(self._apply_operation)
        self.libraryBuildReady.connect(self._apply_library_build)
        self.libraryInstallReady.connect(self._apply_library_install)

    @Property(QObject, constant=True)
    def items(self) -> QObject:
        return self._model

    @Property(int, notify=queueChanged)
    def count(self) -> int:
        return self._model.rowCount()

    @Property(str, notify=queueChanged)
    def countLabel(self) -> str:
        count = self._model.rowCount()
        return f"{count} game" + ("" if count == 1 else "s")

    @Property(bool, notify=busyChanged)
    def isBusy(self) -> bool:
        return self.has_active_work()

    def has_active_work(self) -> bool:
        return self._busy or self._adding

    @Property(bool, notify=queueChanged)
    def canBuild(self) -> bool:
        entries = self._model.entries()
        return (
            bool(entries)
            and not self.has_active_work()
            and any(not item.built and not item.pending_serial for item in entries)
        )

    @Property(bool, notify=queueChanged)
    def canInstall(self) -> bool:
        entries = self._model.entries()
        return (
            bool(entries)
            and not self.has_active_work()
            and any(not item.installed for item in entries)
        )

    @Property(bool, notify=queueChanged)
    def hasInstalled(self) -> bool:
        return any(item.installed for item in self._model.entries())

    @Property(bool, notify=queueChanged)
    def canEditSuffix(self) -> bool:
        return not self.has_active_work() and not any(
            item.built for item in self._model.entries()
        )

    @Property(str, notify=optionsChanged)
    def suffix(self) -> str:
        return self._suffix

    @Property(str, notify=optionsChanged)
    def suffixError(self) -> str:
        return self._suffix_error

    @Property(bool, notify=optionsChanged)
    def replaceSources(self) -> bool:
        return self._replace_sources

    @Property(bool, notify=optionsChanged)
    def cleanupAfterInstall(self) -> bool:
        return self._cleanup_after_install

    @Property(str, notify=statusChanged)
    def status(self) -> str:
        return self._status

    @Property(float, notify=statusChanged)
    def progress(self) -> float:
        return self._progress

    @Property(str, notify=overviewChanged)
    def overviewTitle(self) -> str:
        return self._overview_title

    @Property(str, notify=overviewChanged)
    def overviewText(self) -> str:
        return self._overview_text

    @Property(bool, notify=overviewChanged)
    def hasOverview(self) -> bool:
        return bool(self._overview_title)

    @Property(bool, notify=queueChanged)
    def hasFailedBuilds(self) -> bool:
        return any(item.failed_stage == "build" for item in self._model.entries())

    @Property(bool, notify=queueChanged)
    def hasFailedInstalls(self) -> bool:
        return any(item.failed_stage == "install" for item in self._model.entries())

    @Slot(int, str, result=str)
    def editTarget(self, row: int, value: str) -> str:
        entries = self._model.entries()
        if self.has_active_work() or not 0 <= row < len(entries):
            return "Wait for the queue to finish."
        entry = entries[row]
        if entry.built or entry.installed or entry.pending_serial:
            return "Remove this game and add its source again to change its ID."
        value = value.strip()
        default = ""
        try:
            default = package_with_suffix(entry.current_package, self._suffix)
        except ValueError as exc:
            if not value:
                return str(exc)
        target = value or default
        if error := package_id_error(target, entry.current_package):
            return error
        if any(i != row and item.target_package == target for i, item in enumerate(entries)):
            return "Another game already uses that ID."
        self._model.replace_entry(
            row, replace(entry, target_package=target, custom_id=target != default)
        )
        self.queueChanged.emit()
        return ""

    @Slot(str)
    def setSuffix(self, value: str) -> None:
        if self.has_active_work() or any(item.built for item in self._model.entries()):
            return
        value = value.strip()
        try:
            package_with_suffix("com.example.game", value)
            for entry in self._model.entries():
                package_with_suffix(entry.current_package, value)
        except ValueError as exc:
            self._suffix = value
            self._suffix_error = str(exc)
            self.optionsChanged.emit()
            self.queueChanged.emit()
            return
        self._suffix = value
        self._suffix_error = ""
        for row, entry in enumerate(self._model.entries()):
            if entry.custom_id or entry.pending_serial:
                continue
            self._model.replace_entry(
                row,
                replace(
                    entry,
                    target_package=package_with_suffix(entry.current_package, value),
                ),
            )
        self.optionsChanged.emit()
        self.queueChanged.emit()

    @Slot(bool)
    def setReplaceSources(self, value: bool) -> None:
        if self.has_active_work():
            return
        self._replace_sources = value
        self.optionsChanged.emit()

    @Slot(bool)
    def setCleanupAfterInstall(self, value: bool) -> None:
        if self.has_active_work():
            return
        self._cleanup_after_install = value
        self.optionsChanged.emit()

    @Slot(QUrl)
    def addFolder(self, url: QUrl) -> None:
        path = self._path_from_url(url)
        if path is not None:
            self._start_add((path,), scan_parent=False)

    @Slot("QVariantList")
    def addApks(self, urls: list[object]) -> None:
        paths = {path for value in urls if (path := self._path_from_url(value)) is not None}
        self._start_add(tuple(sorted(paths)), scan_parent=False)

    @Slot("QVariantList")
    def addDropped(self, urls: list[object]) -> None:
        paths: set[Path] = set()
        for value in urls:
            path = self._path_from_url(value)
            if path is None:
                continue
            is_game = path.is_dir() or path.suffix.lower() in {".apk", ".zip"}
            paths.add(path if is_game else path.parent)
        self._start_add(tuple(sorted(paths)), scan_parent=False)

    @Slot(QUrl)
    def scanParent(self, url: QUrl) -> None:
        path = self._path_from_url(url)
        if path is not None:
            self._start_add((path,), scan_parent=True)

    @Slot(int)
    def removeItem(self, row: int) -> None:
        if not self.has_active_work() and self._model.remove(row):
            self._queue_updated()

    @Slot(int)
    def openOutput(self, row: int) -> None:
        entries = self._model.entries()
        if not 0 <= row < len(entries):
            return
        entry = entries[row]
        folder = entry.bundle.root if entry.built else entry.source.root
        if not entry.built and entry.source.archive:
            folder = entry.source.archive.parent
        if not folder.is_dir():
            self._set_status(f"{folder.name} is no longer available.")
            return
        if not self._path_opener(folder):
            self._set_status(f"Could not open {folder}.")

    @Slot(int)
    def copyDetail(self, row: int) -> None:
        entries = self._model.entries()
        if not 0 <= row < len(entries):
            return
        entry = entries[row]
        text = f"{entry.source.source_path.name}: {entry.status} — {entry.detail}"
        if self._clipboard_writer(text):
            self._set_status("Entry details copied to the clipboard.")
        else:
            self._set_status("The clipboard is unavailable in this session.")

    @Slot()
    def removeFinished(self) -> None:
        """Drop installed entries so the queue only shows remaining work."""
        if self.has_active_work():
            return
        removed = False
        for row in range(self._model.rowCount() - 1, -1, -1):
            entry = self._model.entries()[row]
            if entry.installed and self._model.remove(row):
                removed = True
        if removed:
            self._queue_updated()

    @Slot()
    def clear(self) -> None:
        if self.has_active_work():
            return
        self._model.clear()
        self._overview_title = ""
        self._overview_text = ""
        self.overviewChanged.emit()
        self._queue_updated()

    @Slot()
    def dismissOverview(self) -> None:
        self._overview_title = ""
        self._overview_text = ""
        self.overviewChanged.emit()

    @Slot()
    def requestBuild(self) -> None:
        self._request_build(False)

    @Slot()
    def retryBuilds(self) -> None:
        self._request_build(True)

    def _request_build(self, retry: bool) -> None:
        if not self._operation_available() or not self.canBuild:
            return
        if self._suffix_error:
            self._set_status(self._suffix_error)
            return
        if self._replace_sources and any(i.source.archive for i in self._model.entries()):
            self._set_status("Turn off Rename in place before building ZIP archives.")
            return
        all_ids = [item.target_package for item in self._model.entries()]
        targets = [item.target_package for item in self._model.entries()
                   if not item.built and not item.pending_serial
                   and (not retry or item.failed_stage == "build")]
        if not targets:
            return
        if len(all_ids) != len(set(all_ids)):
            self._set_status("Two queued games would receive the same package ID.")
            return
        self._retry_stage = "build" if retry else ""
        self._pending_mode = "build"
        replacement = (
            " Each game folder becomes its renamed copy. "
            "Only the original APKs and leftover files go to Trash."
            if self._replace_sources
            else " Original folders will stay unchanged."
        )
        self.confirmationRequested.emit(
            "build",
            "Build the queued games?",
            f"{len(targets)} game{'s' if len(targets) != 1 else ''} will run one at a time."
            + replacement,
        )

    @Slot()
    def requestInstall(self) -> None:
        self._request_install(False)

    @Slot()
    def retryInstalls(self) -> None:
        self._request_install(True)

    def _request_install(self, retry: bool) -> None:
        if not self._operation_available() or not self.canInstall:
            return
        device = self._device_snapshot()
        if not device.connected or not device.serial:
            self._set_status("Connect and authorize one Quest before starting the queue.")
            return
        entries = [item for item in self._model.entries()
                   if not item.installed and item.failed_stage != "build"
                   and (not retry or item.failed_stage == "install")]
        if not entries:
            self._set_status("Retry failed builds before installing those games.")
            return
        if any(i.pending_serial and i.pending_serial != device.serial for i in entries):
            self._set_status("Reconnect the original Quest to retry the installation.")
            return
        if len({i.bundle.package_name for i in entries}) != len(entries):
            self._set_status("Two queued installs have the same app ID. Remove one first.")
            return
        try:
            required = sum(
                (item.archive_bytes if item.bundle.archive else item.bundle.total_size)
                + 128 * 1024 * 1024 for item in entries
            )
        except (ValueError, OSError) as exc:
            self._set_status(f"Check the selected files: {exc}")
            return
        self._retry_stage = "install" if retry else ""
        space_note = ""
        if not retry and self.hasFailedBuilds:
            space_note = " Games that failed to build will be skipped."
        if device.free_bytes is not None and required > device.free_bytes:
            space_note += " The full queue may not fit in the available Quest storage."
        if any(item.pending_files for item in entries):
            space_note += " Partial installs will retry only pending files."
        unbuilt = [item for item in entries if not item.built and not item.pending_files]
        if unbuilt:
            space_note += (
                f" {len(unbuilt)} game{'s' if len(unbuilt) != 1 else ''} "
                f"{'have' if len(unbuilt) != 1 else 'has'} not been built yet and will be "
                "installed unchanged under the original package ID."
            )
        cleanup_note = (
            " Only verified outputs built in this queue will move to Trash."
            if self._cleanup_after_install
            else " Local folders will be kept."
        )
        self._pending_mode = "install"
        self._pending_serial = device.serial
        self.confirmationRequested.emit(
            "install",
            "Install the queued games?",
            f"{len(entries)} game{'s' if len(entries) != 1 else ''} will install one at a "
            "time. Existing package IDs will be treated as updates."
            + space_note
            + cleanup_note,
        )

    @Slot()
    def confirmOperation(self) -> None:
        mode = self._pending_mode
        self._pending_mode = ""
        if mode == "build":
            self._start_operation("build")
        elif mode == "install":
            self._start_operation("install")

    @Slot()
    def cancelConfirmation(self) -> None:
        self._pending_mode = ""

    @Slot()
    def cancel(self) -> None:
        if self._token is not None:
            self._token.cancel()
            self._set_status("Stopping after the current safe point…", self._progress)

    def _start_add(self, paths: tuple[Path, ...], *, scan_parent: bool) -> None:
        if not paths or self.has_active_work() or self._external_busy():
            return
        self._adding = True
        self._token = CancellationToken()
        self.busyChanged.emit()
        self.queueChanged.emit()
        self._set_status("Checking selected game folders…", 0.0)
        threading.Thread(
            target=self._add_worker,
            args=(paths, scan_parent),
            daemon=True,
        ).start()

    def _add_worker(self, roots: tuple[Path, ...], scan_parent: bool) -> None:
        token = self._token or CancellationToken()
        candidates: list[Path] = []
        errors: list[str] = []
        mixed = False
        if scan_parent:
            parent = roots[0]
            try:
                children = list(parent.iterdir())
                direct_apks = _apks(children)
                folders = [p for p in children if p.is_dir()]
                if direct_apks:
                    # A game folder, unless it also holds others, like Downloads can.
                    folders = [p for p in folders if _has_apk(p)]
                mixed = bool(direct_apks and folders)
                candidates = (
                    [parent]
                    if direct_apks and not mixed
                    else sorted([*direct_apks, *folders, *(
                        p for p in children if p.is_file() and p.suffix.lower() == ".zip"
                    )])
                )
                if not candidates:
                    errors.append(f"{parent.name}: no APKs or game folders found.")
            except OSError as exc:
                errors.append(str(exc))
        else:
            candidates = list(roots)

        additions: list[BulkEntry] = []
        for root in candidates:
            if token.is_cancelled():
                break
            try:
                archive = root.suffix.lower() == ".zip" and root.is_file()
                stamp = _stamp(root) if archive else ()
                bundle = (
                    self._inspector.inspect_apk(
                        root, token=token, progress=self.progressReady.emit
                    )
                    if archive else
                    self._inspector.inspect_apk(root)
                    if root.is_file()
                    else self._inspector.inspect_folder(root)
                )
                analysis: ApkAnalysis | None = None
                analysis_warning = ""
                if self._analyzer is not None:
                    try:
                        analysis = self._analyzer.analyze(bundle.apk, token=token)
                    except Exception as exc:
                        analysis_warning = f"APK analysis warning: {exc}"
                token.raise_if_cancelled()
                if analysis is not None:
                    bundle = self._inspector.apply_apk_identity(bundle, analysis.package_name)
                    bundle = replace(
                        bundle,
                        package_name=analysis.package_name,
                        version_code=analysis.version_code or bundle.version_code,
                        game_name=bundle.game_name or analysis.app_label,
                        signer_identity=analysis.signer_identity,
                    )
                if not bundle.package_name:
                    raise BundleSelectionError("The package ID could not be detected.")
                target = package_with_suffix(bundle.package_name, self._suffix)
                bundle = replace(bundle, auxiliary_files=bundle.extra_files)
                link_warning = bundle.skipped_links_warning
                notes = " ".join(filter(None, (analysis_warning, link_warning)))
                size = 0
                if bundle.archive and bundle.workspace:
                    size = bundle.total_size
                    if _stamp(bundle.archive) != stamp:
                        raise ValueError("ZIP changed during scan. Add it again.")
                    bundle.workspace.cleanup()
                    bundle = replace(bundle, workspace=None)
                additions.append(
                    BulkEntry(
                        archive_stamp=stamp, archive_bytes=size,
                        source=bundle,
                        bundle=bundle,
                        current_package=bundle.package_name,
                        target_package=target,
                        has_legacy_loader=(
                            analysis.has_legacy_loader if analysis is not None else False
                        ),
                        detail=notes or "Ready for the queue",
                        tone="warning" if notes else "neutral",
                        link_warning=link_warning,
                        extra_file_count=len(bundle.auxiliary_files or ()),
                    )
                )
            except (BundleSelectionError, OSError, ValueError) as exc:
                errors.append(f"{root.name}: {exc}")
            except Exception as exc:  # a broken adapter must not wedge the queue
                errors.append(f"{root.name}: unexpected error: {exc}")
        if token.is_cancelled():
            self.entriesReady.emit((), ("Scan cancelled.",))
        else:
            if mixed:
                additions, copies = _without_copies(additions)
                for item in copies:
                    self.activityMessage.emit(
                        f"Bulk scan: skipped {item.source.source_path}, a copy of "
                        f"{item.current_package}."
                    )
            self.entriesReady.emit(tuple(additions), tuple(errors))

    @Slot(object, object)
    def _apply_entries(self, raw_entries: object, raw_errors: object) -> None:
        entry_values = raw_entries if isinstance(raw_entries, (tuple, list)) else ()
        error_values = raw_errors if isinstance(raw_errors, (tuple, list)) else ()
        entries = tuple(item for item in entry_values if isinstance(item, BulkEntry))
        errors = tuple(str(item) for item in error_values)
        existing = {
            (item.source.root.resolve(), _whole_folder(item.source))
            for item in self._model.entries()
        }
        apks = {(i.source.archive or i.source.apk).resolve() for i in self._model.entries()}
        additions: list[BulkEntry] = []
        for entry in entries:
            root = entry.source.root.resolve()
            apk = (entry.source.archive or entry.source.apk).resolve()
            if apk in apks:
                continue
            whole = _whole_folder(entry.source)
            # A loose APK doesn't claim the folder it is in, so games may sit beside it.
            if any(
                (whole and root in other.parents) or (other_whole and other in root.parents)
                for other, other_whole in existing
            ):
                name = apk.name if entry.source.selected_as_apk else root.name
                errors += (f"{name}: nested queue folders are not allowed.",)
                continue
            existing.add((root, whole))
            apks.add(apk)
            additions.append(entry)
        count = self._model.append_many(additions)
        self._adding = False
        self._token = None
        self.busyChanged.emit()
        self._queue_updated()
        if errors == ("Scan cancelled.",):
            self._set_status("Scan cancelled.", 0.0)
        elif errors:
            for error in errors:
                self.activityMessage.emit(f"Bulk scan: {error}")
            self._set_status(
                f"Added {count}. {len(errors)} item{'s' if len(errors) != 1 else ''} "
                f"need attention: {errors[0]}"
            )
        elif count:
            self._set_status(f"Added {count} game{'s' if count != 1 else ''} to the queue.")
        else:
            self._set_status("Those games are already in the queue.")

    def _start_operation(self, mode: str) -> None:
        if not self._operation_available():
            return
        entries = self._model.entries()
        self._busy = True
        self._token = CancellationToken()
        self._overview_title = ""
        self._overview_text = ""
        self.busyChanged.emit()
        self.queueChanged.emit()
        self.overviewChanged.emit()
        self._set_status(
            "Preparing bulk build…" if mode == "build" else "Preparing bulk install…",
            0.0,
        )
        target = self._build_worker if mode == "build" else self._install_worker
        args = (
            (entries, self._token)
            if mode == "build" else (entries, self._token, self._pending_serial)
        )
        threading.Thread(target=target, args=args, daemon=True).start()

    def _extract(self, entry: BulkEntry, token: CancellationToken) -> BundleDraft:
        archive = entry.bundle.archive
        if not archive:
            return entry.bundle
        if _stamp(archive) != entry.archive_stamp:
            raise ValueError("ZIP changed. Remove it and add it again.")
        fresh = self._inspector.inspect_apk(
            archive, token=token, progress=self.progressReady.emit
        )
        if _stamp(archive) != entry.archive_stamp:
            raise ValueError("ZIP changed during extraction. Add it again.")
        return replace(_relocate(entry.bundle, fresh.root), workspace=fresh.workspace)

    def _build_worker(
        self,
        entries: tuple[BulkEntry, ...],
        token: CancellationToken,
    ) -> None:
        settings = self._settings_store.load()
        rows = [(row, item) for row, item in enumerate(entries)
                if not item.built and not item.pending_serial
                and (not self._retry_stage or item.failed_stage == "build")]
        successes = 0
        failures = 0
        details: list[str] = []
        cancelled = False
        for position, (row, entry) in enumerate(rows):
            if token.is_cancelled():
                cancelled = True
                break
            self.itemReady.emit(
                row,
                replace(entry, status="Building", detail="Preparing…", tone="active"),
            )
            try:
                output = (
                    entry.source.root
                    if self._replace_sources
                    else self._unique_output(default_output_folder(entry.source.output_base))
                )
            except OSError as exc:
                # A bad output location must fail this item, not abandon the queue.
                failures += 1
                details.append(
                    f"{entry.source.source_path.name}: Output folder unavailable: {exc}"
                )
                self.itemReady.emit(
                    row,
                    replace(
                        entry,
                        status="Failed", failed_stage="build",
                        detail=f"Output folder unavailable: {exc}",
                        tone="error",
                    ),
                )
                continue
            request = BuildRequest(
                source=entry.source,
                package_name=entry.target_package,
                output_root=output,
                copy_obbs=(
                    settings.copy_obbs or self._replace_sources
                ),
                sign_apk=settings.sign_apks,
                patches=(PATCH_ID,)
                if settings.older_firmware_patch and entry.has_legacy_loader
                else (),
                replace_source=self._replace_sources,
                app_label_suffix=(
                    settings.label_suffix if settings.change_display_name else ""
                ),
                rename_java_packages=settings.rename_java_packages,
            )
            try:
                if entry.source.archive:
                    request = replace(request, source=self._extract(entry, token))
                preflight = self._preflight_service.check(
                    request,
                    device=self._device_snapshot(),
                )
                if not preflight.ready:
                    raise BuildError(preflight.summary)

                def progress(
                    value: float,
                    message: str,
                    *,
                    item_row: int = row,
                    item_position: int = position,
                    item_entry: BulkEntry = entry,
                ) -> None:
                    overall = (item_position + value) / max(1, len(rows))
                    self.progressReady.emit(overall, message)
                    self.itemReady.emit(
                        item_row,
                        replace(
                            item_entry,
                            status="Building",
                            detail=message,
                            tone="active",
                            progress=value,
                        ),
                    )

                def log_build(message: str, name: str = entry.source.source_path.name) -> None:
                    self.activityMessage.emit(f"Bulk build {name}: {message}")

                result = self._build_engine.build(
                    request,
                    token=token,
                    progress=progress,
                    log=log_build,
                )
                self.libraryBuildReady.emit(
                    (entry.source, entry.target_package, result, request.patches)
                )
                finished = self._bundle_from_result(entry, result)
                completed = replace(
                    entry,
                    bundle=finished,
                    status="Built", failed_stage="",
                    detail=" • ".join(
                        filter(None, (
                            "Signed and verified" if request.sign_apk
                            else "Verified, not signed",
                            entry.link_warning,
                        ))
                    ),
                    tone="warning" if entry.link_warning else "success",
                    progress=1.0,
                    built=True,
                    installed=False,
                )
                self.itemReady.emit(row, completed)
                successes += 1
                self.activityMessage.emit(f"Bulk build complete: {result.output_root}")
            except Exception as exc:  # one failed game must never stop the queue
                if token.is_cancelled() or isinstance(exc, OperationCancelled):
                    cancelled = True
                    self.itemReady.emit(
                        row,
                        replace(
                            entry,
                            status="Cancelled",
                            detail="Stopped safely",
                            tone="warning",
                        ),
                    )
                    break
                failures += 1
                detail = str(exc) or exc.__class__.__name__
                details.append(f"{entry.source.source_path.name}: {detail}")
                self.itemReady.emit(
                    row,
                    replace(entry, status="Failed", detail=detail, tone="error",
                            failed_stage="build"),
                )
            finally:
                if request.source.workspace:
                    request.source.workspace.cleanup()
        self.operationReady.emit(
            BulkOperationOutcome("build", successes, failures, cancelled, tuple(details))
        )

    def _install_worker(
        self,
        entries: tuple[BulkEntry, ...],
        token: CancellationToken,
        serial: str,
    ) -> None:
        rows = [(row, item) for row, item in enumerate(entries)
                if not item.installed and item.failed_stage != "build"
                and (not self._retry_stage or item.failed_stage == "install")]
        successes = 0
        failures = 0
        details: list[str] = []
        cancelled = False
        for position, (row, entry) in enumerate(rows):
            if token.is_cancelled():
                cancelled = True
                break
            # Re-read the headset state for every game; a disconnect mid-queue must
            # stop cleanly instead of failing each remaining entry in turn.
            device = self._device_snapshot()
            if not device.connected or not serial or device.serial != serial:
                reason = (
                    "Selected Quest changed" if device.connected and device.serial
                    else "Quest disconnected"
                )
                failures += len(rows) - position
                details.append(f"{reason}; remaining games were skipped.")
                self._skip_installs(rows[position:], reason)
                break
            finished = self._install_entry(row, entry, serial, token, position, len(rows))
            self.itemReady.emit(row, finished)
            if finished.installed:
                successes += 1
            elif finished.status == "Cancelled":
                cancelled = True
                break
            else:
                failures += 1
                details.append(f"{entry.source.source_path.name}: {finished.detail}")
                if token.is_cancelled():
                    cancelled = True
                    break
        self.operationReady.emit(
            BulkOperationOutcome("install", successes, failures, cancelled, tuple(details))
        )

    def _skip_installs(self, rows: list[tuple[int, BulkEntry]], reason: str) -> None:
        for row, entry in rows:
            self.itemReady.emit(
                row,
                replace(
                    entry,
                    status="Skipped", failed_stage="install",
                    detail=f"{reason} before this game was installed",
                    tone="warning",
                ),
            )

    def _install_entry(
        self,
        row: int,
        entry: BulkEntry,
        serial: str,
        token: CancellationToken,
        position: int,
        total: int,
    ) -> BulkEntry:
        """Install one game and return the row it should end up as. Never raises."""
        name = entry.source.source_path.name

        def progress(value: float, message: str) -> None:
            self.progressReady.emit((position + value) / max(1, total), message)
            self.itemReady.emit(row, replace(
                entry, status="Installing", detail=message, tone="active", progress=value,
            ))

        def log(message: str) -> None:
            self.activityMessage.emit(f"Bulk install {name}: {message}")

        self.itemReady.emit(
            row, replace(entry, status="Installing", detail="Preparing…", tone="active")
        )
        if entry.pending_serial and entry.pending_serial != serial:
            return replace(entry, detail="Reconnect the original Quest to retry.")
        active = entry.bundle
        sent = entry.pending_files or entry.bundle
        try:
            active = self._extract(entry, token)
            if entry.pending_files:
                if active.archive:
                    sent = _relocate(entry.pending_files, active.root)
                result = self._bundle_installer.retry_obbs(
                    sent, serial, token=token, progress=progress, log=log,
                    keep_obb_names=tuple(path.name for path in active.obbs),
                )
            else:
                sent = active
                result = self._bundle_installer.install_bundle(
                    sent, serial, token=token, progress=progress, log=log,
                    allow_existing=True,
                )
            if not result.package_verified:
                raise RuntimeError("The installed package could not be verified.")
            self.libraryInstallReady.emit((entry.bundle, result, serial))
            return self._installed_entry(entry)
        except Exception as exc:  # one failed game must never stop the queue
            return self._failed_install(entry, sent, serial, exc)
        finally:
            if active.workspace:
                active.workspace.cleanup()

    def _installed_entry(self, entry: BulkEntry) -> BulkEntry:
        cleanup_detail = ""
        tone = "success"
        if self._cleanup_after_install and entry.built:
            try:
                self._cleanup_installed_bundle(entry.bundle)
                cleanup_detail = " • local folder moved to Trash"
            except (OSError, ValueError) as exc:
                cleanup_detail = f" • local folder kept: {exc}"
                tone = "warning"
        if entry.link_warning:
            cleanup_detail += f" • {entry.link_warning}"
            tone = "warning"
        self.activityMessage.emit(f"Bulk install verified: {entry.bundle.source_path}")
        return replace(
            entry,
            status="Installed",
            detail="APK and game files verified" + cleanup_detail,
            tone=tone,
            progress=1.0,
            installed=True, failed_stage="", pending_files=None, pending_serial="",
        )

    @staticmethod
    def _failed_install(
        entry: BulkEntry, sent: BundleDraft, serial: str, error: Exception
    ) -> BulkEntry:
        failure = describe_install_failure(
            sent, error, files_only=entry.pending_files is not None
        )
        if failure.cancelled:
            return replace(entry, status="Cancelled", detail="Stopped safely", tone="warning")
        if not failure.apk_installed:
            return replace(entry, status="Failed", detail=failure.message, tone="error",
                           failed_stage="install")
        pending = failure.retry if failure.files_only else None
        if pending is not None and pending.archive:
            # The extracted ZIP is about to be deleted; keep paths a later one can reuse.
            pending = _relocate(pending, entry.bundle.root)
        prefix = "APK installed, files pending: " if pending else ""
        return replace(
            entry, status="Incomplete", detail=prefix + failure.message, tone="error",
            bundle=replace(entry.bundle, required_identity=failure.retry.required_identity)
            if failure.retry and not pending else entry.bundle,
            pending_files=pending, pending_serial=serial, failed_stage="install",
        )

    @Slot(object)
    def _apply_library_build(self, raw: object) -> None:
        if not isinstance(raw, tuple) or len(raw) != 4:
            return
        source, target_package, result, patches = raw
        if (
            not isinstance(source, BundleDraft)
            or not isinstance(target_package, str)
            or not isinstance(result, BuildResult)
            or not isinstance(patches, tuple)
        ):
            return
        self.renameSucceeded.emit(source.package_name, target_package)
        if self._record_build is None:
            return
        try:
            self._record_build(source, target_package, result, patches)
        except Exception as exc:  # Bookkeeping must not break the Qt event loop.
            self.activityMessage.emit(f"Bulk identity record could not be saved: {exc}")

    @Slot(object)
    def _apply_library_install(self, raw: object) -> None:
        if self._record_install is None or not isinstance(raw, tuple) or len(raw) != 3:
            return
        bundle, result, serial = raw
        if (
            not isinstance(bundle, BundleDraft)
            or not isinstance(result, BundleInstallResult)
            or not isinstance(serial, str)
        ):
            return
        try:
            self._record_install(bundle, result, serial)
        except Exception as exc:  # The verified install remains valid if recording fails.
            self.activityMessage.emit(f"Bulk installed app record could not be saved: {exc}")

    @Slot(int, object)
    def _apply_item(self, row: int, raw_entry: object) -> None:
        if not isinstance(raw_entry, BulkEntry):
            return
        entries = self._model.entries()
        previous = entries[row] if 0 <= row < len(entries) else None
        self._model.replace_entry(row, raw_entry)
        # Progress ticks only touch the row; queue-wide flags change on status edges.
        if previous is None or (
            previous.status,
            previous.built,
            previous.installed,
        ) != (raw_entry.status, raw_entry.built, raw_entry.installed):
            self.queueChanged.emit()

    @Slot(float, str)
    def _apply_progress(self, value: float, message: str) -> None:
        self._set_status(message, value)

    @Slot(object)
    def _apply_operation(self, raw_outcome: object) -> None:
        if not isinstance(raw_outcome, BulkOperationOutcome):
            return
        self._busy = False
        self._token = None
        self._progress = 1.0 if not raw_outcome.cancelled else self._progress
        action = "build" if raw_outcome.mode == "build" else "install"
        self._overview_title = (
            f"Bulk {action} cancelled" if raw_outcome.cancelled else f"Bulk {action} complete"
        )
        summary = f"{raw_outcome.successes} succeeded • {raw_outcome.failures} failed"
        if raw_outcome.cancelled:
            summary += " • remaining games were not started"
        if raw_outcome.details:
            summary += "\n" + "\n".join(raw_outcome.details)
        self._overview_text = summary
        self._status = summary.splitlines()[0]
        self.jobFinished.emit(self._overview_title, self._status)
        self.busyChanged.emit()
        self.queueChanged.emit()
        self.statusChanged.emit()
        self.overviewChanged.emit()
        self.activityMessage.emit(f"{self._overview_title}: {summary}")

    def _cleanup_installed_bundle(self, bundle: BundleDraft) -> None:
        if self._move_to_trash is None:
            raise OSError("Trash is unavailable")
        output = inspect_managed_output(bundle.root, installed=bundle)
        self._move_to_trash(output.root)

    def _bundle_from_result(self, entry: BulkEntry, result: BuildResult) -> BundleDraft:
        return BundleDraft(
            root=result.output_root,
            apk=result.apk,
            obbs=result.obbs,
            manifest=result.manifest,
            game_name=entry.source.game_name,
            package_name=entry.target_package,
            version_code=entry.source.version_code,
        )

    def _queue_updated(self) -> None:
        self.queueChanged.emit()
        self._set_status(
            "Ready to build or install the queue."
            if self._model.rowCount()
            else "Add several APKs or game folders to begin."
        )

    def _set_status(self, message: str, progress: float | None = None) -> None:
        self._status = message
        if progress is not None:
            self._progress = min(1.0, max(0.0, progress))
        self.statusChanged.emit()

    def _operation_available(self) -> bool:
        if self.has_active_work() or self._external_busy():
            self._set_status("Wait for the current dashboard job to finish.")
            return False
        return True

    @staticmethod
    def _path_from_url(value: object) -> Path | None:
        url = value if isinstance(value, QUrl) else QUrl(str(value))
        local = url.toLocalFile() if url.isLocalFile() else url.toString()
        return Path(local).expanduser().resolve() if local else None

    @staticmethod
    def _unique_output(preferred: Path) -> Path:
        if not preferred.exists():
            return preferred
        number = 2
        while True:
            candidate = preferred.parent / f"{preferred.name} {number}"
            if not candidate.exists():
                return candidate
            number += 1
