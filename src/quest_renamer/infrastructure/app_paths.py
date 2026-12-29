"""Cross-platform locations with no dependency on a GUI toolkit."""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class AppPaths:
    data: Path
    cache: Path

    @property
    def settings_file(self) -> Path:
        return self.data / "settings.json"

    @property
    def log_file(self) -> Path:
        return self.data / "logs" / "activity.log"

    @property
    def build_recovery_file(self) -> Path:
        return self.data / "build-recovery.json"

    @property
    def library_file(self) -> Path:
        return self.data / "library.json"


def platform_app_paths(
    *,
    system: str | None = None,
    environment: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> AppPaths:
    system = system or sys.platform
    environment = environment if environment is not None else os.environ
    home = (home or Path.home()).expanduser()

    if system.startswith("win"):
        local = Path(environment.get("LOCALAPPDATA", home / "AppData" / "Local"))
        root = local / "Quest APK Renamer"
        return AppPaths(data=root, cache=root / "cache")

    if system == "darwin":
        data = home / "Library" / "Application Support" / "Quest APK Renamer"
        cache = home / "Library" / "Caches" / "Quest APK Renamer"
        return AppPaths(data=data, cache=cache)

    data_base = Path(environment.get("XDG_DATA_HOME", home / ".local" / "share"))
    cache_base = Path(environment.get("XDG_CACHE_HOME", home / ".cache"))
    return AppPaths(
        data=data_base / "quest-apk-renamer",
        cache=cache_base / "quest-apk-renamer",
    )


def workspace_record(cache_root: Path, work: Path) -> Path:
    """Keep ownership records in the user's cache, not in shared ProgramData."""
    return cache_root / f".{work.name}.record"


def workspace_identity(work: Path) -> str:
    info = work.stat()
    return f"{info.st_dev}:{info.st_ino}"


def build_workspace_root(
    cache_root: Path,
    *,
    system: str | None = None,
    environment: Mapping[str, str] | None = None,
) -> Path:
    """Where temporary build folders go.

    Android's aapt2.exe can't open folders with non-English letters, such as a
    Windows user folder named in Arabic. ProgramData has a plain path and lets
    every user create folders in it.
    """
    system = system or sys.platform
    environment = environment if environment is not None else os.environ
    if not system.startswith("win") or str(cache_root).isascii():
        return cache_root
    shared = environment.get("PROGRAMDATA", "")
    if not shared or not shared.isascii() or not Path(shared).is_dir():
        return cache_root
    return Path(shared)
