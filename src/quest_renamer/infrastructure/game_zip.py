"""Extract a single game into a private directory owned by its bundle."""

from __future__ import annotations

import ntpath
import shutil
import stat
import tempfile
import zipfile
from collections.abc import Callable
from pathlib import Path, PureWindowsPath

from quest_renamer.domain.operations import CancellationToken
from quest_renamer.domain.package_files import mac_metadata


def _reserved(name: str) -> bool:
    check = getattr(ntpath, "isreserved", None)
    return bool(check(name)) if check else PureWindowsPath(name).is_reserved()


def _unsafe_component(part: str) -> bool:
    return (
        not part or part in {".", ".."} or part.endswith((" ", "."))
        or ":" in part or _reserved(part) or any(ord(c) < 32 for c in part)
    )


def unpack_game(
    archive: Path, cache: Path | None = None, token: CancellationToken | None = None,
    progress: Callable[[float, str], None] | None = None,
) -> tuple[tempfile.TemporaryDirectory[str], Path]:
    if cache:
        cache.mkdir(parents=True, exist_ok=True)
    workspace = tempfile.TemporaryDirectory(
        dir=cache, prefix="qapkr-zip-", ignore_cleanup_errors=True
    )
    root = Path(workspace.name).resolve()
    try:
        with zipfile.ZipFile(archive) as source:
            entries = source.infolist()
            if len(entries) > 100_000:
                raise ValueError("Too many files in this ZIP.")
            capacity = min(128 * 1024**3, shutil.disk_usage(root).free - 256 * 1024**2)
            names: set[str] = set()
            files: dict[Path, zipfile.ZipInfo] = {}
            for item in entries:
                if token:
                    token.raise_if_cancelled()
                normalized = item.orig_filename.replace("\\", "/")
                name = normalized.removesuffix("/")
                parts = name.split("/")
                if any(mac_metadata(p) for p in parts):
                    continue
                kind = stat.S_IFMT(item.external_attr >> 16)
                if (
                    kind not in (0, stat.S_IFREG, stat.S_IFDIR)
                    or item.flag_bits & 1
                    or any(_unsafe_component(p) for p in parts)
                    or name.casefold() in names
                ):
                    raise ValueError(f"Unsafe, encrypted or duplicate ZIP entry: {name}")
                names.add(name.casefold())
                if not normalized.endswith("/") and kind != stat.S_IFDIR:
                    files[root.joinpath(*parts)] = item
            apks = [p for p in files if p.suffix.lower() == ".apk"]
            if len(apks) != 1:
                raise ValueError("Select a ZIP containing exactly one APK.")
            game = apks[0].parent
            for path in tuple(files):
                if path.parent == root and path.name.casefold() in {
                    "readme", "readme.txt", "readme.md", "license", "license.txt",
                } and game != root:
                    del files[path]
            if any(not p.is_relative_to(game) for p in files):
                raise ValueError("Keep all game files together under the APK's folder.")
            total = sum(entry.file_size for entry in files.values())
            if total > capacity:
                raise ValueError("ZIP exceeds the extraction limit or available cache space.")
            copied = 0
            last_percent = -1
            for path, item in files.items():
                if token:
                    token.raise_if_cancelled()
                path.parent.mkdir(parents=True, exist_ok=True)
                with source.open(item) as reader, path.open("xb") as writer:
                    while chunk := reader.read(1024**2):
                        if token:
                            token.raise_if_cancelled()
                        writer.write(chunk)
                        copied += len(chunk)
                        percent = copied * 100 // max(1, total)
                        if progress and percent != last_percent:
                            progress(copied / max(1, total), f"Extracting ZIP • {percent}%")
                            last_percent = percent
                if path.stat().st_size != item.file_size:
                    raise ValueError(f"Incomplete ZIP entry: {path.name}")
        return workspace, game
    except Exception:
        workspace.cleanup()
        raise
