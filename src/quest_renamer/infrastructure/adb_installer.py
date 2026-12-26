"""Cancellable, verified installation on one authorized Quest."""

from __future__ import annotations

import hashlib
import re
import shlex
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from itertools import islice
from pathlib import Path

from quest_renamer.domain.installation import (
    BundleInstallError,
    BundleInstallResult,
    InstalledObb,
    InstalledPackageConflict,
)
from quest_renamer.domain.library import GameProfile
from quest_renamer.domain.models import BundleDraft
from quest_renamer.domain.obb_names import (
    PRESERVED_OBB,
    PRESERVED_OBB_PATTERN,
    parse_obb_filename,
)
from quest_renamer.domain.operations import CancellationToken, OperationCancelled
from quest_renamer.domain.package_ids import is_valid_package_id
from quest_renamer.infrastructure.adb_device import find_adb, parse_user_package_versions
from quest_renamer.infrastructure.apk_verification import InstallGuard
from quest_renamer.infrastructure.managed_outputs import verify_build_inventory
from quest_renamer.infrastructure.process_runner import (
    CommandFailed,
    CommandTimedOut,
    ProcessRunner,
)
from quest_renamer.infrastructure.transfer_inventory import batch_hashes, record_transfers

_OBB_NAME = PRESERVED_OBB
_STAGING_NAME = re.compile(
    rf"\.qar-new-[0-9a-f]{{12}}-\d+-{PRESERVED_OBB_PATTERN}", re.IGNORECASE
)
_PARKED_NAME = re.compile(
    rf"({PRESERVED_OBB_PATTERN})\.qar-old-[A-Za-z0-9-]+", re.IGNORECASE
)
# Transfers over wireless ADB can crawl at a few MB/s; never cut a large file short.
_MIN_TRANSFER_TIMEOUT = 30 * 60
_TRANSFER_FLOOR_RATE = 1024 * 1024  # bytes per second the timeout budgets for


def _transfer_timeout(size: int) -> float:
    return float(max(_MIN_TRANSFER_TIMEOUT, size // _TRANSFER_FLOOR_RATE + 120))


def _rolled_back_sources(
    prepared: tuple[_PreparedObb, ...], failed: tuple[Path, ...]
) -> tuple[Path, ...]:
    """Every OBB a rollback removes again, so a retry restores all of them."""
    if not failed:
        return failed
    return tuple(item.source for item in prepared if item.action != "unchanged") or failed


_INSTALL_FAILURE = re.compile(r"Failure\s*\[(INSTALL_[A-Z_]+)(?::\s*(.*?))?\]", re.IGNORECASE)
_INSTALL_FAILURE_TEXT = {
    "INSTALL_FAILED_CONFLICTING_PROVIDER": (
        "A content provider still uses another app's ID. Rebuild from the original "
        "and report the provider name if the conflict remains."
    ),
    "INSTALL_FAILED_DUPLICATE_PERMISSION": (
        "Another app owns a custom permission this APK declares. "
        "Rebuild the copy and report the permission name if it still fails."
    ),
    "INSTALL_FAILED_UPDATE_INCOMPATIBLE": (
        "The app was signed with a different key. Restore its key in Library if "
        "you have a backup, or choose a new ID for a separate copy. Keep your saves."
    ),
    "INSTALL_FAILED_VERSION_DOWNGRADE": (
        "The Quest rejected the downgrade. The newer version is still installed. "
        "Use a newer APK or build a separate copy with another app ID."
    ),
    "INSTALL_FAILED_INSUFFICIENT_STORAGE": (
        "The Quest does not have enough free storage for this APK."
    ),
    "INSTALL_FAILED_OLDER_SDK": (
        "This APK requires a newer Android version than the Quest firmware provides."
    ),
    "INSTALL_FAILED_NO_MATCHING_ABIS": (
        "This APK does not contain native code for the Quest's processor."
    ),
    "INSTALL_PARSE_FAILED_NO_CERTIFICATES": (
        "The APK is not signed. Enable APK signing and rebuild it."
    ),
    "INSTALL_FAILED_USER_RESTRICTED": (
        "Installing apps over USB is blocked on the Quest. Check Developer settings."
    ),
    "INSTALL_FAILED_VERIFICATION_FAILURE": (
        "The Quest rejected the APK signature during verification."
    ),
    "INSTALL_FAILED_INVALID_APK": "The Quest reported that the APK file is invalid.",
}

# Seconds between remote size probes while a large OBB is being pushed.
_PUSH_PROGRESS_INTERVAL = 1.5
_REMOTE_ANDROID = "/sdcard/Android"
# Small companion files are hashed on the headset together, one command per batch.
_HASH_BATCH = 24
_HASH_BATCH_FILE_LIMIT = 8 * 1024**2


@dataclass(frozen=True, slots=True)
class _RemoteObb:
    name: str
    path: str
    size: int


@dataclass(frozen=True, slots=True)
class _PreparedObb:
    source: Path
    remote_path: str
    size: int
    action: str
    staged_path: str = ""
    reused_path: str = ""
    backup_path: str = ""
    # Whether a file already occupied remote_path before activation and was moved aside.
    remote_existed: bool = False
    prior_backups: tuple[str, ...] = ()
    other_backups: tuple[tuple[str, str], ...] = ()


@dataclass(slots=True)
class _ObbTransaction:
    """State shared by every OBB prepared for one install."""

    bundle: BundleDraft
    target: tuple[Path, str, str]
    token: CancellationToken
    progress: Callable[[float, str], None]
    log: Callable[[str], None]
    remote_root: str
    remote: dict[str, _RemoteObb]
    allow_reuse: bool
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    # Digests already read from the headset, and files already claimed by an OBB.
    digests: dict[str, str] = field(default_factory=dict)
    used: set[str] = field(default_factory=set)


@dataclass(frozen=True, slots=True)
class _ObbStep:
    """One OBB's place in the transfer and its share of the progress bar."""

    index: int
    source: Path
    size: int
    base: float
    span: float


def classify_install_failure(output: Iterable[str]) -> str:
    """Return a readable explanation for an ``adb install`` failure, or ``""``."""
    for line in output:
        match = _INSTALL_FAILURE.search(line)
        if match is None:
            continue
        code = match.group(1).upper()
        detail = (match.group(2) or "").strip()
        friendly = _INSTALL_FAILURE_TEXT.get(code)
        if friendly:
            return f"{friendly} ({code})"
        return f"The Quest rejected the APK: {code}" + (f" — {detail}" if detail else "")
    return ""


def format_transfer_rate(bytes_per_second: float) -> str:
    if bytes_per_second >= 1024**2:
        return f"{bytes_per_second / 1024**2:.0f} MB/s"
    return f"{bytes_per_second / 1024:.0f} KB/s"


def format_eta(seconds: float) -> str:
    if seconds < 1:
        return "almost done"
    if seconds < 60:
        return f"~{int(seconds)} s left"
    minutes, rest = divmod(int(seconds), 60)
    return f"~{minutes} min {rest:02d} s left"


class AdbApkInstaller:
    def __init__(
        self,
        *,
        resource_root: Path | None = None,
        executable: Path | None = None,
        runner: ProcessRunner | None = None,
        receipt_root: Path | None = None,
        guard: InstallGuard | None = None,
    ) -> None:
        self.receipt_root = receipt_root
        self.guard = guard
        self.resource_root = resource_root
        self.executable = executable
        self.runner = runner or ProcessRunner()

    def verify_replacement(
        self, bundle: BundleDraft, serial: str, token: CancellationToken
    ) -> None:
        if self.guard:
            self.guard.prepare(bundle, serial, token)
        token.raise_if_cancelled()

    def _save_key(self, serial: str, bundle: BundleDraft, profile: GameProfile) -> None:
        assert self.guard is not None
        try:
            self.guard.save(serial, profile.updated(installed_version=bundle.version_code))
        except Exception as exc:
            raise BundleInstallError(
                f"Update key could not be saved. Keep the local build: {exc}",
                required_identity=profile.id,
            ) from exc

    def install_bundle(
        self,
        bundle: BundleDraft,
        serial: str,
        *,
        token: CancellationToken | None = None,
        progress: Callable[[float, str], None] | None = None,
        log: Callable[[str], None] | None = None,
        allow_existing: bool = False,
    ) -> BundleInstallResult:
        token = token or CancellationToken()
        progress = progress or (lambda _value, _message: None)
        log = log or (lambda _message: None)
        target = self._validated_target(bundle, serial)
        bundle = replace(bundle, auxiliary_files=bundle.extra_files)
        try:
            if warning := verify_build_inventory(bundle):
                log(warning)
        except (OSError, ValueError) as exc:
            raise BundleInstallError(str(exc)) from exc
        if link_warning := bundle.skipped_links_warning:
            log(link_warning)

        token.raise_if_cancelled()
        progress(0.02, "Checking installed package")
        profile = None
        if self.guard:
            progress(0.03, "Checking APK and waiting for headset keys")
            bundle, profile = self.guard.prepare(bundle, serial, token)
        if bundle.required_identity and (not profile or profile.id != bundle.required_identity):
            raise BundleInstallError("Restore the original update key before retrying.")
        # Check the actual APK and current headset, not a possibly stale Library row.
        installed = self._installed_version(bundle.package_name, target, token, log)
        selected = bundle.version_code
        if installed.isdecimal() and selected.isdecimal() and int(selected) < int(installed):
            versions = (installed, selected)
            if not allow_existing or bundle.confirmed_downgrade != versions:
                raise InstalledPackageConflict(bundle.package_name, versions)
        elif bundle.confirmed_downgrade:
            raise BundleInstallError("The version changed or could not be verified. Try again.")
        elif not allow_existing and (
            installed or self._package_is_installed(bundle.package_name, target, token, log)
        ):
            raise InstalledPackageConflict(bundle.package_name)
        prepared = self._prepare_obb_sync(bundle, target, token, progress, log)
        activated = False
        apk_installed = False
        try:
            self._activate_prepared_obbs(prepared, target, token, log)
            activated = True
            progress(0.68, "Installing APK")
            # Killing adb cannot cancel a commit Android has already started.
            token.raise_if_cancelled()
            self._install_apk(bundle, target, CancellationToken(), progress, log)
            apk_installed = True
            progress(0.86, "APK installed • verifying package and OBB files")
            # Once Android has accepted the APK, finish the key checkpoint even
            # if cancellation was requested while pm install was running.
            self._verify_package(bundle, target, CancellationToken(), progress, log)
            if self.guard and profile:
                progress(0.94, "Saving the verified app's update key")
                self._save_key(serial, bundle, profile)
            if token.is_cancelled():
                raise BundleInstallError("Remaining file checks were cancelled.")
            self._verify_prepared_obbs(prepared, target, token, log)
        except BundleInstallError as exc:
            exc.apk_installed = apk_installed
            if apk_installed:
                step = (
                    "Retry verification." if bundle.obbs or bundle.extra_files
                    else "Retry the installation to finish."
                )
                raise BundleInstallError(
                    f"APK installed, verification incomplete: {exc} {step}",
                    required_identity=profile.id if profile else "",
                    apk_installed=True, failed_obbs=bundle.obbs,
                    failed_extra_files=bundle.extra_files,
                ) from exc
            if activated:
                exc.failed_obbs = _rolled_back_sources(prepared, exc.failed_obbs)
            self._undo_after_failure(prepared, activated, target, log)
            raise
        except Exception as exc:
            if apk_installed:
                raise BundleInstallError(
                    f"APK installed. Check the headset and retry the update: {exc}",
                    required_identity=profile.id if profile else "",
                    apk_installed=True, failed_obbs=bundle.obbs,
                    failed_extra_files=bundle.extra_files,
                ) from exc
            self._undo_after_failure(prepared, activated, target, log)
            raise
        # The install is verified from here on: cleanup must never undo it, and a
        # cancel or hiccup during cleanup only leaves old files behind.
        # Only a bundle that supplies the complete OBB set may prune others.
        expected = {obb.name for obb in bundle.obbs} if bundle.obbs else None
        self._finish_obb_sync_safely(bundle, prepared, target, token, log, expected=expected)
        try:
            self._sync_extra_files(
                bundle, target, token, progress, log,
                prune=not bundle.selected_as_apk and bundle.archive is None
                and (bundle.root / "quest-renamer-report.json").is_file()
                and bundle.manifest is not None,
            )
        except BundleInstallError as exc:
            exc.apk_installed = True
            raise
        except Exception as exc:
            raise BundleInstallError(
                f"APK installed, but checking the remaining files failed: {exc}",
                apk_installed=True, failed_extra_files=bundle.auxiliary_files or (),
            ) from exc
        progress(1.0, "Install verified")
        return BundleInstallResult(
            bundle.package_name,
            bundle.apk,
            self._installed_obbs(prepared),
            True,
            verified_version=bundle.version_code,
            saved_identity=profile.id if profile else "",
        )

    def _sync_extra_files(
        self,
        bundle: BundleDraft,
        target: tuple[Path, str, str],
        token: CancellationToken,
        progress: Callable[[float, str], None],
        log: Callable[[str], None],
        *,
        prune: bool = False,
    ) -> None:
        """Sync companions to their own package tree, never replacing user app data."""
        extras = bundle.extra_destinations()
        sizes = tuple(path.stat().st_size for path, _ in extras)
        total = sum(sizes)
        completed = 0
        digests: dict[str, str] = {}
        uploaded: set[str] = set()
        cached: dict[str, str] = {}
        for index, (source, destination) in enumerate(extras, start=1):
            relative = destination.as_posix()
            size = sizes[index - 1]

            def report(
                fraction: float,
                detail: str,
                *,
                base: int = completed,
                file_size: int = size,
                number: int = index,
                name: str = relative,
            ) -> None:
                portion = (
                    (base + fraction * file_size) / total if total else number / len(extras)
                )
                progress(
                    0.96 + 0.03 * portion,
                    f"Extra file {number} of {len(extras)} • {name} • {detail}",
                )

            try:
                token.raise_if_cancelled()
                if (index - 1) % _HASH_BATCH == 0:
                    start = index - 1
                    batch = islice(
                        zip(extras, sizes, strict=True), start, start + _HASH_BATCH
                    )
                    paths = [
                        f"{_REMOTE_ANDROID}/{path.as_posix()}"
                        for (_, path), length in batch
                        if length <= _HASH_BATCH_FILE_LIMIT
                    ]
                    cached = batch_hashes(self.runner, target, paths, token)
                local_hash = self._local_sha256(source, token)
                digests[relative] = local_hash
                changed = cached.get(f"{_REMOTE_ANDROID}/{relative}") != local_hash and (
                    self._sync_extra_file(
                        source, destination, size, local_hash, target, token, log, report
                    )
                )
            except Exception as exc:
                message = (
                    "APK installed. Transfer stopped; retry the remaining game files."
                    if isinstance(exc, OperationCancelled)
                    else f"Extra file {relative} failed: {exc}"
                )
                raise BundleInstallError(
                    message,
                    apk_installed=True,
                    failed_extra_files=tuple(path for path, _ in extras[index - 1:]),
                ) from exc
            completed += size
            if changed:
                uploaded.add(relative)
                log(f"Copied game file to Quest: {relative}")
            report(1.0, "Verified" if changed else "Already verified")

        if self.receipt_root and (digests or bundle.obbs):
            try:
                record_transfers(
                    self.receipt_root, self.runner, target, bundle.package_name,
                    digests, uploaded,
                    prune and (bool(bundle.obbs) or any(k.startswith("obb/") for k in digests)),
                    token, log,
                )
            except (ValueError, OSError, RuntimeError) as exc:
                log(f"Install verified; skipping optional companion cleanup: {exc}")

    def _sync_extra_file(
        self,
        source: Path,
        destination: Path,
        size: int,
        local_hash: str,
        target: tuple[Path, str, str],
        token: CancellationToken,
        log: Callable[[str], None],
        report: Callable[[float, str], None],
    ) -> bool:
        """Put one companion file in place. Returns False if the Quest already had it."""
        app_data = destination.parts[0] == "data"
        relative = destination.as_posix()
        remote_path = f"{_REMOTE_ANDROID}/{relative}"
        parent = remote_path.rsplit("/", 1)[0]
        self._reject_remote_links(relative, target, token, log)
        report(0.0, "Checking file")
        existing = self._remote_file_size(target, remote_path, token, log)
        if (
            existing == size
            and self._remote_sha256(target, remote_path, token, log) == local_hash
        ):
            log(f"Extra file already matches on Quest: {relative}")
            return False
        if app_data and existing is not None:
            raise BundleInstallError(
                "Existing app data differs. It was left untouched to protect saves."
            )
        self.runner.run(
            (*target, "shell", "mkdir", "-p", shlex.quote(parent)), token=token, log=log
        )
        staged = f"{parent}/.qar-new-{uuid.uuid4().hex[:12]}-{source.name}"
        try:
            self._push_with_progress(target, source, staged, size, token, log, report)
            verified = (
                self._remote_file_size(target, staged, token, log) == size
                and self._remote_sha256(target, staged, token, log) == local_hash
            )
            if not verified:
                raise BundleInstallError(f"The Quest did not receive {relative} intact.")
            token.raise_if_cancelled()
            self.runner.run(
                (
                    *target,
                    "shell",
                    "mv",
                    "-n" if app_data else "-f",
                    shlex.quote(staged),
                    shlex.quote(remote_path),
                ),
                log=log,
            )
            if app_data and self._remote_file_size(target, staged, token, log) is not None:
                raise BundleInstallError("The Quest already has data at this path.")
            if (
                self._remote_file_size(target, remote_path, token, log) != size
                or self._remote_sha256(target, remote_path, token, log) != local_hash
            ):
                raise BundleInstallError(f"Final verification failed for {relative}.")
        except Exception:
            self._remove_remote(target, staged, log)
            raise
        return True

    def _reject_remote_links(
        self,
        relative: str,
        target: tuple[Path, str, str],
        token: CancellationToken,
        log: Callable[[str], None],
    ) -> None:
        """Never follow a pre-existing link out of this app's data directory."""
        ancestors = [_REMOTE_ANDROID]
        for part in relative.split("/"):
            ancestors.append(ancestors[-1] + "/" + part)
        guard = " || ".join(f"[ -L {shlex.quote(path)} ]" for path in ancestors)
        links = self.runner.run(
            (*target, "shell", f"if {guard}; then echo QAR_SYMLINK; fi"),
            token=token,
            log=log,
        )
        if "QAR_SYMLINK" in links.output:
            raise BundleInstallError("The Quest destination contains a symbolic link.")

    def retry_obbs(
        self,
        bundle: BundleDraft,
        serial: str,
        *,
        token: CancellationToken | None = None,
        progress: Callable[[float, str], None] | None = None,
        log: Callable[[str], None] | None = None,
        keep_obb_names: tuple[str, ...] = (),
    ) -> BundleInstallResult:
        """Retry the selected OBBs and auxiliary files without reinstalling the APK.

        ``keep_obb_names`` lists the complete OBB set of the installed game. When it is
        provided, obsolete package-owned files outside that set are pruned after
        verification; otherwise nothing else in the package folder is removed.
        """
        token = token or CancellationToken()
        progress = progress or (lambda _value, _message: None)
        log = log or (lambda _message: None)
        target = self._validated_target(bundle, serial)
        if not bundle.obbs and not bundle.extra_files:
            raise BundleInstallError("There are no failed files to retry.")
        required = bundle.required_identity
        profile = None
        if self.guard:
            bundle, profile = self.guard.prepare(bundle, serial, token)
            self._verify_package(bundle, target, token, progress, log)
        if required:
            if not profile or profile.id != required:
                raise BundleInstallError("Restore the original update key before retrying.")
            progress(0.03, "Saving the verified app's update key")
            self._save_key(serial, bundle, profile)
        progress(0.04, "Preparing OBB retry")
        # A retry only sees a subset. Another required OBB might have the
        # same contents, so never move a different file into its place.
        prepared = self._prepare_obb_sync(
            bundle, target, token, progress, log, allow_reuse=False
        )
        try:
            self._activate_prepared_obbs(prepared, target, token, log)
        except BundleInstallError as exc:
            exc.apk_installed = True
            self._remove_staged_obbs(prepared, target, log)
            raise
        except Exception:
            self._remove_staged_obbs(prepared, target, log)
            raise
        try:
            self._verify_prepared_obbs(prepared, target, token, log)
            self._verify_package(bundle, target, token, progress, log)
        except BundleInstallError as exc:
            exc.apk_installed = True
            exc.failed_obbs = _rolled_back_sources(prepared, exc.failed_obbs)
            self._rollback_prepared_obbs(prepared, target, log)
            raise
        except Exception:
            self._rollback_prepared_obbs(prepared, target, log)
            raise
        expected = (
            set(keep_obb_names) | {obb.name for obb in bundle.obbs} if keep_obb_names else None
        )
        self._finish_obb_sync_safely(bundle, prepared, target, token, log, expected=expected)
        self._sync_extra_files(bundle, target, token, progress, log)
        progress(1.0, "File retry verified")
        return BundleInstallResult(
            bundle.package_name,
            bundle.apk,
            self._installed_obbs(prepared),
            True,
            verified_version=bundle.version_code,
            saved_identity=required,
        )

    def uninstall_package(
        self,
        package_name: str,
        serial: str,
        *,
        log: Callable[[str], None] | None = None,
    ) -> None:
        """Remove an installed package so a differently signed copy can be installed."""
        log = log or (lambda _message: None)
        if not is_valid_package_id(package_name):
            raise BundleInstallError("The package ID to uninstall is not valid.")
        adb = find_adb(resource_root=self.resource_root, executable=self.executable)
        if adb is None:
            raise BundleInstallError("ADB is not available.")
        if not serial:
            raise BundleInstallError("No authorized Quest is selected.")
        result = self.runner.run(
            (adb, "-s", serial, "uninstall", package_name), log=log, check=False
        )
        if not self._confirmed_success(result.output):
            detail = next((line for line in reversed(result.output) if line.strip()), "")
            raise BundleInstallError(
                f"The Quest did not confirm that {package_name} was uninstalled."
                + (f" ({detail})" if detail else "")
            )

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _installed_obbs(prepared: tuple[_PreparedObb, ...]) -> tuple[InstalledObb, ...]:
        return tuple(
            InstalledObb(item.source, item.remote_path, item.size, item.action)
            for item in prepared
        )

    def _undo_after_failure(
        self,
        prepared: tuple[_PreparedObb, ...],
        activated: bool,
        target: tuple[Path, str, str],
        log: Callable[[str], None],
    ) -> None:
        if activated:
            log("Install verification failed; restoring the previous OBB set.")
            self._rollback_prepared_obbs(prepared, target, log)
        else:
            self._remove_staged_obbs(prepared, target, log)

    def _install_apk(
        self,
        bundle: BundleDraft,
        target: tuple[Path, str, str],
        token: CancellationToken,
        progress: Callable[[float, str], None],
        log: Callable[[str], None],
    ) -> None:
        started = time.monotonic()
        stop = threading.Event()

        def heartbeat() -> None:
            # adb prints nothing while streaming a large APK; keep the label alive.
            while not stop.wait(2.0):
                elapsed = int(time.monotonic() - started)
                if not stop.is_set():
                    progress(0.68 + min(0.16, elapsed / 600), f"Installing APK • {elapsed} s")

        ticker = threading.Thread(target=heartbeat, daemon=True)
        ticker.start()
        try:
            apk_result = self.runner.run(
                (*target, "install", "-r", "-g",
                 *(("-d",) if bundle.confirmed_downgrade else ()), bundle.apk),
                token=token,
                log=log,
                check=False,
                timeout=_transfer_timeout(bundle.apk.stat().st_size),
            )
        finally:
            stop.set()
        if apk_result.returncode == 0 and self._confirmed_success(apk_result.output):
            return
        reason = classify_install_failure(apk_result.output)
        if reason:
            codes = {
                match.group(1).upper() for line in apk_result.output
                if (match := _INSTALL_FAILURE.search(line))
            }
            raise BundleInstallError(
                reason, downgrade=not bundle.confirmed_downgrade
                and codes == {"INSTALL_FAILED_VERSION_DOWNGRADE"}
            )
        detail = next(
            (line.strip() for line in reversed(apk_result.output) if line.strip()),
            "",
        )
        if apk_result.returncode != 0:
            raise BundleInstallError(
                "ADB could not install the APK"
                + (f": {detail}" if detail else f" (exit code {apk_result.returncode}).")
            )
        raise BundleInstallError("ADB finished without confirming a successful APK install.")

    def _validated_target(self, bundle: BundleDraft, serial: str) -> tuple[Path, str, str]:
        try:
            bundle.check_obb_links()
        except (ValueError, OSError, RuntimeError) as exc:
            raise BundleInstallError(f"Cannot read game data: {exc}") from exc
        if not bundle.apk.is_file() or bundle.apk.suffix.lower() != ".apk":
            raise BundleInstallError("The finished folder does not contain a readable APK.")
        if not is_valid_package_id(bundle.package_name):
            raise BundleInstallError("The finished folder does not contain a valid package ID.")
        for obb in bundle.obbs:
            if not obb.is_file():
                raise BundleInstallError(f"The OBB file is missing: {obb.name}")
            if not _OBB_NAME.fullmatch(obb.name):
                raise BundleInstallError(
                    f"The OBB filename contains unsupported characters: {obb.name}"
                )
        adb = find_adb(resource_root=self.resource_root, executable=self.executable)
        if adb is None:
            raise BundleInstallError("ADB is not available.")
        if not serial:
            raise BundleInstallError("No authorized Quest is selected.")
        return (adb, "-s", serial)

    def _prepare_obb_sync(
        self,
        bundle: BundleDraft,
        target: tuple[Path, str, str],
        token: CancellationToken,
        progress: Callable[[float, str], None],
        log: Callable[[str], None],
        *,
        allow_reuse: bool = True,
    ) -> tuple[_PreparedObb, ...]:
        try:
            return self._prepare_obb_sync_impl(
                bundle, target, token, progress, log, allow_reuse=allow_reuse
            )
        except Exception:
            self._remove_transaction_staging(bundle, target, log)
            raise

    def _prepare_obb_sync_impl(
        self,
        bundle: BundleDraft,
        target: tuple[Path, str, str],
        token: CancellationToken,
        progress: Callable[[float, str], None],
        log: Callable[[str], None],
        *,
        allow_reuse: bool,
    ) -> tuple[_PreparedObb, ...]:
        if not bundle.obbs:
            return ()
        remote_root = f"/sdcard/Android/obb/{bundle.package_name}"
        token.raise_if_cancelled()
        progress(0.05, "Checking existing OBB files")
        self.runner.run((*target, "shell", "mkdir", "-p", remote_root), log=log)
        prior = self._remove_transaction_staging(bundle, target, log)
        transaction = _ObbTransaction(
            bundle, target, token, progress, log, remote_root,
            self._remote_obbs(target, remote_root, token, log), allow_reuse,
        )
        sizes = [obb.stat().st_size for obb in bundle.obbs]
        weight = sum(max(1, size) for size in sizes)
        completed = 0
        prepared: list[_PreparedObb] = []
        for index, (obb, size) in enumerate(zip(bundle.obbs, sizes, strict=True), start=1):
            token.raise_if_cancelled()
            prepared.append(self._prepare_obb(transaction, _ObbStep(
                index, obb, size,
                base=0.06 + 0.54 * completed / weight,
                span=0.54 * max(1, size) / weight,
            )))
            completed += max(1, size)
        progress(0.62, "OBB set prepared safely")
        # Only remove old-version backups when their active file is actually pruned.
        other = tuple((name, path) for name, paths in prior.items() for path in paths)
        return tuple(
            replace(item, prior_backups=tuple(prior.get(item.source.name, ())),
                    other_backups=other if index == 0 else ())
            for index, item in enumerate(prepared)
        )

    def _prepare_obb(self, transaction: _ObbTransaction, step: _ObbStep) -> _PreparedObb:
        """Keep, reuse or upload one OBB without touching the active file."""
        tx = transaction
        name = step.source.name
        tx.progress(
            step.base, f"Comparing OBB {step.index} of {len(tx.bundle.obbs)} • {name}"
        )
        remote_path = f"{tx.remote_root}/{name}"
        existing = tx.remote.get(name)
        local_hash = ""
        if existing is not None and existing.size == step.size:
            local_hash = self._local_sha256(step.source, tx.token)
            if self._matches_remote(tx, existing, local_hash):
                tx.log(f"OBB already matches on Quest; skipping transfer: {name}")
                tx.used.add(existing.name)
                return _PreparedObb(
                    step.source, remote_path, step.size, "unchanged", remote_existed=True
                )
        reusable, local_hash = self._find_reusable_obb(tx, step, local_hash)
        backup_path = f"{remote_path}.qar-old-{tx.id}-{step.index}"
        if reusable is not None:
            tx.log(f"Reusing identical Quest OBB without uploading: {reusable.name} -> {name}")
            tx.used.add(reusable.name)
            return _PreparedObb(
                step.source, remote_path, step.size, "renamed on Quest",
                reused_path=reusable.path,
                backup_path=backup_path,
                remote_existed=existing is not None,
            )
        staged = self._upload_obb(tx, step, local_hash)
        return _PreparedObb(
            step.source, remote_path, step.source.stat().st_size, "uploaded",
            staged_path=staged,
            backup_path=backup_path,
            remote_existed=existing is not None,
        )

    def _matches_remote(
        self, transaction: _ObbTransaction, candidate: _RemoteObb, local_hash: str
    ) -> bool:
        remote_hash = self._remote_sha256(
            transaction.target, candidate.path, transaction.token, transaction.log,
            cache=transaction.digests,
        )
        return bool(remote_hash) and remote_hash == local_hash

    def _find_reusable_obb(
        self, transaction: _ObbTransaction, step: _ObbStep, local_hash: str
    ) -> tuple[_RemoteObb | None, str]:
        """Find the same contents under an old name; also return the hash if computed."""
        if not transaction.allow_reuse:
            return None, local_hash
        wanted = {item.name for item in transaction.bundle.obbs}
        for candidate in transaction.remote.values():
            if (
                candidate.name in transaction.used
                or candidate.name in wanted
                or candidate.size != step.size
            ):
                continue
            local_hash = local_hash or self._local_sha256(step.source, transaction.token)
            if self._matches_remote(transaction, candidate, local_hash):
                return candidate, local_hash
        return None, local_hash

    def _upload_obb(
        self, transaction: _ObbTransaction, step: _ObbStep, local_hash: str
    ) -> str:
        """Push one OBB to a staging name, verify it there and return that path."""
        tx = transaction
        name = step.source.name
        total = len(tx.bundle.obbs)
        staged = f"{tx.remote_root}/.qar-new-{tx.id}-{step.index}-{name}"

        def report(fraction: float, detail: str) -> None:
            tx.progress(
                step.base + step.span * fraction * 0.97,
                self._copy_label(step.index, total, name, step.size, detail),
            )

        def rejected(message: str) -> BundleInstallError:
            self._remove_remote(tx.target, staged, tx.log)
            return BundleInstallError(
                message, failed_obbs=tuple(tx.bundle.obbs[step.index - 1:])
            )

        tx.progress(step.base, self._copy_label(step.index, total, name, step.size))
        try:
            self._push_with_progress(
                tx.target, step.source, staged, step.size, tx.token, tx.log, report
            )
            tx.token.raise_if_cancelled()
            remote_size = self._remote_file_size(tx.target, staged, tx.token, tx.log)
        except OperationCancelled:
            self._remove_remote(tx.target, staged, tx.log)
            raise
        except Exception as exc:
            raise rejected(f"OBB transfer failed for {name}: {exc}") from exc
        if remote_size != step.source.stat().st_size:
            raise rejected(f"Quest reported the wrong size for {name}.")
        tx.progress(
            step.base + step.span * 0.98,
            f"Verifying uploaded OBB {step.index} of {total} • {name}",
        )
        local_hash = local_hash or self._local_sha256(step.source, tx.token)
        remote_hash = self._remote_sha256(tx.target, staged, tx.token, tx.log)
        if not remote_hash:
            raise rejected(f"The Quest could not verify the SHA-256 checksum for {name}.")
        if remote_hash != local_hash:
            raise rejected(f"The uploaded OBB did not match the source file: {name}.")
        tx.log(f"Verified uploaded OBB with SHA-256: {name}")
        return staged

    def _push_with_progress(
        self,
        target: tuple[Path, str, str],
        source: Path,
        staged: str,
        size: int,
        token: CancellationToken,
        log: Callable[[str], None],
        report: Callable[[float, str], None],
    ) -> None:
        """Run ``adb push`` while a helper thread samples the staged size for progress."""
        stop = threading.Event()

        def quiet(_message: str) -> None:
            """Size probes run every second or two; keep them out of the activity log."""

        def sample() -> None:
            started = time.monotonic()
            last_bytes = 0
            last_time = started
            rate = 0.0
            # Wait before the first probe so short pushes never spawn extra commands.
            while not stop.wait(_PUSH_PROGRESS_INTERVAL):
                try:
                    current = self._remote_file_size(target, staged, CancellationToken(), quiet)
                except Exception:
                    continue
                if current is None or size <= 0:
                    continue
                now = time.monotonic()
                current = min(size, max(last_bytes, current))
                sample_rate = (current - last_bytes) / max(0.001, now - last_time)
                rate = 0.7 * rate + 0.3 * sample_rate if rate else sample_rate
                last_bytes, last_time = current, now
                fraction = min(1.0, current / size)
                detail = f"{current / 1024**2:.0f} MB of {size / 1024**2:.0f} MB"
                if rate > 0 and sample_rate > 0:
                    remaining = (size - current) / rate
                    detail += f" • {format_transfer_rate(rate)} • {format_eta(remaining)}"
                    detail += " on this file"
                elif current < size:
                    detail += " • Waiting for transfer…"
                if not stop.is_set():
                    report(fraction, detail)

        sampler = threading.Thread(target=sample, daemon=True)
        sampler.start()
        try:
            self.runner.run(
                (*target, "push", source, staged),
                token=token,
                log=log,
                timeout=_transfer_timeout(size),
            )
        finally:
            stop.set()
            sampler.join(timeout=0.5)

    def _remove_transaction_staging(
        self,
        bundle: BundleDraft,
        target: tuple[Path, str, str],
        log: Callable[[str], None],
    ) -> dict[str, list[str]]:
        prior: dict[str, list[str]] = {}
        remote_root = f"/sdcard/Android/obb/{bundle.package_name}"
        # "-a" is required: staged files are dotfiles, which ls hides by default.
        result = self.runner.run(
            (*target, "shell", "ls", "-1a", remote_root),
            log=log,
            check=False,
        )
        names = {raw.strip() for raw in result.output}
        stale = [
            f"{remote_root}/{name}"
            for name in names
            if name.startswith(".qar-new-") and _STAGING_NAME.fullmatch(name)
        ]
        for name in sorted(names):
            parked = _PARKED_NAME.fullmatch(name)
            if parked is None:
                continue
            original = parked.group(1)
            if original in names:
                prior.setdefault(original, []).append(f"{remote_root}/{name}")
                continue
            if any(
                other != name and other.startswith(original + ".qar-old-")
                and _PARKED_NAME.fullmatch(other) for other in names
            ):
                raise BundleInstallError(
                    f"Several backups exist for {original}. Check the Quest folder first."
                )
            # An interrupted activation left only the parked original; put it back.
            log(f"Restoring OBB parked by an interrupted install: {original}")
            restored = self.runner.run(
                (
                    *target,
                    "shell",
                    "mv",
                    shlex.quote(f"{remote_root}/{name}"),
                    shlex.quote(f"{remote_root}/{original}"),
                ),
                log=log,
                check=False,
            )
            if restored.returncode:
                raise BundleInstallError(f"Reconnect the Quest to restore {original}.")
        if stale:
            self._remove_remote_many(target, stale, log)
        return prior

    def _activate_prepared_obbs(
        self,
        prepared: tuple[_PreparedObb, ...],
        target: tuple[Path, str, str],
        token: CancellationToken,
        log: Callable[[str], None],
    ) -> None:
        if not prepared:
            return
        token.raise_if_cancelled()
        self.runner.run(
            (*target, "shell", "am", "force-stop", self._package_from_remote(prepared[0])),
            log=log,
            check=False,
        )
        activated: list[_PreparedObb] = []
        try:
            for item in prepared:
                token.raise_if_cancelled()
                if item.action == "unchanged":
                    continue
                if item.remote_existed:
                    self.runner.run(
                        (
                            *target,
                            "shell",
                            "mv",
                            shlex.quote(item.remote_path),
                            shlex.quote(item.backup_path),
                        ),
                        token=token,
                        log=log,
                    )
                # From here the original is parked as a backup; a failure on the next
                # step must restore it, so the item counts as activated already.
                activated.append(item)
                incoming = item.staged_path or item.reused_path
                self.runner.run(
                    (
                        *target,
                        "shell",
                        "mv",
                        shlex.quote(incoming),
                        shlex.quote(item.remote_path),
                    ),
                    token=token,
                    log=log,
                )
        except Exception:
            self._rollback_prepared_obbs(tuple(activated), target, log)
            raise

    def _verify_prepared_obbs(
        self,
        prepared: tuple[_PreparedObb, ...],
        target: tuple[Path, str, str],
        token: CancellationToken,
        log: Callable[[str], None],
    ) -> None:
        if not prepared:
            return
        token.raise_if_cancelled()
        # Every prepared file lives in the same package folder; size them in one call.
        remote_root = prepared[0].remote_path.rsplit("/", 1)[0]
        remote = self._remote_obbs(target, remote_root, token, log)
        for item in prepared:
            token.raise_if_cancelled()
            current = remote.get(item.source.name)
            size = (
                current.size
                if current is not None
                else self._remote_file_size(target, item.remote_path, token, log)
            )
            if size != item.size:
                raise BundleInstallError(
                    f"Quest reported the wrong size for {item.source.name}.",
                    failed_obbs=(item.source,),
                )

    def _finish_obb_sync_safely(
        self,
        bundle: BundleDraft,
        prepared: tuple[_PreparedObb, ...],
        target: tuple[Path, str, str],
        token: CancellationToken,
        log: Callable[[str], None],
        *,
        expected: set[str] | None,
    ) -> None:
        """Run post-verification cleanup without ever undoing the verified install."""
        try:
            self._finish_obb_sync(bundle, prepared, target, token, log, expected=expected)
        except OperationCancelled:
            log("Cancelled during cleanup; the verified install is kept as is.")
        except (CommandFailed, CommandTimedOut, OSError) as exc:
            log(f"Cleanup of old OBB files skipped: {exc}")

    def _finish_obb_sync(
        self,
        bundle: BundleDraft,
        prepared: tuple[_PreparedObb, ...],
        target: tuple[Path, str, str],
        token: CancellationToken,
        log: Callable[[str], None],
        *,
        expected: set[str] | None,
    ) -> None:
        token.raise_if_cancelled()
        backups = [
            item.backup_path for item in prepared if item.backup_path and item.remote_existed
        ]
        backups.extend(path for item in prepared for path in item.prior_backups)
        if backups:
            self._remove_remote_many(target, backups, log)
        if expected is None:
            if prepared:
                log("Existing OBB files outside this transfer were left untouched.")
            return
        remote_root = f"/sdcard/Android/obb/{bundle.package_name}"
        remote = self._remote_obbs(target, remote_root, token, log)
        previously_managed = set(bundle.managed_obb_names)
        obsolete: list[str] = []
        for remote_item in remote.values():
            if remote_item.name in expected:
                continue
            parsed = parse_obb_filename(remote_item.name, bundle.package_name)
            belongs_to_package = bool(
                parsed is not None
                and parsed.package_name.casefold() == bundle.package_name.casefold()
            )
            if belongs_to_package or remote_item.name in previously_managed:
                log(
                    f"Removing obsolete versioned OBB after verified update: {remote_item.name}"
                )
                obsolete.append(remote_item.path)
                if prepared:
                    obsolete.extend(
                        path for name, path in prepared[0].other_backups
                        if name == remote_item.name
                    )
        if obsolete:
            self._remove_remote_many(target, obsolete, log)

    def _rollback_prepared_obbs(
        self,
        prepared: tuple[_PreparedObb, ...],
        target: tuple[Path, str, str],
        log: Callable[[str], None],
    ) -> None:
        failures: list[str] = []

        def restore(source: str, destination: str) -> bool:
            try:
                result = self.runner.run(
                    (*target, "shell", "mv", shlex.quote(source), shlex.quote(destination)),
                    log=log, check=False,
                )
                if result.returncode == 0:
                    return True
            except (OSError, RuntimeError) as exc:
                log(f"Could not restore {source}: {exc}")
            failures.append(source)
            return False

        for item in reversed(prepared):
            if item.action == "unchanged":
                continue
            if item.reused_path and not restore(item.remote_path, item.reused_path):
                continue
            if item.remote_existed and item.backup_path:
                restore(item.backup_path, item.remote_path)
            elif not item.reused_path:
                self._remove_remote(target, item.remote_path, log)
        if failures:
            raise BundleInstallError(
                "OBB recovery incomplete. Reconnect the Quest and check the backups: "
                + ", ".join(failures)
            )

    def _remove_staged_obbs(
        self,
        prepared: tuple[_PreparedObb, ...],
        target: tuple[Path, str, str],
        log: Callable[[str], None],
    ) -> None:
        staged = [item.staged_path for item in prepared if item.staged_path]
        if staged:
            self._remove_remote_many(target, staged, log)

    def _remote_obbs(
        self,
        target: tuple[Path, str, str],
        remote_root: str,
        token: CancellationToken,
        log: Callable[[str], None],
    ) -> dict[str, _RemoteObb]:
        """List visible OBB files with their sizes using one remote command.

        ``stat`` formats carry no spaces so adb's unquoted argument forwarding cannot
        split them; the remote shell expands the glob itself.
        """
        token.raise_if_cancelled()
        remote: dict[str, _RemoteObb] = {}
        for prefix in (("stat",), ("toybox", "stat")):
            result = self.runner.run(
                (*target, "shell", *prefix, "-c", "%s:%n", f"{remote_root}/*"),
                token=token,
                log=log,
                check=False,
            )
            found_any = False
            for raw in result.output:
                size_text, separator, path = raw.strip().partition(":")
                if not separator or not size_text.isdigit():
                    continue
                found_any = True
                name = path.rsplit("/", 1)[-1]
                if name.startswith(".qar-") or not _OBB_NAME.fullmatch(name):
                    continue
                remote[name] = _RemoteObb(name, f"{remote_root}/{name}", int(size_text))
            if found_any or result.returncode == 0:
                break
        if remote or found_any:
            return remote
        # Fallback for shells without stat: list names, then size each one.
        listing = self.runner.run(
            (*target, "shell", "ls", "-1", remote_root),
            token=token,
            log=log,
            check=False,
        )
        for raw in listing.output:
            name = raw.strip()
            if name.startswith(".qar-") or not _OBB_NAME.fullmatch(name):
                continue
            path = f"{remote_root}/{name}"
            size = self._remote_file_size(target, path, token, log)
            if size is not None:
                remote[name] = _RemoteObb(name, path, size)
        return remote

    @staticmethod
    def _local_sha256(path: Path, token: CancellationToken) -> str:
        # Keep digests local to one transfer. Extractors can preserve both
        # size and mtime when replacing game data between installs.
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            while chunk := handle.read(8 * 1024 * 1024):
                token.raise_if_cancelled()
                digest.update(chunk)
        return digest.hexdigest()

    def _remote_sha256(
        self,
        target: tuple[Path, str, str],
        path: str,
        token: CancellationToken,
        log: Callable[[str], None],
        *,
        cache: dict[str, str] | None = None,
    ) -> str:
        if cache is not None and path in cache:
            return cache[path]
        digest_value = ""
        for command in (
            (*target, "shell", "sha256sum", shlex.quote(path)),
            (*target, "shell", "toybox", "sha256sum", shlex.quote(path)),
        ):
            token.raise_if_cancelled()
            result = self.runner.run(command, log=log, check=False)
            for line in result.output:
                digest = line.strip().split(maxsplit=1)[0].lower()
                if re.fullmatch(r"[0-9a-f]{64}", digest):
                    digest_value = digest
                    break
            if digest_value:
                break
        if cache is not None:
            cache[path] = digest_value
        return digest_value

    @staticmethod
    def _copy_label(index: int, count: int, name: str, size: int, detail: str = "") -> str:
        if size >= 1024**3:
            formatted = f"{size / (1024**3):.2f} GB"
        else:
            formatted = f"{size / (1024**2):.1f} MB"
        label = f"Uploading changed OBB {index} of {count} • {name} • {formatted}"
        return f"{label} • {detail}" if detail else label

    @staticmethod
    def _package_from_remote(item: _PreparedObb) -> str:
        prefix = "/sdcard/Android/obb/"
        value = item.remote_path.removeprefix(prefix)
        return value.split("/", 1)[0]

    def _remove_remote(
        self,
        target: tuple[Path, str, str],
        path: str,
        log: Callable[[str], None],
    ) -> None:
        self.runner.run(
            (*target, "shell", "rm", "-f", shlex.quote(path)),
            log=log,
            check=False,
        )

    def _remove_remote_many(
        self,
        target: tuple[Path, str, str],
        paths: list[str],
        log: Callable[[str], None],
    ) -> None:
        # adb shell forwards through a remote shell: quote every path exactly once.
        for start in range(0, len(paths), 32):
            self.runner.run(
                (
                    *target,
                    "shell",
                    "rm",
                    "-f",
                    *(shlex.quote(path) for path in paths[start : start + 32]),
                ),
                log=log,
                check=False,
            )

    def _verify_package(
        self,
        bundle: BundleDraft,
        target: tuple[Path, str, str],
        token: CancellationToken,
        progress: Callable[[float, str], None],
        log: Callable[[str], None],
    ) -> None:
        token.raise_if_cancelled()
        progress(0.94, "Verifying installed package")
        package_name = bundle.package_name
        if not self._package_is_installed(package_name, target, token, log):
            raise BundleInstallError("The Quest did not report the package after installation.")
        if bundle.version_code.isdecimal():
            actual = self._installed_version(package_name, target, token, log)
            if not actual:
                raise BundleInstallError("The Quest could not confirm the installed version.")
            if int(actual) != int(bundle.version_code):
                raise BundleInstallError(
                    f"Expected version {bundle.version_code} of {package_name}, "
                    f"but the Quest reported {actual}."
                )

    def _installed_version(
        self,
        package_name: str,
        target: tuple[Path, str, str],
        token: CancellationToken,
        log: Callable[[str], None],
    ) -> str:
        result = self.runner.run(
            (*target, "shell", "pm", "list", "packages", "--show-versioncode", package_name),
            token=token, log=log, check=False,
        )
        if result.returncode:
            return ""
        return parse_user_package_versions("\n".join(result.output)).get(package_name, "")

    def _package_is_installed(
        self,
        package_name: str,
        target: tuple[Path, str, str],
        token: CancellationToken,
        log: Callable[[str], None],
    ) -> bool:
        token.raise_if_cancelled()
        result = self.runner.run(
            (*target, "shell", "pm", "path", package_name),
            log=log,
            check=False,
        )
        return result.returncode == 0 and any(
            line.strip().startswith("package:") for line in result.output
        )

    @staticmethod
    def _confirmed_success(output: tuple[str, ...]) -> bool:
        return any(line.strip().lower() == "success" for line in output)

    def _remote_file_size(
        self,
        target: tuple[Path, str, str],
        remote_path: str,
        token: CancellationToken,
        log: Callable[[str], None],
    ) -> int | None:
        for command in (
            (*target, "shell", "stat", "-c", "%s", shlex.quote(remote_path)),
            (*target, "shell", "toybox", "stat", "-c", "%s", shlex.quote(remote_path)),
        ):
            token.raise_if_cancelled()
            result = self.runner.run(
                command,
                log=log,
                check=False,
            )
            for line in reversed(result.output):
                if line.strip().isdigit():
                    return int(line.strip())
        return None
