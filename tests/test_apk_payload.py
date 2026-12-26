"""Game data that skips Apktool must come back identical and be reported the same way."""

import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path
from unittest.mock import patch

from quest_renamer.domain.operations import CancellationToken, OperationCancelled
from quest_renamer.infrastructure import apk_payload
from quest_renamer.infrastructure.apk_payload import split_payload
from quest_renamer.infrastructure.package_rewriter import replace_package_references

GAME = "com.example.game"
MANIFEST = f'<manifest package="{GAME}"><application/></manifest>'.encode()
FILES = {
    "AndroidManifest.xml": MANIFEST,
    "classes.dex": b"dex",
    "assets/config.json": f'{{"id":"{GAME}"}}'.encode(),
    "assets/other.json": f'{{"id":"{GAME}pad"}}'.encode(),
    "assets/código.txt": b"text" * 50,
    "assets/plugin.dex": b"more code",
    "lib/arm64-v8a/libjni.so": b"\0Java_com_example_game_Main_init\0",
    "lib/arm64-v8a/libplain.so": b"\x7fELF" + bytes(4000),
}


class ApkPayloadTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.apk = self.root / "game.apk"
        self.code = self.root / "code" / "game.apk"
        self.token = CancellationToken()
        with zipfile.ZipFile(self.apk, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("assets/", b"")
            for index, (name, data) in enumerate(FILES.items()):
                kind = zipfile.ZIP_STORED if index % 2 else zipfile.ZIP_DEFLATED
                archive.writestr(name, data, kind)

    def test_entries_return_unchanged_beside_the_rebuilt_code(self) -> None:
        payload = split_payload(self.apk, GAME, self.code, self.token)
        assert payload is not None
        with zipfile.ZipFile(self.code) as archive:
            self.assertEqual(
                set(archive.namelist()),
                {"AndroidManifest.xml", "classes.dex", "assets/plugin.dex"},
            )
            self.assertIsNone(archive.testzip())
        payload.restore(self.code, self.token)
        with zipfile.ZipFile(self.apk) as before, zipfile.ZipFile(self.code) as after:
            self.assertIsNone(after.testzip())
            self.assertEqual({name: after.read(name) for name in after.namelist()}, FILES)
            for name in payload.names:
                old, new = before.getinfo(name), after.getinfo(name)
                self.assertEqual(bool(new.flag_bits & 0x800), not name.isascii())
                self.assertEqual(
                    (old.compress_type, old.compress_size),
                    (new.compress_type, new.compress_size),
                )
        with self.assertRaisesRegex(ValueError, "already contains"):
            payload.restore(self.code, self.token)

    def test_report_matches_a_full_decode(self) -> None:
        payload = split_payload(self.apk, GAME, self.code, self.token)
        assert payload is not None
        reports = []
        for name, archive, references in (
            ("full", self.apk, None), ("split", self.code, payload.references)
        ):
            decoded = self.root / name
            with zipfile.ZipFile(archive) as stream:
                stream.extractall(decoded)
            reports.append(replace_package_references(
                decoded, GAME, "com.new.game", token=self.token, payload=references
            ))
        self.assertEqual(reports[0], reports[1])
        self.assertEqual(reports[0].jni_libraries, ("lib/arm64-v8a/libjni.so",))
        self.assertIn("assets/config.json", reports[0].preserved_files)
        with self.assertRaisesRegex(ValueError, "native code binds"):
            replace_package_references(
                self.root / "split", "com.new.game", "com.third.game", token=self.token,
                rename_java_packages=True, payload=payload.references,
            )

    def test_large_libraries_are_scanned_across_chunk_edges(self) -> None:
        with (
            patch.object(apk_payload, "MAX_SCAN_SIZE", 4),
            patch.object(apk_payload, "SCAN_CHUNK_SIZE", 7),
        ):
            payload = split_payload(self.apk, GAME, self.code, self.token)
        assert payload is not None
        self.assertEqual(payload.references.jni_libraries, ("lib/arm64-v8a/libjni.so",))
        self.assertEqual(payload.references.preserved_files, ())

    def test_unusual_or_damaged_archives_use_the_full_decode(self) -> None:
        original = self.apk.read_bytes()
        damaged = bytearray(original)
        damaged[original.index(b"\x7fELF") + 100] ^= 0xFF  # This library is stored as is.
        cases: dict[str, bytes] = {"not a zip": b"apk", "bad checksum": bytes(damaged)}
        for name, entry in (
            ("duplicate", "assets/config.json"), ("traversal", "assets/../x"),
            ("absolute", "/assets/x"), ("backslash", "assets/x"),
        ):
            self.apk.write_bytes(original)
            with warnings.catch_warnings(), zipfile.ZipFile(self.apk, "a") as archive:
                warnings.simplefilter("ignore")
                archive.writestr(entry, b"x")
            cases[name] = self.apk.read_bytes()
            if name == "backslash":
                # Windows zipfile normalizes separators on write. Patch both
                # headers without changing their lengths or the payload CRC.
                self.assertEqual(cases[name].count(b"assets/x"), 2)
                cases[name] = cases[name].replace(b"assets/x", b"assets\\x")
        self.apk.write_bytes(original)
        with zipfile.ZipFile(self.apk, "a", zipfile.ZIP_BZIP2) as archive:
            archive.writestr("assets/bz", b"x")
        cases["compression"] = self.apk.read_bytes()
        for name, data in cases.items():
            with self.subTest(name=name):
                self.apk.write_bytes(data)
                self.assertIsNone(split_payload(self.apk, GAME, self.code, self.token))
        self.apk.write_bytes(original)
        with patch.object(apk_payload, "MAX_ARCHIVE_SIZE", 10):
            self.assertIsNone(split_payload(self.apk, GAME, self.code, self.token))
        self.apk.write_bytes(original)
        self.token.cancel()
        with self.assertRaises(OperationCancelled):
            split_payload(self.apk, GAME, self.code, self.token)


if __name__ == "__main__":
    unittest.main()
