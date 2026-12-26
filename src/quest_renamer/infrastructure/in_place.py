"""Choose the game files an in-place rename can move instead of copying."""

from __future__ import annotations

import stat
from pathlib import Path

from quest_renamer.domain.models import BuildRequest
from quest_renamer.infrastructure.game_fixes import fixes_for


def movable_files(request: BuildRequest) -> frozenset[Path]:
    """Files whose contents stay the same and which sit on the output's drive.

    OBBs that a game fix may edit are left out, so an undo always returns the
    original bytes. Everything not listed here is copied as usual.
    """
    if not request.replace_source or not request.copy_obbs:
        return frozenset()
    source = request.source
    edited = request.package_name != source.package_name and fixes_for(source.package_name)
    candidates = (*(() if edited else source.obbs), *source.extra_files)
    root = source.root.resolve()
    device = root.parent.stat().st_dev
    movable = set()
    for path in candidates:
        info = path.lstat()
        if (
            stat.S_ISREG(info.st_mode)
            and info.st_dev == device
            and path.parent.resolve().is_relative_to(root)
        ):
            movable.add(path)
    return frozenset(movable)
