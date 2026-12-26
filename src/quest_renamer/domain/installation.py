"""Verified Quest installation results."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path

from quest_renamer.domain.models import BundleDraft
from quest_renamer.domain.operations import OperationCancelled


@dataclass(frozen=True, slots=True)
class InstalledObb:
    source: Path
    remote_path: str
    size: int
    action: str = "uploaded"


@dataclass(frozen=True, slots=True)
class BundleInstallResult:
    package_name: str
    apk: Path
    obbs: tuple[InstalledObb, ...]
    package_verified: bool
    verified_version: str = ""
    saved_identity: str = ""


class BundleInstallError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        failed_obbs: tuple[Path, ...] = (),
        apk_installed: bool = False,
        downgrade: bool = False,
        required_identity: str = "",
        failed_extra_files: tuple[Path, ...] = (),
    ) -> None:
        self.downgrade = downgrade
        self.required_identity = required_identity
        self.failed_obbs = failed_obbs
        self.failed_extra_files = failed_extra_files
        # True when the APK was already installed before the failure, so only the
        # OBB files need to be retried; False means the whole install must rerun.
        self.apk_installed = apk_installed
        super().__init__(message)


class InstalledPackageConflict(BundleInstallError):
    def __init__(self, package_name: str, downgrade_versions: tuple[str, str] | None = None):
        self.package_name = package_name
        self.downgrade_versions = downgrade_versions
        if downgrade_versions:
            super().__init__("Confirm the older version in Library before installing.")
            return
        super().__init__(f"{package_name} is already installed on the Quest.")


@dataclass(frozen=True, slots=True)
class InstallFailure:
    """What an unfinished install left on the headset, and how to carry on.

    ``retry`` is the bundle to send next, or ``None`` when nothing can be resumed.
    With ``files_only`` it holds just the pending files, because the APK is in place.
    """

    message: str
    cancelled: bool = False
    apk_installed: bool = False
    app_removed: bool = False
    downgrade: bool = False
    retry: BundleDraft | None = None
    files_only: bool = False


def describe_install_failure(
    bundle: BundleDraft,
    error: Exception,
    *,
    files_only: bool = False,
    app_removed: bool = False,
) -> InstallFailure:
    """Turn any install exception into one result shared by every install screen.

    ``files_only`` says ``bundle`` was already a retry of pending files.
    ``app_removed`` says the previous app was uninstalled to make way for it.
    """
    known = error if isinstance(error, BundleInstallError) else None
    if known and known.required_identity:
        bundle = replace(bundle, required_identity=known.required_identity)
    message = str(error) or error.__class__.__name__
    if files_only or (known is not None and known.apk_installed):
        if isinstance(error, OperationCancelled):
            message = "APK installed. File transfer stopped."
        reported = known is not None and known.apk_installed
        obbs = known.failed_obbs if known is not None and reported else ()
        extras = known.failed_extra_files if known is not None and reported else ()
        if obbs or extras:
            # Unlisted extra files were never reached when an OBB failed.
            pending = replace(
                bundle, obbs=obbs, auxiliary_files=extras or bundle.auxiliary_files
            )
            return InstallFailure(message, apk_installed=True, retry=pending, files_only=True)
        # Nothing specific is pending: repeat the files, or the APK if that is all there is.
        return InstallFailure(
            message, apk_installed=True, retry=bundle, files_only=files_only
        )
    cancelled = isinstance(error, OperationCancelled)
    if app_removed:
        reason = "The install was cancelled." if cancelled else message.rstrip()
        if not reason.endswith((".", "!", "?")):
            reason += "."
        return InstallFailure(
            "The old app and its saves were removed, but the new copy isn't installed. "
            f"{reason} Retry the installation to finish.",
            app_removed=True,
            retry=bundle,
        )
    return InstallFailure(
        message,
        cancelled=cancelled,
        downgrade=known is not None and known.downgrade,
        retry=bundle if known is not None and (
            known.failed_obbs or known.failed_extra_files
        ) else None,
    )
