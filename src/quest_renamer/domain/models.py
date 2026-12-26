"""Typed domain models shared by workflows and platform adapters."""

from __future__ import annotations

import tempfile
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from quest_renamer.domain.obb_names import renamed_obb_filenames
from quest_renamer.domain.package_files import (
    app_data_folders,
    mac_metadata,
    package_extra_files,
    validate_extra_path,
)
from quest_renamer.domain.package_ids import is_valid_package_id
from quest_renamer.domain.signers import SignerIdentity


class CheckState(StrEnum):
    WAITING = "waiting"
    RUNNING = "running"
    PASSED = "passed"
    WARNING = "warning"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class BundleDraft:
    root: Path
    apk: Path
    obbs: tuple[Path, ...] = ()
    manifest: Path | None = None
    game_name: str = ""
    package_name: str = ""
    version_code: str = ""
    signer_identity: SignerIdentity | None = None
    signer_lineage: str = ""
    managed_obb_names: tuple[str, ...] = ()
    # None discovers the complete set; a tuple pins the subset for transfer retry.
    auxiliary_files: tuple[Path, ...] | None = None
    selected_as_apk: bool = False
    data_parent: Path | None = None
    archive: Path | None = None
    obb_links: tuple[tuple[Path, Path], ...] = ()
    workspace: tempfile.TemporaryDirectory[str] | None = field(
        default=None, repr=False, compare=False
    )
    # A retry may not silently become an unmanaged install after a key save failed.
    required_identity: str = ""
    # One confirmed (installed, selected) version pair, never persisted to disk.
    confirmed_downgrade: tuple[str, str] | None = None

    def check_obb_links(self) -> None:
        pinned = dict(self.obb_links)
        for path in self.obbs:
            # Normalize directory aliases without following a newly substituted file link.
            expected = pinned.get(path)
            if expected is None:
                expected = path.parent.resolve(strict=True) / path.name
            if path.resolve(strict=True) != expected:
                raise ValueError(f"OBB link changed. Select the source again: {path.name}")

    @property
    def source_path(self) -> Path:
        return self.archive or self.root

    @property
    def output_base(self) -> Path:
        return self.archive.with_suffix("") if self.archive else self.root

    @property
    def package_folder(self) -> Path:
        parent = self.data_parent or self.root
        if parent != self.root and (
            parent.resolve() == self.root.resolve() / parent.relative_to(self.root)
        ):
            validate_extra_path(parent, self.root)
        return parent / self.package_name

    @property
    def extra_files(self) -> tuple[Path, ...]:
        return tuple(path for path, _ in self.extra_destinations())

    def extra_destinations(self, target: str = "") -> tuple[tuple[Path, Path], ...]:
        """Map each companion file to its path relative to Android on the Quest."""
        package = self.package_name
        if not package and not self.auxiliary_files:
            return ()
        target = target or package
        if any(p != p.strip() or not is_valid_package_id(p) for p in (package, target)):
            raise ValueError("The game data package ID is invalid.")
        folder = self.package_folder
        roots = app_data_folders(self.root, package)
        files = self.auxiliary_files
        if files is None:
            # A linked OBB tree grants access only to its direct expansion files.
            files = (package_extra_files(folder.parent, package)
                     if not self._package_folder_is_linked() else ())
            found = []
            resolved = self.root.resolve()
            for candidate in roots:
                validate_extra_path(resolved / candidate.relative_to(self.root), resolved)
                if candidate.is_dir() and any(candidate.iterdir()):
                    found.append(candidate)
            if len(found) > 1:
                raise ValueError(
                    f"Both data/{package} and Android/data/{package} exist. "
                    "Keep just one app data folder."
                )
            if found:
                files += package_extra_files(found[0].parent, package, include_obbs=True)
        plan: list[tuple[Path, Path]] = []
        seen: set[str] = set()
        for path in files:
            data = next((base for base in roots if path.is_relative_to(base)), None)
            base = data or folder
            if self.auxiliary_files is not None:
                if data:
                    validate_extra_path(path, self.root)
                else:
                    validate_extra_path(path, base)
                if not path.is_file():
                    raise ValueError(f"Missing game file: {path.name}")
            relative = path.relative_to(base)
            if data is None and path.suffix.lower() == ".obb":
                (name,) = renamed_obb_filenames(
                    (path,), source_package=package, target_package=target
                )
                if target != package:
                    relative = relative.with_name(name)
            destination = Path("data" if data else "obb") / target / relative
            key = destination.as_posix().casefold()
            if key in seen:
                raise ValueError(f"Multiple files would overwrite {destination}.")
            seen.add(key)
            plan.append((path, destination))
        return tuple(plan)

    def _package_folder_is_linked(self) -> bool:
        folder = self.package_folder
        return folder.resolve() != self.root.resolve() / folder.relative_to(self.root)

    @property
    def skipped_links(self) -> tuple[Path, ...]:
        """Companion files reached only through links, which are never copied."""
        package = self.package_name
        if not package:
            return ()
        folder = self.package_folder
        skipped: list[Path] = []
        if self._package_folder_is_linked():
            skipped.extend(sorted(
                path for path in (folder.iterdir() if folder.is_dir() else ())
                if not mac_metadata(path.name) and path.suffix.lower() != ".obb"
            ))
        else:
            package_extra_files(folder.parent, package, skipped=skipped)
        for base in app_data_folders(self.root, package):
            package_extra_files(base.parent, package, include_obbs=True, skipped=skipped)
        return tuple(skipped)

    @property
    def skipped_links_warning(self) -> str:
        try:
            skipped = self.skipped_links
        except (OSError, ValueError):
            return ""  # Reading the same files for the copy reports the real problem.
        if not skipped:
            return ""
        names = ", ".join(path.name for path in skipped[:3])
        if len(skipped) > 3:
            names += f" and {len(skipped) - 3} more"
        return (
            f"Linked game data won't be included: {names}. "
            "Copy the real files into the game folder to include them."
        )

    @property
    def total_size(self) -> int:
        paths = (self.apk, *self.obbs, *self.extra_files)
        return sum(path.stat().st_size for path in paths if path.is_file())


@dataclass(frozen=True, slots=True)
class ReadinessCheck:
    key: str
    label: str
    state: CheckState
    detail: str = ""


@dataclass(frozen=True, slots=True)
class BuildRequest:
    source: BundleDraft
    package_name: str
    output_root: Path
    copy_obbs: bool = True
    sign_apk: bool = True
    patches: tuple[str, ...] = field(default_factory=tuple)
    replace_source: bool = False
    signing_keystore: Path | None = None
    signing_metadata: Path | None = None
    # Optional display name for the copy; ``app_label`` wins over the suffix.
    app_label: str = ""
    app_label_suffix: str = ""
    # Legacy: move Java packages too (refused when native code binds to them).
    rename_java_packages: bool = False
    replace_output: bool = False


@dataclass(frozen=True, slots=True)
class DeviceSnapshot:
    connected: bool
    status: str = "disconnected"
    serial: str = ""
    model: str = ""
    free_bytes: int | None = None
    detail: str = ""
    # (serial, label) pairs when several authorized devices are attached and the
    # user has to pick one.
    candidates: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class InstalledQuestApp:
    """One user-installed Android package reported by a connected headset."""

    package_name: str
    version_code: str = ""
    version_name: str = ""
    app_name: str = ""
    icon_path: str = ""
