"""Safety checks for user-requested cleanup of old app-created output folders."""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from quest_renamer.domain.models import BundleDraft
from quest_renamer.domain.package_ids import is_valid_package_id
from quest_renamer.domain.replacement import unexpected_entry


class ManagedOutputError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ManagedOutput:
    root: Path
    report: Path
    package_name: str
    apk_name: str
    total_size: int
    file_count: int


def _legacy_extras_match(bundle: BundleDraft, planned: dict[str, int]) -> bool:
    """1.5.0 and 1.5.1 listed companion files only in the build report."""
    report = bundle.root / "quest-renamer-report.json"
    if report.is_symlink():
        raise ManagedOutputError("The build report cannot be a link.")
    try:
        payload = json.loads(report.read_text(encoding="utf-8"))
    except ValueError:
        payload = None
    app = payload.get("application") if isinstance(payload, dict) else None
    if (isinstance(app, dict) and app.get("name") == "Quest APK Renamer"
            and app.get("version") in ("1.5.0", "1.5.1")):
        extras = payload.get("extra_files")
        packages = payload.get("packages")
        expected = sorted(p.relative_to(bundle.root).as_posix() for p in bundle.extra_files)
        if (not isinstance(packages, dict) or packages.get("output") != bundle.package_name
                or not isinstance(extras, list) or not all(isinstance(x, str) for x in extras)
                or sorted(extras) != expected):
            raise ManagedOutputError("Older build report doesn't match the game files.")
        return bool(planned) and set(planned) == set(expected)
    return False


def verify_build_inventory(bundle: BundleDraft) -> str:
    """Compare a complete install plan with our published file list, never opening
    a path supplied by the manifest. Partial retries have their own pinned subset.
    """
    if not (bundle.root / "quest-renamer-report.json").is_file():
        return ""
    manifest = bundle.root / "release.manifest"
    if not manifest.is_file() or manifest.is_symlink():
        raise ManagedOutputError("The finished folder needs its original release.manifest.")
    planned = {
        path.relative_to(bundle.root).as_posix(): path.stat().st_size
        for path in (bundle.apk, *bundle.obbs, *bundle.extra_files)
    }
    with manifest.open(encoding="utf-8-sig", newline="") as handle:
        rows = csv.reader(handle, delimiter=";")
        if not any(row == ["#filelist"] for row in rows):
            raise ManagedOutputError("The finished folder has no file list. Rebuild it.")
        for row in rows:
            if not row or row[0] in ("type", "d"):
                continue
            if len(row) != 3 or row[0] != "f" or not row[2].isdecimal():
                raise ManagedOutputError("The finished folder has an invalid file list.")
            name = row[1].removeprefix("./")
            if planned.pop(name, None) != int(row[2]):
                raise ManagedOutputError(f"Missing or changed build file: {name}. Rebuild it.")
    if _legacy_extras_match(bundle, planned):
        return "Older build: extra files checked by name only against the build report."
    if planned:
        raise ManagedOutputError(f"Unexpected build file: {next(iter(planned))}. Rebuild it.")
    return ""


def inspect_managed_output(
    folder: Path, *, installed: BundleDraft | None = None
) -> ManagedOutput:
    root = folder.expanduser().resolve()
    if not root.is_dir():
        raise ManagedOutputError("Choose an existing renamed output folder.")
    if root == Path.home().resolve() or root == Path(root.anchor):
        raise ManagedOutputError("That folder is too broad to clean safely.")
    report = root / "quest-renamer-report.json"
    if not report.is_file() or report.is_symlink():
        raise ManagedOutputError(
            "This is not a verified Quest APK Renamer output. "
            "The required build report is missing."
        )
    try:
        payload: Any = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ManagedOutputError("The build report is unreadable or damaged.") from exc
    if not isinstance(payload, dict):
        raise ManagedOutputError("The build report has an invalid format.")
    application = payload.get("application")
    packages = payload.get("packages")
    apk = payload.get("apk")
    if (
        not isinstance(application, dict)
        or application.get("name") != "Quest APK Renamer"
        or not isinstance(packages, dict)
        or not isinstance(apk, dict)
    ):
        raise ManagedOutputError("The folder was not created by this app.")
    package_name = str(packages.get("output") or "")
    apk_name = str(apk.get("name") or "")
    apk_path = root / apk_name
    if not package_name or not apk_name or apk_path.parent != root or not apk_path.is_file():
        raise ManagedOutputError("The finished APK named by the build report is missing.")
    total_size = 0
    file_count = 0
    if installed is not None:
        if (
            installed.selected_as_apk or folder.is_symlink() or apk_path.is_symlink()
            or not is_valid_package_id(package_name)
            or installed.root.resolve() != root or installed.apk.resolve() != apk_path
            or installed.package_name != package_name or apk_name != apk_path.name
            or apk.get("size") != apk_path.stat().st_size
        ):
            raise ManagedOutputError("The output does not match the installed game.")
        rows = payload.get("obbs")
        extras = payload.get("extra_files")
        if (
            not isinstance(rows, list) or not isinstance(extras, list)
            or not all(
                isinstance(row, dict) and isinstance(row.get("output"), str)
                for row in rows
            )
            or not all(isinstance(name, str) for name in extras)
        ):
            raise ManagedOutputError("The build report has no valid file list.")
        files = {
            report, apk_path, root / "release.manifest", root / "RENAME-REPORT.json",
            root / "RENAME-REPORT.txt", root / "quest-renamer-report.txt",
            root / "RENAMED-BUNDLE.txt",
        }
        for name in [*(row["output"] for row in rows), *extras]:
            path = root / name
            if (
                Path(name).is_absolute() or ".." in path.parts
                or not (
                    path.is_relative_to(root / package_name)
                    or path.is_relative_to(root / "Android" / "data" / package_name)
                )
            ):
                raise ManagedOutputError("Unexpected data path in the build report.")
            files.add(path)
        if unexpected := unexpected_entry(root, files):
            raise ManagedOutputError(f"Unexpected file or folder: {unexpected}")
    try:
        for path in files if installed is not None else root.rglob("*"):
            if path.is_file() and not path.is_symlink():
                total_size += path.stat().st_size
                file_count += 1
    except OSError as exc:
        raise ManagedOutputError(f"The output size could not be checked: {exc}") from exc
    return ManagedOutput(root, report, package_name, apk_name, total_size, file_count)
