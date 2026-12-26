"""Check that renaming in place won't discard files outside the build plan."""

import os
import stat
from pathlib import Path

from quest_renamer.domain.models import BuildRequest


def source_replacement_problem(request: BuildRequest) -> str:
    source = request.source
    root = source.root.resolve()
    if source.archive:
        return "Turn off Rename in place for ZIP archives."
    if source.selected_as_apk:
        return "To rename in place, select the whole game folder, not an individual APK."
    if root in {Path(root.anchor), Path.home().resolve()}:
        return "This source folder is too broad to rename in place."
    try:
        extras = source.extra_files
        if not request.copy_obbs and (source.obbs or extras):
            return "Rename in place needs OBB copying turned on, so no game files are lost."
        files = {source.apk, *source.obbs, *extras}
        if source.manifest is not None:
            files.add(source.manifest)  # regenerated in the new bundle
        # Match the resolved root even when the original selection came through
        # a path alias (e.g. /var on macOS or a short temp path on Windows).
        # Do not resolve the filename: traversal must still reject linked entries.
        files = {path.parent.resolve() / path.name for path in files}
        if unexpected := unexpected_entry(root, files):
            return (
                f"Renaming in place would leave behind {unexpected}. "
                "Build a separate copy instead."
            )
        if not os.access(root.parent, os.W_OK):
            return "The source folder's parent cannot be written to."
    except (OSError, ValueError) as exc:
        return f"The source folder could not be checked before renaming: {exc}"
    return ""


def unexpected_entry(root: Path, files: set[Path]) -> Path | None:
    """Reject unrelated files, directories and links before moving a whole tree."""
    directories = {
        parent for path in files for parent in path.parents
        if parent != root and parent.is_relative_to(root)
    }
    pending = [root]
    while pending:
        for path in pending.pop().iterdir():
            info = path.lstat()
            linked = stat.S_ISLNK(info.st_mode) or bool(
                getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            )
            if not linked and path in directories and stat.S_ISDIR(info.st_mode):
                pending.append(path)
            elif linked or path not in files or not stat.S_ISREG(info.st_mode):
                return path.relative_to(root)
    return None
