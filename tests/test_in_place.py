"""Renaming in place moves the only copy of a game's files, so it must never lose one."""

import os
import shutil
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication
from test_build_engine import SimulatedToolRunner

from quest_renamer.domain.build import BuildError
from quest_renamer.domain.models import BuildRequest, BundleDraft
from quest_renamer.domain.operations import OperationCancelled
from quest_renamer.infrastructure import apk_build_engine
from quest_renamer.infrastructure.apk_build_engine import StagedApkBuildEngine
from quest_renamer.infrastructure.app_paths import AppPaths
from quest_renamer.infrastructure.build_recovery import (
    read_build_recovery,
    restore_interrupted_moves,
    write_build_recovery,
)
from quest_renamer.infrastructure.in_place import movable_files
from quest_renamer.infrastructure.toolchain import Toolchain
from quest_renamer.presentation.app_controller import AppController
from quest_renamer.services import preflight as preflight_module
from quest_renamer.services.preflight import AutomaticPreflight

GAME = "com.example.game"
TARGET = "com.dev.example.game"


class PowerCut(BaseException):
    """Stops the engine with none of its cleanup, as a crash would."""


class InPlaceTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.paths = AppPaths(data=self.root / "data", cache=self.root / "cache")
        self.paths.data.mkdir()
        self.record = self.paths.build_recovery_file
        self.source = self.root / "library" / "My Game"
        (self.source / GAME / "levels").mkdir(parents=True)
        self.files = {
            Path("game.apk"): b"original apk",
            Path(GAME, f"main.42.{GAME}.obb"): b"main obb",
            Path(GAME, f"patch.42.{GAME}.obb"): b"patch obb",
            Path(GAME, "levels", "one.hdog"): b"level",
        }
        for path, data in self.files.items():
            (self.source / path).write_bytes(data)
        self.trash = self.root / "trash"
        tools = []
        for name in ("java", "keytool", "apktool.jar", "signer.jar"):
            (self.root / name).touch()
            tools.append(self.root / name)
        self.engine = StagedApkBuildEngine(
            Toolchain(*tools), signing_root=self.paths.data / "signing",
            cache_root=self.paths.cache, runner=SimulatedToolRunner(),  # type: ignore[arg-type]
            recovery_record=self.record,
            move_to_trash=lambda path: shutil.move(path, self.trash),
        )
        folder = self.source / GAME
        self.request = BuildRequest(
            BundleDraft(
                self.source, self.source / "game.apk",
                (folder / f"main.42.{GAME}.obb", folder / f"patch.42.{GAME}.obb"),
                package_name=GAME, version_code="42",
            ),
            TARGET, self.source, replace_source=True,
        )

    def _assert_original_is_complete(self) -> None:
        found = {
            path.relative_to(self.source): path.read_bytes()
            for path in self.source.rglob("*") if path.is_file()
        }
        self.assertEqual(found, self.files)

    def _crash(self, *, during: str) -> Path:
        """Stop the build part-way and skip every in-process undo."""
        real_replace = os.replace

        def interrupted(old: Path, new: Path) -> None:
            if during == "swap" and Path(new) == self.source:
                raise PowerCut
            real_replace(old, new)
            if during == "moves" and Path(new).suffix == ".obb":
                raise PowerCut

        with (
            patch.object(apk_build_engine.os, "replace", interrupted),
            patch.object(apk_build_engine, "restore_moved_files", side_effect=PowerCut),
            self.assertRaises(PowerCut),
        ):
            self.engine.build(self.request)
        (staging,) = self.source.parent.glob(".*staging-*")
        return staging

    def test_game_files_are_moved_and_only_leftovers_reach_trash(self) -> None:
        inodes = {path.stat().st_ino for path in (self.source / GAME).rglob("*.*")
                  if path.is_file()}
        real_copy = apk_build_engine.copy_file
        with patch.object(apk_build_engine, "copy_file", wraps=real_copy) as copy:
            result = self.engine.build(self.request)
        self.assertEqual([call.args[1].suffix for call in copy.call_args_list], [".apk"])
        folder = self.source / TARGET
        self.assertEqual((folder / f"main.42.{TARGET}.obb").read_bytes(), b"main obb")
        self.assertEqual((folder / f"patch.42.{TARGET}.obb").read_bytes(), b"patch obb")
        self.assertEqual((folder / "levels" / "one.hdog").read_bytes(), b"level")
        self.assertEqual(
            inodes, {path.stat().st_ino for path in folder.rglob("*") if path.is_file()}
        )
        self.assertEqual([path.name for path in result.obbs],
                         [f"main.42.{TARGET}.obb", f"patch.42.{TARGET}.obb"])
        self.assertEqual(
            [path.name for path in self.trash.rglob("*") if path.is_file()], ["game.apk"]
        )
        self.assertIsNone(read_build_recovery(self.record))
        self.assertFalse(self.record.exists())

    def test_failures_after_moving_put_every_file_back(self) -> None:
        def cancel(*_args: object, **_kwargs: object) -> None:
            raise OperationCancelled("stop")

        real_replace = os.replace

        def fail_second_obb(old: Path, new: Path) -> None:
            if ".staging-" in str(new) and Path(new).name.startswith("patch."):
                raise OSError("file is locked")
            real_replace(old, new)

        def fail_swap(old: Path, new: Path) -> None:
            if ".staging-" in Path(old).name:
                raise OSError("swap failed")
            real_replace(old, new)

        cases = (
            ("write_release_manifest", OSError("disk full"), "disk full"),
            ("write_build_report", cancel, "cancelled safely"),
            ("os.replace", fail_second_obb, "file is locked"),
            ("os.replace", fail_swap, "restored unchanged"),
        )
        for name, effect, message in cases:
            with (
                self.subTest(message=message),
                patch(f"{apk_build_engine.__name__}.{name}", side_effect=effect),
                self.assertRaisesRegex(BuildError, message),
            ):
                self.engine.build(self.request)
            self._assert_original_is_complete()
            recovery = read_build_recovery(self.record)
            self.assertTrue(recovery is None or not recovery.moves)

    def test_startup_undoes_a_crash_before_offering_cleanup(self) -> None:
        for during in ("moves", "swap"):
            with self.subTest(during=during):
                staging = self._crash(during=during)
                self.assertTrue(any(path.suffix == ".obb" for path in staging.rglob("*")))
                controller = AppController(paths=self.paths)
                self._assert_original_is_complete()
                self.assertIn("My Game", controller.notice)
                self.assertIn("undone", controller.notice)
                self.assertEqual(controller.partialOutputFolder, str(staging))
                controller.keepPartialBuild()
                self._assert_original_is_complete()
                shutil.rmtree(staging)

    def test_startup_reports_old_files_left_by_a_crash_after_the_swap(self) -> None:
        self.engine.move_to_trash = None
        with (
            patch.object(apk_build_engine, "restore_moved_files", side_effect=PowerCut),
            patch.object(
                apk_build_engine, "_unique_recovery_path",
                side_effect=(self.source.parent / "My Game — Source Backup", PowerCut),
            ),
            self.assertRaises(PowerCut),
        ):
            self.engine.build(self.request)
        backup = self.source.parent / "My Game — Source Backup"
        self.assertTrue((backup / "game.apk").is_file())
        controller = AppController(paths=self.paths)
        self.assertIn(str(backup), controller.notice)
        self.assertEqual(controller.partialOutputFolder, "")
        self.assertTrue((self.source / TARGET / f"main.42.{TARGET}.obb").is_file())
        self.assertTrue((backup / "game.apk").is_file())
        self.assertNotIn(str(backup), AppController(paths=self.paths).notice)

    def test_recreated_original_keeps_recovery_and_staged_copy(self) -> None:
        staging = self._crash(during="moves")
        recovery = read_build_recovery(self.record)
        assert recovery
        original, moved = next(pair for pair in recovery.moves if pair[1].exists())
        data = moved.read_bytes()
        original.touch()
        folders, problems = restore_interrupted_moves(self.record)
        self.assertFalse(folders)
        self.assertIn(str(original), problems[0])
        self.assertEqual(read_build_recovery(self.record), recovery)
        self.assertEqual(original.read_bytes(), b"")
        self.assertEqual(moved.read_bytes(), data)
        original.rename(staging / "conflicting-copy")
        self.assertEqual(restore_interrupted_moves(self.record), ((self.source,), ()))
        self._assert_original_is_complete()

    def test_partial_cleanup_never_deletes_files_it_cannot_move_back(self) -> None:
        application = QCoreApplication.instance() or QCoreApplication([])
        staging = self._crash(during="moves")
        module = "quest_renamer.infrastructure.build_recovery.os.replace"
        with patch(module, side_effect=OSError("drive is read-only")):
            controller = AppController(paths=self.paths)
            self.assertEqual(controller.noticeTone, "error")
            controller.discardPartialBuild()
            deadline = time.monotonic() + 3
            while "could not be removed" not in controller.notice:
                application.processEvents()
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.005)
            controller.keepPartialBuild()
        self.assertTrue(any(path.suffix == ".obb" for path in staging.rglob("*")))
        recovery = read_build_recovery(self.record)
        assert recovery is not None
        self.assertTrue(recovery.moves)
        self.assertEqual(restore_interrupted_moves(self.record), ((self.source,), ()))
        self._assert_original_is_complete()

    def test_record_survives_an_unplugged_drive_and_rejects_outside_paths(self) -> None:
        self._crash(during="moves")
        library = self.source.parent
        unplugged = self.root / "unplugged"
        library.rename(unplugged)
        library.mkdir()  # An empty mount point is left behind.
        self.assertEqual(restore_interrupted_moves(self.record), ((), ()))
        self.assertTrue(self.record.is_file())
        library.rmdir()
        unplugged.rename(library)
        self.assertEqual(restore_interrupted_moves(self.record), ((self.source,), ()))
        self._assert_original_is_complete()

        recovery = read_build_recovery(self.record)
        assert recovery is not None
        outside = self.root / "outside"
        for move in (
            (outside, recovery.staging / "a"), (self.source / "a", outside),
            (self.source / ".." / "a", recovery.staging / "a"),
        ):
            write_build_recovery(
                self.record, staging=recovery.staging, source=self.source,
                output=self.source, moves=(move,),
            )
            self.assertIsNone(read_build_recovery(self.record))
            self.record.unlink()

    def test_obbs_a_game_fix_can_edit_and_outside_files_are_copied(self) -> None:
        self.assertEqual(len(movable_files(self.request)), 3)
        separate = replace(self.request, replace_source=False)
        self.assertEqual(movable_files(separate), frozenset())
        with patch("quest_renamer.infrastructure.in_place.fixes_for", return_value=(object(),)):
            self.assertEqual(
                [path.name for path in movable_files(self.request)], ["one.hdog"]
            )
        outside = self.root / "elsewhere.obb"
        outside.write_bytes(b"obb")
        moved = movable_files(
            replace(self.request, source=replace(self.request.source, obbs=(outside,)))
        )
        self.assertNotIn(outside, moved)

    def test_only_copied_files_count_towards_free_space(self) -> None:
        huge = 10 * preflight_module.GIB
        with (self.source / GAME / f"main.42.{GAME}.obb").open("r+b") as handle:
            handle.truncate(huge)
        usage = shutil.disk_usage(self.root)._replace(free=2 * preflight_module.GIB)
        with patch.object(preflight_module.shutil, "disk_usage", return_value=usage):
            service = AutomaticPreflight(tools_ready=True)
            in_place = service.check(self.request)
            self.assertTrue(in_place.ready)
            self.assertNotIn("will not be changed", in_place.summary)
            separate = replace(
                self.request, replace_source=False, output_root=self.root / "copy"
            )
            self.assertIn("free working space", service.check(separate).summary)


if __name__ == "__main__":
    unittest.main()
