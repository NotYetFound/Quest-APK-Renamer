"""Desktop-only conveniences; never treat the entire cache as disposable."""

from __future__ import annotations

import os
import re
import shutil
import stat
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

from PySide6.QtCore import Property, QObject, Signal, Slot

_SCRATCH = {
    "imports": "qapkr-zip-",
    "build": "quest-renamer-build-",
    "inspector": "quest-renamer-inspector-",
}


def _link(path: Path) -> bool:
    if os.name == "nt" and path.exists():
        return bool(getattr(path.lstat(), "st_file_attributes", 0)
                    & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    return path.is_symlink()


def scratch(cache: Path) -> Iterator[Path]:
    if _link(cache):
        return
    for name, prefix in _SCRATCH.items():
        folder = cache / name
        if _link(folder) or not folder.is_dir():
            continue
        for child in folder.iterdir():
            if (not _link(child) and child.is_dir()
                    and re.fullmatch(prefix + "[a-z0-9_]{8}", child.name)):
                yield child


def measure(root: Path) -> int:
    total = 0
    for folder, dirs, files in os.walk(root):
        dirs[:] = [name for name in dirs if not _link(Path(folder) / name)]
        for name in files:
            path = Path(folder) / name
            if not _link(path):
                total += path.stat().st_size
    return total


class Desktop(QObject):
    changed = Signal()
    finished = Signal(str, bool)
    routed = Signal(str, list)

    def __init__(self, cache: Path, busy: Callable[[], bool]) -> None:
        super().__init__()
        self.cache = cache
        self.busy = busy
        # Snapshot only old workspaces, before any operation starts this session.
        try:
            self.old = {p: p.stat() for p in scratch(cache)}
        except OSError:
            self.old = {}
        self._status = "Check for leftover builds, inspections and ZIP imports."
        self._running = self._available = False
        self.finished.connect(self._done)

    @Property(str, notify=changed)
    def status(self) -> str:
        return self._status

    @Property(bool, notify=changed)
    def running(self) -> bool:
        return self._running

    @Property(bool, notify=changed)
    def available(self) -> bool:
        return self._available

    @Slot(str, bool)
    def _done(self, status: str, available: bool) -> None:
        self._status, self._available, self._running = status, available, False
        self.changed.emit()

    @Slot(bool)
    def scan(self, clear: bool) -> None:
        if self._running or self.busy() or (clear and not self._available):
            return
        self._running = True
        self._status = "Clearing temporary files…" if clear else "Checking storage…"
        self.changed.emit()
        threading.Thread(target=self._work, args=(clear,), daemon=True).start()

    def _work(self, clear: bool) -> None:
        try:
            sizes = dict.fromkeys(_SCRATCH, 0)
            for path in scratch(self.cache):
                if path not in self.old or not os.path.samestat(self.old[path], path.stat()):
                    continue
                if clear:
                    shutil.rmtree(path)
                else:
                    sizes[path.parent.name] += measure(path)
            total = measure(self.cache) if not _link(self.cache) else 0
            mb = 1024**2
            self.finished.emit(
                f"Cache: {total/mb:,.1f} MB • Reclaimable: {sum(sizes.values())/mb:,.1f} MB "
                f"(ZIPs: {sizes['imports']/mb:,.1f} MB • "
                f"Builds and inspections: {(sizes['build']+sizes['inspector'])/mb:,.1f} MB)",
                bool(sum(sizes.values())),
            )
        except OSError as exc:
            self.finished.emit(f"Could not finish cache check: {exc}", False)

    @Slot("QVariantList", int)
    def drop(self, urls: list[object], page: int) -> None:
        from PySide6.QtCore import QUrl

        if self.busy():
            return
        local = (value if isinstance(value, QUrl) else QUrl(str(value)) for value in urls)
        valid = [url for url in local if url.isLocalFile()]
        if not valid:
            return
        if len(valid) != 1:
            self.routed.emit("bulk", valid)
            return
        path = Path(valid[0].toLocalFile())
        if page == 3 and path.suffix.lower() == ".apk":
            self.routed.emit("inspect", valid)
            return

        def route() -> None:
            mode = "bulk" if page == 2 else "source"
            try:
                if path.is_dir():
                    children = list(path.iterdir())
                    apks = [p for p in children if p.suffix.lower() == ".apk" and p.is_file()
                            and not p.name.startswith("._")]
                    if len(apks) > 1:
                        self.routed.emit("bulk", [QUrl.fromLocalFile(str(p)) for p in apks])
                        return
                    if not apks:
                        mode = "parent"
            except OSError:
                pass
            self.routed.emit(mode, valid)

        threading.Thread(target=route, daemon=True).start()
