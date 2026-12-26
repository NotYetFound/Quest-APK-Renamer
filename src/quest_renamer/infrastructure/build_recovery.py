"""Crash-safe record of a staging folder and any game files moved into it.

An in-place rename moves the user's only copy of each OBB. The planned moves are
saved before the first one, so an interrupted rename can always be undone.
"""

from __future__ import annotations

import json
import os
import uuid
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Each planned move as (original path, path inside staging).
Moves = tuple[tuple[Path, Path], ...]


@dataclass(frozen=True, slots=True)
class BuildRecovery:
    staging: Path
    source: Path
    output: Path
    backup: Path | None = None
    moves: Moves = ()


def _records(path: Path) -> list[Path]:
    return [path, *sorted(path.parent.glob(f"{path.name}.*.json"))]


def write_build_recovery(
    record_path: Path,
    *,
    staging: Path,
    source: Path,
    output: Path,
    backup: Path | None = None,
    moves: Moves = (),
) -> None:
    record_path.parent.mkdir(parents=True, exist_ok=True)
    for candidate in _records(record_path):
        existing = _read_one(candidate)
        if existing and existing.staging == staging.resolve():
            record_path = candidate
            break
    else:
        if record_path.exists():
            record_path = record_path.with_name(f"{record_path.name}.{uuid.uuid4().hex}.json")
    temporary = record_path.with_suffix(record_path.suffix + ".tmp")
    payload = {
        "application": "Quest APK Renamer",
        "record_version": 1,
        "staging": str(staging.resolve()),
        "source": str(source.resolve()),
        "output": str(output.resolve(strict=False)),
        "backup": str(backup.parent.resolve() / backup.name) if backup else "",
        "moves": [[str(original), str(staged)] for original, staged in moves],
    }
    with temporary.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, indent=2) + "\n")
        handle.flush()
        os.fsync(handle.fileno())  # The record must reach the disk before any move does.
    os.replace(temporary, record_path)


def read_build_recovery(record_path: Path) -> BuildRecovery | None:
    for candidate in _records(record_path):
        if recovery := _read_one(candidate):
            return recovery
    return None


def _read_one(record_path: Path) -> BuildRecovery | None:
    if not record_path.is_file() or record_path.is_symlink():
        return None
    try:
        payload: Any = json.loads(record_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("application") != "Quest APK Renamer":
            return None
        raw_staging = Path(str(payload["staging"])).expanduser()
        if raw_staging.is_symlink():
            return None
        staging = raw_staging.resolve()
        source = Path(str(payload["source"])).resolve(strict=False)
        output = Path(str(payload["output"])).resolve(strict=False)
        moves = tuple(
            (Path(original), Path(staged)) for original, staged in payload.get("moves", ())
        )
    except (KeyError, OSError, TypeError, ValueError, RuntimeError):
        return None
    if any(
        ".." in (*original.parts, *staged.parts)
        or not original.is_relative_to(source)
        or not staged.is_relative_to(staging)
        for original, staged in moves
    ):
        return None
    if (
        ".staging-" not in staging.name
        or staging.parent != output.parent
        or not staging.is_dir()
        or staging.is_symlink()
    ):
        # Moved files may still be on a drive that is not connected right now.
        if not staging.exists() and (not moves or source.exists()):
            # A read-only stale pointer must not block startup.
            with suppress(OSError):
                record_path.unlink(missing_ok=True)
        return None
    backup = Path(str(payload.get("backup", "")))
    return BuildRecovery(
        staging, source, output,
        backup if backup.parent == staging.parent and backup.is_dir() else None,
        moves,
    )


def find_finished_backups(record_path: Path) -> tuple[Path, ...]:
    """Old files left behind when the app stopped between a finished swap and Trash.

    Call this first: the other readers drop the record of a build that has finished.
    """
    backups: list[Path] = []
    for candidate in _records(record_path):
        if not candidate.is_file() or candidate.is_symlink():
            continue
        try:
            payload: Any = json.loads(candidate.read_text(encoding="utf-8"))
            if payload.get("application") != "Quest APK Renamer" or not payload.get("backup"):
                continue
            staging, source, backup = (
                Path(str(payload[key])) for key in ("staging", "source", "backup")
            )
            if (
                backup.parent == staging.parent
                and backup.is_dir()
                and source.is_dir()
                and not os.path.lexists(staging)
            ):
                backups.append(backup)
        except (AttributeError, KeyError, OSError, ValueError):
            continue
    return tuple(backups)


def restore_moved_files(record_path: Path, staging: Path) -> int:
    """Return moved game files to the source folder; safe to repeat after a failure.

    Raises ``OSError`` with the record kept when a file cannot be moved back.
    """
    for candidate in _records(record_path):
        recovery = _read_one(candidate)
        if recovery and recovery.moves and recovery.staging == staging.resolve(strict=False):
            break
    else:
        return 0
    if recovery.backup and os.path.lexists(recovery.source):
        raise OSError(f"Both {recovery.source} and {recovery.backup} exist. Keep both folders.")
    if recovery.backup:
        os.replace(recovery.backup, recovery.source)
    restored = 0
    for original, staged in recovery.moves:
        # Only a missing file means the move never happened or was already undone.
        # Permission and drive errors must keep the journal and block partial cleanup.
        if (original.parent.resolve() != original.parent
                or staged.parent.resolve() != staged.parent):
            raise OSError(f"Cannot restore through a linked folder: {original}")
        try:
            staged.lstat()
        except FileNotFoundError:
            if not original.is_file():
                raise OSError(f"Cannot locate either copy of {original}") from None
            continue
        if staged.is_symlink() or not staged.is_file():
            raise OSError(f"Unexpected recovery file: {staged}")
        if os.path.lexists(original):
            raise FileExistsError(
                f"Keep both copies. Move {original} aside and retry recovery. "
                f"The other copy is at {staged}."
            )
        original.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staged, original)
        restored += 1
    write_build_recovery(
        record_path, staging=recovery.staging, source=recovery.source, output=recovery.output
    )
    return restored


def restore_interrupted_moves(record_path: Path) -> tuple[tuple[Path, ...], tuple[str, ...]]:
    """Undo every in-place rename that a crash or power cut interrupted.

    Returns the source folders that got files back, and any problems.
    """
    folders: list[Path] = []
    problems: list[str] = []
    for candidate in _records(record_path):
        recovery = _read_one(candidate)
        if recovery is None or not recovery.moves:
            continue
        try:
            if restore_moved_files(record_path, recovery.staging):
                folders.append(recovery.source)
        except OSError as exc:
            problems.append(f"{recovery.source.name}: {exc}")
    return tuple(folders), tuple(problems)


def clear_build_recovery(record_path: Path | None, staging: Path) -> None:
    if record_path is None:
        return
    for candidate in _records(record_path):
        recovery = _read_one(candidate)
        if recovery and recovery.staging == staging.resolve(strict=False):
            candidate.unlink(missing_ok=True)
