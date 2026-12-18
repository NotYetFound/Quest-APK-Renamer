"""Safety checks for user-requested cleanup of old app-created output folders."""

from __future__ import annotations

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
                or not path.is_relative_to(root / package_name)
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
