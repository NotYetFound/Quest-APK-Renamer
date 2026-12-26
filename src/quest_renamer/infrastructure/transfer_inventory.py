"""Small, device-scoped receipts for files uploaded under Android/obb."""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import uuid
from collections.abc import Callable
from pathlib import Path, PurePosixPath

from quest_renamer.domain.operations import CancellationToken
from quest_renamer.infrastructure.process_runner import ProcessRunner

Target = tuple[Path, str, str]

# Only emit digests, never filenames. A single line per argument keeps filenames
# with spaces, quotes or newlines from confusing the response parser.
_PROBE = """
do
    d="$p"
    while [ -n "$d" ] && [ "$d" != /sdcard ]; do
        if [ -L "$d" ]; then echo -; continue 2; fi
        d=${d%/*}
    done
    if [ -f "$p" ]; then
        h=$(sha256sum < "$p") || h=-
        echo "${h%% *}"
    else
        echo -
    fi
done
"""


def batch_hashes(
    runner: ProcessRunner, target: Target, paths: list[str], token: CancellationToken
) -> dict[str, str]:
    """Bound command length and work per call. Unknown results use normal checks."""
    if len(paths) < 2:
        return {}
    verified: dict[str, str] = {}
    for start in range(0, len(paths), 24):
        token.raise_if_cancelled()
        group = paths[start:start + 24]
        command = "for p in " + shlex.join(group) + "; " + _PROBE
        if len(command.encode()) > 3500:
            continue
        try:
            result = runner.run((*target, "shell", command), token=token, check=False)
        except RuntimeError:
            token.raise_if_cancelled()
            continue
        if result.returncode or len(result.output) != len(group):
            continue
        for path, line in zip(group, result.output, strict=True):
            if re.fullmatch("[a-f0-9]{64}", line.strip()):
                verified[path] = line.strip()
    return verified


def record_transfers(
    directory: Path, runner: ProcessRunner, target: Target, package: str,
    verified: dict[str, str], uploaded: set[str], prune: bool,
    token: CancellationToken, log: Callable[[str], None],
) -> None:
    """Never adopt another installer's files or delete modified files or app data."""
    device = hashlib.sha256(target[-1].encode()).hexdigest()
    receipt = directory / device / f"{package}.json"
    try:
        previous = json.loads(receipt.read_text("utf-8")) if receipt.is_file() else {}
        if not isinstance(previous, dict):
            raise ValueError("Invalid game file receipt")
    except ValueError:
        log("Damaged receipt: rebuilding from new uploads without removing old files.")
        previous = {}
    prefix = f"obb/{package}/"
    current = {
        name: digest for name, digest in verified.items()
        if name.startswith(prefix) and (name in uploaded or previous.get(name) == digest)
    }
    for name, digest in previous.items():
        if name in verified:
            continue
        relative = PurePosixPath(name)
        if (
            not name.startswith(prefix) or relative.as_posix() != name
            or ".." in relative.parts or not isinstance(digest, str)
            or not re.fullmatch("[0-9a-f]{64}", digest)
        ):
            continue
        if not prune:
            current[name] = digest
            continue
        token.raise_if_cancelled()
        path = shlex.quote("/sdcard/Android/" + name)
        # Recheck ownership immediately before unlinking a single regular file.
        command = (
            f'p={path}; d="$p"; while [ -n "$d" ] && [ "$d" != /sdcard ]; do '
            '[ ! -L "$d" ] || exit 0; d=${d%/*}; done; '
            '[ -f "$p" ] || exit 0; h=$(sha256sum < "$p") || exit 1; '
            f'if [ "${{h%% *}}" = "{digest}" ]; then rm -f "$p" && echo REMOVED; fi'
        )
        result = runner.run((*target, "shell", command), token=token, check=False)
        if result.returncode:
            current[name] = digest
            log(f"Could not clean up obsolete file: {name}")
        elif "REMOVED" in result.output:
            log(f"Removed obsolete game file: {name}")
    if not current and not previous:
        return
    receipt.parent.mkdir(parents=True, exist_ok=True)
    temp = receipt.with_suffix(f".{uuid.uuid4().hex}.tmp")
    temp.write_text(json.dumps(current, sort_keys=True), encoding="utf-8")
    temp.replace(receipt)
