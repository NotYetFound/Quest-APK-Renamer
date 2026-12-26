"""Read-only discovery of Quest bundle folders."""

from __future__ import annotations

import csv
import stat
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from quest_renamer.domain.models import BundleDraft
from quest_renamer.domain.obb_names import is_safe_preserved_obb, parse_obb_filename
from quest_renamer.domain.operations import CancellationToken
from quest_renamer.domain.package_files import mac_metadata
from quest_renamer.domain.package_ids import is_valid_package_id
from quest_renamer.infrastructure.game_zip import unpack_game


def _obb_file(path: Path) -> bool:
    if path.suffix.lower() != ".obb" or mac_metadata(path.name):
        return False
    try:
        actual = path.resolve(strict=True)
        if actual.suffix.lower() != ".obb" or not stat.S_ISREG(actual.stat().st_mode):
            raise BundleSelectionError(f"{path.name} must point to a regular .obb file.")
        if path.is_symlink() or path.parent != actual.parent:
            with actual.open("rb"):
                pass
    except (OSError, RuntimeError) as exc:
        raise BundleSelectionError(f"Missing or unreadable OBB link: {path}") from exc
    return True


def _files_with_suffix(folder: Path, suffix: str) -> list[Path]:
    """Direct children with the given extension, matched case-insensitively.

    Windows users regularly ship ``Game.APK``/``.OBB``; ``Path.glob`` is
    case-sensitive on Linux and macOS and would report "no APK found".
    """
    try:
        entries = list(folder.iterdir())
    except OSError:
        return []
    return sorted(
        path for path in entries
        if not mac_metadata(path.name) and path.suffix.lower() == suffix
    )


def _loose_obbs(places: list[Path], claimed: Callable[[Path], bool]) -> set[Path]:
    """OBBs outside a package folder. A broken link only matters once it is claimed."""
    return {
        path for place in places for path in _files_with_suffix(place, ".obb")
        if claimed(path) and _obb_file(path)
    }


def _claimed_before_analysis(path: Path) -> bool:
    """Leave unreadable links that name a package until the APK's ID is known."""
    if parse_obb_filename(path.name) is None:
        return True
    try:
        return _obb_file(path)
    except BundleSelectionError:
        return False


class BundleSelectionError(ValueError):
    """A selected folder cannot be represented as one unambiguous bundle."""


def _is_directory(path: Path, *, linked: bool = False) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if linked and (path.is_symlink() or getattr(info, "st_file_attributes", 0)
                   & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        try:
            destination = path.resolve(strict=True)
            if not destination.is_dir() or destination in {
                Path.home(), Path(destination.anchor)
            }:
                raise BundleSelectionError(f"Not a game data directory: {path}")
        except (OSError, RuntimeError) as exc:
            raise BundleSelectionError(f"Broken game folder link: {path}") from exc
        return True
    return stat.S_ISDIR(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _package_directory(root: Path, package: str) -> Path:
    """Only look below this APK, and only after its package ID is known."""
    if package != package.strip() or not is_valid_package_id(package):
        raise BundleSelectionError("The game data package ID is invalid.")
    parents = [root]
    for child in root.iterdir():
        if child.name.casefold() == "obb" and _is_directory(child, linked=True):
            parents.append(child)
        elif child.name.casefold() == "android" and _is_directory(child, linked=True):
            parents.extend(
                path for path in child.iterdir()
                if path.name.casefold() == "obb" and _is_directory(path, linked=True)
            )
    matches = [
        parent / package for parent in parents if _is_directory(parent / package, linked=True)
    ]
    matches = [
        p for p in matches if any(not mac_metadata(x.name) for x in p.iterdir())
    ]
    if len(matches) > 1:
        locations = ", ".join(sorted(str(path.relative_to(root)) for path in matches))
        raise BundleSelectionError(
            f"Multiple game data folders match this APK: {locations}. "
            "Choose a game folder containing only one copy."
        )
    return matches[0] if matches else root / package


def _obb_package(path: Path, expected_package: str = "") -> str:
    parsed = parse_obb_filename(path.name, expected_package)
    return parsed.package_name if parsed is not None else ""


def _package_obbs(directory: Path, package: str) -> tuple[Path, ...]:
    # Unlike unrelated download folders, a known data folder must be readable.
    files = tuple(sorted(
        path for path in directory.iterdir()
        if _obb_file(path)
    ))
    invalid = [
        path.name for path in files
        if not is_safe_preserved_obb(path.name)
        or ((owner := _obb_package(path, package)) and owner.casefold() != package.casefold())
    ]
    if invalid:
        raise BundleSelectionError(
            "The package OBB folder contains unsupported or mismatched files "
            f"({', '.join(invalid[:3])})."
        )
    return files


def _pin_links(files: tuple[Path, ...] | set[Path]) -> tuple[tuple[Path, Path], ...]:
    return tuple((p, dest) for p in files if (dest := p.resolve(strict=True)) != p)


def _release_metadata(path: Path | None) -> dict[str, str]:
    if path is None or not path.is_file():
        return {}
    try:
        lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return {}
    for index, line in enumerate(lines):
        if line.startswith("Game Name;") and index + 1 < len(lines):
            keys = next(csv.reader([line], delimiter=";"))
            values = next(csv.reader([lines[index + 1]], delimiter=";"))
            return dict(zip(keys, values, strict=False))
    return {}


class LocalBundleInspector:
    """Find the visible APK, OBB, and release manifest without decoding the APK."""

    def __init__(self, cache_root: Path | None = None) -> None:
        self.cache_root = cache_root

    def inspect_folder(self, folder: Path) -> BundleDraft:
        folder = folder.expanduser().resolve()
        if not folder.is_dir():
            raise BundleSelectionError("That folder no longer exists.")

        apks = tuple(
            sorted(path for path in _files_with_suffix(folder, ".apk") if path.is_file())
        )
        if not apks:
            raise BundleSelectionError("No APK was found in the selected folder.")
        if len(apks) > 1:
            names = ", ".join(path.name for path in apks[:3])
            raise BundleSelectionError(
                f"This folder contains multiple APKs ({names}). Choose one game folder."
            )

        return self._bundle_for_apk(folder, apks[0], exact_apk=False)

    def inspect_apk(
        self, apk: Path, *, token: CancellationToken | None = None,
        progress: Callable[[float, str], None] | None = None,
    ) -> BundleDraft:
        """Select one exact APK while pairing data from its containing folder."""
        apk = apk.expanduser().resolve()
        if apk.suffix.lower() == ".zip":
            workspace, game = unpack_game(apk, self.cache_root, token, progress)
            try:
                draft = self.inspect_folder(game)
                return replace(
                    draft, archive=apk, workspace=workspace,
                    game_name=apk.stem if draft.game_name == game.name else draft.game_name,
                )
            except Exception:
                workspace.cleanup()
                raise
        if not apk.is_file() or apk.suffix.lower() != ".apk":
            raise BundleSelectionError("That APK no longer exists.")
        return self._bundle_for_apk(apk.parent, apk, exact_apk=True)

    def apply_apk_identity(
        self,
        bundle: BundleDraft,
        package_name: str,
    ) -> BundleDraft:
        """Attach only expansion files proven to belong to an analyzed APK."""
        folder = bundle.root.resolve()
        package_dir = _package_directory(folder, package_name)
        package_files = (
            _package_obbs(package_dir, package_name)
            if _is_directory(package_dir, linked=True) else ()
        )

        candidates = _loose_obbs(
            [folder, *(
                child for child in folder.iterdir()
                if child != package_dir and _is_directory(child)
            )],
            lambda path: _obb_package(path, package_name).casefold()
            == package_name.casefold(),
        )
        candidates.update(package_files)
        candidates.update(
            path
            for path in bundle.obbs
            if bundle.data_parent is None
            and parse_obb_filename(path.name, package_name) is None
            and is_safe_preserved_obb(path.name)
        )
        excluded = [
            path.name for path in bundle.obbs if path not in candidates
        ]
        if excluded:
            raise BundleSelectionError(
                "The selected OBB files do not match the APK's app ID "
                f"({package_name}): {', '.join(excluded[:3])}. "
                "Choose a complete update folder with matching APK and OBB files. "
                "Nothing has been renamed or installed."
            )
        return replace(
            bundle,
            obbs=tuple(sorted(candidates)),
            package_name=package_name,
            data_parent=package_dir.parent if package_dir.parent != folder else None,
            obb_links=_pin_links(candidates),
        )

    def _bundle_for_apk(
        self,
        folder: Path,
        apk: Path,
        *,
        exact_apk: bool,
    ) -> BundleDraft:
        manifest = folder / "release.manifest"
        manifest_path = manifest if manifest.is_file() else None
        metadata = _release_metadata(manifest_path)
        package_name = metadata.get("Package Name", "").strip()
        if not is_valid_package_id(package_name):
            package_name = ""

        obbs: tuple[Path, ...] = ()
        data_parent = None
        if package_name:
            package_obb_dir = _package_directory(folder, package_name)
            if _is_directory(package_obb_dir, linked=True):
                if package_obb_dir.parent != folder:
                    data_parent = package_obb_dir.parent
                obbs = _package_obbs(package_obb_dir, package_name)
            else:
                obbs = tuple(sorted(_loose_obbs(
                    [folder],
                    lambda path: _obb_package(path, package_name).casefold()
                    == package_name.casefold(),
                )))
        else:
            apks = tuple(path for path in _files_with_suffix(folder, ".apk") if path.is_file())
            # An exact APK in a mixed download folder has no trustworthy way to
            # identify which neighboring expansion files belong to it.
            if not exact_apk or len(apks) == 1:
                candidates = tuple(sorted(_loose_obbs(
                    [folder, *(child for child in folder.iterdir() if _is_directory(child))],
                    _claimed_before_analysis,
                )))
                unsafe = tuple(
                    path.name
                    for path in candidates
                    if not is_safe_preserved_obb(path.name)
                )
                packages = {_obb_package(path).casefold() for path in candidates}
                packages.discard("")
                if unsafe:
                    names = ", ".join(unsafe[:3])
                    raise BundleSelectionError(
                        f"Expansion files use unsupported names ({names})."
                    )
                if len(packages) > 1:
                    raise BundleSelectionError(
                        "This folder contains OBB files for multiple packages. "
                        "Choose one complete game folder."
                    )
                obbs = candidates

        return BundleDraft(
            root=folder,
            apk=apk,
            obbs=obbs,
            obb_links=_pin_links(obbs),
            manifest=manifest_path,
            game_name=metadata.get("Game Name", "").strip() or folder.name,
            package_name=package_name,
            version_code=metadata.get("Version Code", "").strip(),
            selected_as_apk=exact_apk,
            data_parent=data_parent,
        )
