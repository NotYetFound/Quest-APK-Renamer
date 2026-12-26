import hashlib
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from quest_renamer.domain.operations import CancellationToken
from quest_renamer.infrastructure.process_runner import CommandResult
from quest_renamer.infrastructure.transfer_inventory import batch_hashes, record_transfers


class TestShell:
    calls = 0

    def run(self, args: tuple[object, ...], **kwargs: object) -> CommandResult:
        self.calls += 1
        command = str(args[-1]).replace("/sdcard", "./sdcard")
        result = subprocess.run(
            ["sh", "-c", command], cwd=self.root, text=True, timeout=5,
            capture_output=True, check=True,
        )
        return CommandResult(("sh",), result.returncode, tuple(result.stdout.splitlines()))


@unittest.skipUnless(shutil.which("sh") and shutil.which("sha256sum"), "Needs shell tools")
class TransferTests(unittest.TestCase):
    def test_batch_and_scoped_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shell = TestShell()
            shell.root = root
            package = "com.test.game"
            folder = root / "sdcard" / "Android" / "obb" / package
            folder.mkdir(parents=True)
            target = (Path("adb"), "-s", "QUEST")
            token = CancellationToken()
            digest = hashlib.sha256(b"asset").hexdigest()
            names = ["old 'asset' $(false).dat", "edited.bin", "unowned", "keep.bin"]
            for name in names:
                (folder / name).write_bytes(b"asset")
            rel = [f"obb/{package}/{name}" for name in names]
            paths = ["/sdcard/Android/" + name for name in rel]
            hashes = batch_hashes(shell, target, paths, token)
            self.assertEqual(hashes, dict.fromkeys(paths, digest))
            self.assertEqual(shell.calls, 1)

            def update(serial: str, uploaded: list[str], full: bool) -> None:
                record_transfers(
                    root / "records", shell, (Path("adb"), "-s", serial), package,
                    dict.fromkeys(rel if uploaded else rel[-1:], digest),
                    set(uploaded), full, token, lambda _: None,
                )

            update("QUEST", [rel[0], rel[1], rel[3]], True)
            (folder / names[1]).write_bytes(b"local edit")
            update("OTHER", [], True)
            update("QUEST", [], False)
            self.assertTrue((folder / names[0]).exists())
            update("QUEST", [], True)
            self.assertEqual({p.name for p in folder.iterdir()}, set(names[1:]))
