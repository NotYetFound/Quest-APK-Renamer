import shlex
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from test_adb_installer import MemoryQuestRunner

from quest_renamer.domain.installation import (
    BundleInstallError,
    BundleInstallResult,
    describe_install_failure,
)
from quest_renamer.domain.models import BuildRequest, BundleDraft, DeviceSnapshot
from quest_renamer.domain.operations import CancellationToken
from quest_renamer.infrastructure.adb_installer import AdbApkInstaller
from quest_renamer.infrastructure.app_paths import AppPaths
from quest_renamer.infrastructure.local_bundles import LocalBundleInspector
from quest_renamer.presentation.app_controller import AppController, InstallOutcome
from quest_renamer.services.preflight import AutomaticPreflight


class ExtraFilesTests(unittest.TestCase):
    def test_same_relative_path_in_both_trees_and_app_data_retry(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            apk, adb = root / "game.apk", root / "adb"
            apk.write_bytes(b"apk")
            adb.touch()
            package = "com.example.game"
            for tree in ("obb", "data"):
                files = root / "Android" / tree / package / "files"
                files.mkdir(parents=True)
                (files / "level.dat").write_bytes(tree.encode())
            nested = root / "Android" / "obb" / package / "files" / "assets.obb"
            nested.write_bytes(b"content")
            (root / "install.txt").write_text("ignored")
            inspector = LocalBundleInspector()
            bundle = inspector.apply_apk_identity(inspector.inspect_folder(root), package)
            self.assertEqual(bundle.total_size, 17)
            conflict = f"/sdcard/Android/data/{package}/files/level.dat"
            runner = MemoryQuestRunner({conflict: b"save"})
            installer = AdbApkInstaller(runner=runner)  # type: ignore[arg-type]
            with patch.dict("os.environ", {"QAR_ADB": str(adb)}):
                with self.assertRaisesRegex(BundleInstallError, "protect saves") as error:
                    installer.install_bundle(bundle, "QUEST", allow_existing=True)
                self.assertTrue(error.exception.apk_installed)
                self.assertEqual(runner.remote[conflict], b"save")
                self.assertEqual(error.exception.failed_extra_files, (files / "level.dat",))
                del runner.remote[conflict]
                retry = replace(bundle, auxiliary_files=error.exception.failed_extra_files)
                installer.retry_obbs(retry, "QUEST")
                self.assertEqual(runner.remote, {
                    conflict: b"data",
                    f"/sdcard/Android/obb/{package}/files/level.dat": b"obb",
                    f"/sdcard/Android/obb/{package}/files/assets.obb": b"content",
                })
                self.assertEqual(sum("install" in cmd for cmd in runner.commands), 1)

    def test_ambiguous_app_data_and_unrelated_packages(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bundle = BundleDraft(root, root / "game.apk", package_name="com.example.game")
            other = root / "data" / "com.example.other"
            other.mkdir(parents=True)
            (other / "private.dat").touch()
            self.assertEqual(bundle.extra_files, ())
            for prefix in ("data", "Android/data"):
                (root / prefix / bundle.package_name).mkdir(parents=True)
            self.assertEqual(bundle.extra_files, ())
            for prefix in ("data", "Android/data"):
                (root / prefix / bundle.package_name / "asset.bin").touch()
            with self.assertRaisesRegex(ValueError, "Keep just one"):
                _ = bundle.extra_files

    def test_wrong_installed_version_stops_before_app_data(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            apk, adb = root / "game.apk", root / "adb"
            apk.write_bytes(b"apk")
            adb.touch()
            folder = root / "data" / "com.example.game"
            folder.mkdir(parents=True)
            (folder / "data.bin").touch()
            bundle = BundleDraft(root, apk, package_name=folder.name, version_code="48")
            runner = MemoryQuestRunner({})
            installer = AdbApkInstaller(runner=runner)  # type: ignore[arg-type]
            with (
                patch.dict("os.environ", {"QAR_ADB": str(adb)}),
                self.assertRaisesRegex(BundleInstallError, "Expected version 48"),
            ):
                installer.install_bundle(bundle, "QUEST", allow_existing=True)
            self.assertFalse(runner.remote)

    def test_wrapped_extra_only_data_keeps_device_paths_on_install_and_retry(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            apk, adb = root / "game.apk", root / "adb"
            apk.write_bytes(b"apk")
            adb.touch()
            package = "com.mr.example.game"
            data = root / "obb" / package
            (data / "levels").mkdir(parents=True)
            extra = data / "levels" / "1.dat"
            extra.write_bytes(b"level")
            inspector = LocalBundleInspector()
            bundle = inspector.apply_apk_identity(inspector.inspect_apk(apk), package)
            runner = MemoryQuestRunner({})
            installer = AdbApkInstaller(runner=runner)  # type: ignore[arg-type]
            expected = {f"/sdcard/Android/obb/{package}/levels/1.dat": b"level"}
            with patch.dict("os.environ", {"QAR_ADB": str(adb)}):
                installer.install_bundle(bundle, "QUEST", allow_existing=True)
                self.assertEqual(runner.remote, expected)
                runner.remote.clear()
                installer.retry_obbs(replace(bundle, auxiliary_files=(extra,)), "QUEST")
                self.assertEqual(runner.remote, expected)

    def test_hdog_only_game_data_is_installed_and_verified_without_obbs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            apk, adb = root / "game.apk", root / "adb"
            apk.write_bytes(b"apk")
            adb.touch()
            data = root / "com.mr.example.game"
            data.mkdir()
            names = ("footlong.base.hdog", "footlong.preorder_meta.hdog")
            for name in names:
                (data / name).write_bytes(name.encode())
            runner = MemoryQuestRunner({})
            installer = AdbApkInstaller(runner=runner)  # type: ignore[arg-type]
            with patch.dict("os.environ", {"QAR_ADB": str(adb)}):
                installer.install_bundle(
                    BundleDraft(root, apk, package_name=data.name),
                    "QUEST", allow_existing=True,
                )
            self.assertEqual(runner.remote, {
                f"/sdcard/Android/obb/{data.name}/{name}": name.encode() for name in names
            })
            self.assertTrue(any("sha256sum" in cmd for cmd in runner.commands))

    def test_capacity_check_includes_extra_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            apk = root / "game.apk"
            apk.write_bytes(b"apk")
            data = root / "com.example.game"
            data.mkdir()
            extra = data / "large.dat"
            with extra.open("wb") as handle:
                handle.truncate(16 * 1024 * 1024)
            request = BuildRequest(
                BundleDraft(root, apk, package_name=data.name),
                "com.dev.example.game",
                root.parent / "capacity-output",
            )
            free = 136 * 1024 * 1024
            result = AutomaticPreflight(tools_ready=True).check(
                request, device=DeviceSnapshot(True, serial="QUEST", free_bytes=free)
            )
            quest = next(check for check in result.checks if check.key == "quest_space")
            self.assertEqual(quest.state.value, "warning")
            self.assertGreater(result.quest_required_bytes, free)

    def test_extra_hash_failure_preserves_old_file_and_quoted_names_work(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            adb = root / "adb"
            adb.touch()
            apk = root / "game.apk"
            apk.write_bytes(b"apk")
            data = root / "com.example.game"
            data.mkdir()
            extra = data / "data 'file;$.bin"
            extra.write_bytes(b"correct")
            bundle = BundleDraft(root, apk, package_name=data.name)
            destination = f"/sdcard/Android/obb/{data.name}/{extra.name}"
            remote = {destination: b"old"}
            runner = MemoryQuestRunner(remote, corrupt_obb_during_push=True)
            original = runner.run

            def remote_shell(arguments: object, **kwargs: object) -> object:
                command = tuple(str(value) for value in arguments)  # type: ignore[union-attr]
                if "shell" in command:
                    command = tuple(
                        shlex.split(value)[0] if value.startswith("'") else value
                        for value in command
                    )
                return original(command, **kwargs)

            installer = AdbApkInstaller(runner=runner)  # type: ignore[arg-type]
            with (
                patch.dict("os.environ", {"QAR_ADB": str(adb)}),
                patch.object(runner, "run", side_effect=remote_shell),
            ):
                with self.assertRaises(BundleInstallError) as failure:
                    installer.install_bundle(bundle, "QUEST", allow_existing=True)
                self.assertEqual(failure.exception.failed_extra_files, (extra,))
                self.assertEqual(remote[destination], b"old")
                self.assertFalse(any(".qar-new-" in path for path in remote))
                runner.corrupt_obb_during_push = False
                installer.retry_obbs(bundle, "QUEST")
                self.assertEqual(remote[destination], b"correct")

    def test_discovery_scopes_files_counts_bytes_and_rejects_escapes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            apk = root / "game.apk"
            apk.write_bytes(b"apk")
            data = root / "com.example.game"
            (data / "nested").mkdir(parents=True)
            extra = data / "nested" / "data.bin"
            extra.write_bytes(b"data")
            (root / "readme.txt").write_bytes(b"not game data")
            (data / "main.obb").write_bytes(b"obb")
            bundle = BundleDraft(root, apk, package_name=data.name)
            self.assertEqual(bundle.extra_files, (extra,))
            self.assertEqual(bundle.total_size, 7)
            with self.assertRaises(ValueError):
                _ = replace(bundle, package_name="../elsewhere").extra_files
            with self.assertRaises(ValueError):
                _ = replace(bundle, auxiliary_files=(data / ".." / "readme.txt",)).extra_files
            with self.assertRaises(ValueError):
                _ = replace(bundle, auxiliary_files=(root / "readme.txt",)).extra_files
            try:
                (data / "linked").symlink_to(root, target_is_directory=True)
                (data / "link.txt").symlink_to(root / "readme.txt")
            except OSError:
                return  # Windows may require Developer Mode to create symlinks.
            self.assertEqual(bundle.extra_files, (extra,))
            with self.assertRaises(ValueError):
                _ = replace(bundle, auxiliary_files=(data / "link.txt",)).extra_files

    def test_failure_retry_cancellation_and_identical_skip(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            adb = root / "adb"
            adb.touch()
            apk = root / "game.apk"
            apk.write_bytes(b"apk")
            data = root / "com.example.game"
            data.mkdir()
            first, second = data / "a.dat", data / "b.dat"
            first.write_bytes(b"first")
            second.write_bytes(b"second")
            bundle = BundleDraft(root, apk, package_name=data.name)
            base = f"/sdcard/Android/obb/{data.name}"
            remote = {f"{base}/b.dat": b"old", f"{base}/unrelated": b"keep"}
            runner = MemoryQuestRunner(remote)
            installer = AdbApkInstaller(runner=runner)  # type: ignore[arg-type]
            original = runner.run

            def fail_second(arguments: object, **kwargs: object) -> object:
                result = original(arguments, **kwargs)
                command = tuple(str(value) for value in arguments)  # type: ignore[union-attr]
                if "push" in command and command[-2] == str(second):
                    raise RuntimeError("Cable disconnected after upload")
                return result

            with patch.dict("os.environ", {"QAR_ADB": str(adb)}):
                with (
                    patch.object(runner, "run", side_effect=fail_second),
                    self.assertRaises(BundleInstallError) as failure,
                ):
                    installer.install_bundle(bundle, "QUEST", allow_existing=True)
                self.assertTrue(failure.exception.apk_installed)
                self.assertEqual(failure.exception.failed_extra_files, (second,))
                self.assertEqual(remote[f"{base}/a.dat"], b"first")
                self.assertEqual(remote[f"{base}/b.dat"], b"old")
                self.assertFalse(any(".qar-new-" in path for path in remote))
                runner.commands.clear()
                installer.retry_obbs(replace(bundle, auxiliary_files=(second,)), "QUEST")
                self.assertFalse(any("install" in command for command in runner.commands))
                pushes = [command[-2] for command in runner.commands if "push" in command]
                self.assertEqual(pushes, [str(second)])
                self.assertEqual(remote[f"{base}/b.dat"], b"second")
                self.assertEqual(remote[f"{base}/unrelated"], b"keep")
                runner.commands.clear()
                installer.retry_obbs(bundle, "QUEST")
                self.assertFalse(any("push" in command for command in runner.commands))

                remote[f"{base}/b.dat"] = b"old"
                token = CancellationToken()

                def cancel_upload(arguments: object, **kwargs: object) -> object:
                    result = original(arguments, **kwargs)
                    if "push" in tuple(str(value) for value in arguments):  # type: ignore[union-attr]
                        token.cancel()
                    return result

                with (
                    patch.object(runner, "run", side_effect=cancel_upload),
                    self.assertRaises(BundleInstallError) as interrupted,
                ):
                    installer.retry_obbs(bundle, "QUEST", token=token)
                self.assertTrue(interrupted.exception.apk_installed)
                self.assertTrue(interrupted.exception.failed_extra_files)
                self.assertEqual(remote[f"{base}/b.dat"], b"old")
                self.assertFalse(any(".qar-new-" in path for path in remote))

    def test_controller_keeps_source_until_extra_retry_succeeds(self) -> None:
        from test_controller_guards import ControllerGuardTests

        helper = ControllerGuardTests()
        helper.setUpClass()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = helper._finished_folder(root)
            bundle = LocalBundleInspector().inspect_folder(folder)
            extra = bundle.root / bundle.package_name / "data.bin"
            extra.parent.mkdir(exist_ok=True)
            extra.write_bytes(b"data")
            controller = AppController(paths=AppPaths(data=root / "data", cache=root / "cache"))
            controller._device = DeviceSnapshot(True, serial="QUEST")
            controller._install_generation = 1
            # A previous failed game must not become the successful retry's source.
            controller._retry_full_bundle = replace(bundle, root=root / "another-game")
            with patch.object(controller, "_delete_source_after_verified_install") as delete:
                controller._apply_install_outcome(
                    1,
                    InstallOutcome(
                        bundle,
                        failure=describe_install_failure(bundle, BundleInstallError(
                            "transfer failed", failed_extra_files=(extra,), apk_installed=True,
                        )),
                    ),
                )
                delete.assert_not_called()
                self.assertTrue(controller.canRetryObbs)
                self.assertEqual(controller._retry_full_bundle, bundle)
                self.assertEqual(controller.retryFilesLabel, "Retry failed extra files")
                retry = controller._retry_bundle
                assert retry is not None
                self.assertEqual(retry.obbs, ())
                self.assertEqual(retry.extra_files, (extra,))
                controller._library_controller = None
                controller._apply_install_outcome(
                    1,
                    InstallOutcome(
                        retry,
                        result=BundleInstallResult(bundle.package_name, bundle.apk, (), True),
                    ),
                )
                delete.assert_called_once()
