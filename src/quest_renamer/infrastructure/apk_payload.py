"""Keep an APK's game data out of Apktool, which would only unpack and repack it.

``assets/`` and ``lib/`` are usually almost the whole APK, and an ordinary rename
never edits them. They are checked here, left out of the APK that Apktool decodes,
and then added to the rebuilt APK as the same compressed bytes.
"""

from __future__ import annotations

import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path

from quest_renamer.domain.operations import CancellationToken, OperationCancelled
from quest_renamer.infrastructure.reference_scanner import (
    MAX_SCAN_SIZE,
    SCAN_CHUNK_SIZE,
    PackagePatterns,
    is_technical_file,
    jni_export_prefix,
)

PAYLOAD_ROOTS = ("assets/", "lib/")
# ZIP64 records, which Android does not accept, begin at 2 GiB.
MAX_ARCHIVE_SIZE = 1900 * 1024 * 1024
_COPY_CHUNK_SIZE = 8 * 1024 * 1024
_LOCAL_HEADER_SIZE = 30
_ENCRYPTED = 0x1
_UTF8_NAME = 0x800


@dataclass(frozen=True, slots=True)
class PayloadReferences:
    """The same facts a scan of the decoded game data would have reported."""

    preserved_files: tuple[str, ...] = ()
    jni_libraries: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ApkPayload:
    apk: Path
    names: frozenset[str]
    references: PayloadReferences

    def restore(self, rebuilt: Path, token: CancellationToken) -> None:
        """Add the untouched game data to the APK that Apktool rebuilt."""
        try:
            with zipfile.ZipFile(self.apk) as source:
                entries = [item for item in source.infolist() if item.filename in self.names]
                with zipfile.ZipFile(rebuilt, "a") as target:
                    expected = len(target.infolist()) + len(entries)
                    if self.names.intersection(target.namelist()):
                        raise ValueError("The rebuilt APK already contains game data.")
                    _copy_entries(source, entries, target, token)
            with zipfile.ZipFile(rebuilt) as finished:
                found = {item.filename: item for item in finished.infolist()}
                if len(finished.infolist()) != expected or any(
                    (found[item.filename].CRC, found[item.filename].file_size)
                    != (item.CRC, item.file_size)
                    for item in entries
                ):
                    raise ValueError("The game data in the rebuilt APK is incomplete.")
        except zipfile.BadZipFile as exc:
            raise ValueError(f"The game data could not be added to the APK: {exc}") from exc


def split_payload(
    apk: Path, package: str, remainder: Path, token: CancellationToken
) -> ApkPayload | None:
    """Write ``apk`` without its game data to ``remainder``.

    Returns ``None`` when the archive is unusual in any way or its contents fail
    their checksums. The caller then gives Apktool the complete APK as before.
    """
    try:
        if apk.stat().st_size > MAX_ARCHIVE_SIZE:
            return None
        with zipfile.ZipFile(apk) as source:
            entries = source.infolist()
            if not _is_ordinary(entries):
                return None
            payload = [item for item in entries if _is_payload(item.filename)]
            if not payload:
                return None
            references = _scan(source, payload, package, token)
            names = frozenset(item.filename for item in payload)
            remainder.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(remainder, "w") as target:
                _copy_entries(
                    source,
                    [
                        item for item in entries
                        if item.filename not in names and not item.is_dir()
                    ],
                    target,
                    token,
                )
    except OperationCancelled:  # A RuntimeError, but never a reason to carry on.
        raise
    except (OSError, ValueError, EOFError, NotImplementedError, RuntimeError,
            zipfile.BadZipFile, zlib.error):
        return None
    return ApkPayload(apk, names, references)


def _is_payload(name: str) -> bool:
    # Apktool can turn code inside these folders into smali, which a rename does edit.
    return (
        name.startswith(PAYLOAD_ROOTS)
        and not name.endswith("/")
        and not name.lower().endswith(".dex")
        and not is_technical_file(name)
    )


def _is_ordinary(entries: list[zipfile.ZipInfo]) -> bool:
    if len({item.filename for item in entries}) != len(entries):
        return False
    return all(
        item.orig_filename == item.filename
        and (item.filename.isascii() or item.flag_bits & _UTF8_NAME)
        and "\\" not in item.filename
        and not {"", ".", ".."}.intersection(item.filename.removesuffix("/").split("/"))
        and not item.flag_bits & _ENCRYPTED
        and item.compress_type in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
        for item in entries
    )


def _scan(
    source: zipfile.ZipFile,
    entries: list[zipfile.ZipInfo],
    package: str,
    token: CancellationToken,
) -> PayloadReferences:
    """Read every entry once, which checks its CRC, and look for the package ID."""
    patterns = PackagePatterns.for_package(package)
    jni = (jni_export_prefix(package), package.replace(".", "/").encode("utf-8") + b"/")
    overlap = max(map(len, jni)) - 1
    preserved: list[str] = []
    libraries: list[str] = []
    for item in entries:
        token.raise_if_cancelled()
        name = item.filename
        library = name.startswith("lib/") and name.lower().endswith(".so")
        binds = False
        with source.open(item) as handle:
            if item.file_size <= MAX_SCAN_SIZE:
                data = handle.read()
                binds = library and any(pattern in data for pattern in jni)
                if any(patterns.count(data)):
                    preserved.append(name)
            else:
                carry = b""
                while chunk := handle.read(SCAN_CHUNK_SIZE):
                    token.raise_if_cancelled()
                    if library and not binds:
                        window = carry + chunk
                        binds = any(pattern in window for pattern in jni)
                        carry = window[-overlap:]
        if binds:
            libraries.append(name)
    return PayloadReferences(tuple(sorted(preserved)), tuple(sorted(libraries)))


def _copy_entries(
    source: zipfile.ZipFile,
    entries: list[zipfile.ZipInfo],
    target: zipfile.ZipFile,
    token: CancellationToken,
) -> None:
    """Copy entries as stored bytes, so nothing is recompressed.

    ``zipfile`` has no public call for this. The entry is registered the same way
    ``ZipFile`` registers its own, and callers check the finished archive.
    """
    reader, writer = source.fp, target.fp
    if reader is None or writer is None:
        raise ValueError("The APK archive is closed.")
    for item in entries:
        token.raise_if_cancelled()
        reader.seek(item.header_offset)
        header = reader.read(_LOCAL_HEADER_SIZE)
        if len(header) != _LOCAL_HEADER_SIZE or header[:4] != b"PK\x03\x04":
            raise ValueError(f"Damaged APK entry: {item.filename}")
        name_and_extra = int.from_bytes(header[26:28], "little") + int.from_bytes(
            header[28:30], "little"
        )
        reader.seek(name_and_extra, 1)
        copy = zipfile.ZipInfo(item.filename, item.date_time)
        copy.compress_type = item.compress_type
        # Without this flag some Python versions write accented names as CP437,
        # which leaves an APK that Java and Android cannot open.
        copy.flag_bits = item.flag_bits & _UTF8_NAME
        copy.external_attr = item.external_attr
        copy.CRC = item.CRC
        copy.compress_size = item.compress_size
        copy.file_size = item.file_size
        writer.seek(target.start_dir)
        copy.header_offset = writer.tell()
        writer.write(copy.FileHeader(False))
        remaining = item.compress_size
        while remaining:
            token.raise_if_cancelled()
            chunk = reader.read(min(remaining, _COPY_CHUNK_SIZE))
            if not chunk:
                raise ValueError(f"Damaged APK entry: {item.filename}")
            writer.write(chunk)
            remaining -= len(chunk)
        target.start_dir = writer.tell()
        target.filelist.append(copy)
        target.NameToInfo[copy.filename] = copy
    # Assigning a comment is the public way to have the directory written on close.
    target.comment = target.comment
