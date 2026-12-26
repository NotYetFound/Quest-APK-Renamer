import tempfile
import unittest
import zipfile
from pathlib import Path

from quest_renamer.domain.operations import CancellationToken, OperationCancelled
from quest_renamer.infrastructure.local_bundles import (
    BundleSelectionError,
    LocalBundleInspector,
)


class LocalBundleTests(unittest.TestCase):
    def test_mac_zip_uses_cache_ignores_metadata_and_cleans_up_on_cancel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "game.zip"
            cache = Path(tmp) / "cache"
            with zipfile.ZipFile(archive, "w") as z:
                z.writestr("__MACOSX/Game/._Game.apk", b"metadata")
                z.writestr(".DS_Store", b"metadata")
                z.writestr("README.txt", b"how to play")
                z.writestr("Game\\", b"")
                z.writestr("Game/Game.apk", b"a" * 2_000_000)
                z.writestr("Game/._Game.apk", b"metadata")
            inspector = LocalBundleInspector(cache)
            token = CancellationToken()
            with self.assertRaises(OperationCancelled):
                inspector.inspect_apk(
                    archive, token=token, progress=lambda *_: token.cancel()
                )
            self.assertEqual(list(cache.iterdir()), [])
            bundle = inspector.inspect_apk(archive)
            self.assertTrue(bundle.root.is_relative_to(cache.resolve()))
            (bundle.root / "._Game.apk").touch()
            self.assertEqual(inspector.inspect_folder(bundle.root).apk.name, "Game.apk")
            bundle.workspace.cleanup()

    def test_zip_rejects_escapes_duplicate_targets_and_multiple_apks(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary) / "source.zip"
            for bad in ("../outside", "/absolute", r"C:\file", "second.apk", "GAME.APK"):
                with self.subTest(entry=bad):
                    with zipfile.ZipFile(archive, "w") as z:
                        z.writestr("game.apk", b"apk")
                        z.writestr(bad, b"bad")
                    with self.assertRaises(ValueError):
                        LocalBundleInspector().inspect_apk(archive)

    def test_wrapped_data_with_and_without_manifest(self) -> None:
        inspector = LocalBundleInspector()
        package = "com.example.game"
        for wrapper in ("obb", "Android/obb", "ANDROID/OBB"):
            with self.subTest(wrapper=wrapper), tempfile.TemporaryDirectory() as temp:
                root = Path(temp).resolve()
                apk = root / "game.apk"
                apk.touch()
                data = root / wrapper / package
                data.mkdir(parents=True)
                asset = data / "Level 1.OBB"
                asset.touch()
                other = data.parent / "com.other.app"
                other.mkdir()
                (other / "unrelated.obb").touch()
                initial = inspector.inspect_folder(root)
                analyzed = inspector.apply_apk_identity(initial, package)
                self.assertEqual(analyzed.obbs, (asset,))
                (root / "release.manifest").write_text(
                    f"Game Name;Package Name\nGame;{package}\n"
                )
                self.assertEqual(inspector.inspect_apk(apk).obbs, (asset,))
                with self.assertRaisesRegex(BundleSelectionError, "do not match"):
                    inspector.apply_apk_identity(inspector.inspect_apk(apk), "com.other.app")
                (data / "main.1.com.other.game.obb").touch()
                with self.assertRaisesRegex(BundleSelectionError, "mismatched"):
                    inspector.inspect_folder(root)

    def test_multiple_data_roots_report_both_paths_without_moving_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "game.apk").touch()
            package = "com.example.game"
            folders = (root / package, root / "obb" / package)
            for folder in folders:
                folder.mkdir(parents=True)
                (folder / "level.dat").touch()
            inspector = LocalBundleInspector()
            with self.assertRaisesRegex(BundleSelectionError, "Multiple game data") as error:
                inspector.apply_apk_identity(inspector.inspect_folder(root), package)
            for folder in folders:
                self.assertIn(str(folder.relative_to(root)), str(error.exception))
                self.assertTrue((folder / "level.dat").exists())

    def test_obb_parent_alias_is_not_a_changed_file_link(self) -> None:
        from quest_renamer.domain.models import BundleDraft

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            game = root / "game"
            game.mkdir()
            alias = root / "alias"
            try:
                alias.symlink_to(game, target_is_directory=True)
            except OSError:
                self.skipTest("Symlinks unavailable")
            obb = alias / "main.1.com.example.game.obb"
            obb.touch()
            bundle = BundleDraft(alias, alias / "game.apk", (obb,))
            bundle.check_obb_links()
            other = root / "other.obb"
            other.touch()
            obb.unlink()
            obb.symlink_to(other)
            with self.assertRaisesRegex(ValueError, "OBB link changed"):
                bundle.check_obb_links()

    def test_linked_obb_keeps_logical_name_and_rejects_retarget(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "game"
            root.mkdir()
            apk = root / "game.apk"
            apk.touch()
            original = root.parent / "external.obb"
            original.write_bytes(b"original")
            link = root / "main.1.com.example.game.obb"
            try:
                link.symlink_to(original)
            except OSError:
                self.skipTest("Symlinks unavailable")
            inspector = LocalBundleInspector()
            bundle = inspector.apply_apk_identity(
                inspector.inspect_apk(apk), "com.example.game"
            )
            self.assertEqual(bundle.obbs, (link,))
            bundle.check_obb_links()
            link.unlink()
            link.symlink_to(root.parent / "other.obb")
            # The name only proves ownership once the APK's app ID is known.
            unread = inspector.inspect_apk(apk)
            with self.assertRaises(BundleSelectionError):
                inspector.apply_apk_identity(unread, "com.example.game")
            link.resolve().touch()
            with self.assertRaises(ValueError):
                bundle.check_obb_links()
            self.assertEqual(original.read_bytes(), b"original")

    def test_external_obb_only_through_explicit_link(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "game"
            root.mkdir()
            apk = root / "game.apk"
            apk.touch()
            external = root.parent / "obb" / "com.example.game"
            external.mkdir(parents=True)
            (external / "main.1.com.example.game.obb").touch()
            (external / "notes.txt").touch()
            inspector = LocalBundleInspector()
            for linked in (False, True):
                if linked:
                    try:
                        (root / "obb").symlink_to(external.parent, target_is_directory=True)
                    except OSError:
                        self.skipTest("Symlinks unavailable")
                result = inspector.apply_apk_identity(inspector.inspect_apk(apk), external.name)
                self.assertEqual(len(result.obbs), int(linked))
                self.assertEqual(result.extra_files, ())
                result.check_obb_links()

    def test_package_folder_accepts_spaced_puzzle_names(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "game.apk").write_bytes(b"apk")
            data = root / "com.example.game"
            data.mkdir()
            names = (
                "1932 Certo camera_Motif.obb", "99 Domes Mosque_Motif.obb",
                "A lively Christmas on Fell Street_Motif.obb",
                "Ambrose Dudley's Tomb_Motif.obb",
                "TheHaus Room #106 by Gogoplata_Motif.obb",
                "Wooden & Ivory Geisha_Motif.obb",
            )
            for name in names:
                (data / name).write_bytes(b"puzzle")
            (root / "release.manifest").write_text(
                "Game Name;Package Name;Version Code\nPuzzles;com.example.game;906\n"
            )
            inspector = LocalBundleInspector()
            bundle = inspector.inspect_folder(root)
            analyzed = inspector.apply_apk_identity(bundle, "com.example.game")
            self.assertEqual({path.name for path in analyzed.obbs}, set(names))

    def test_analysis_refuses_to_silently_drop_previously_discovered_obbs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "game.apk").write_bytes(b"apk")
            obb = root / "main.2.com.other.game.obb"
            obb.write_bytes(b"obb")
            inspector = LocalBundleInspector()
            initial = inspector.inspect_folder(root)
            self.assertEqual(initial.obbs, (obb.resolve(),))
            with self.assertRaisesRegex(BundleSelectionError, "do not match"):
                inspector.apply_apk_identity(initial, "com.example.game")
            self.assertEqual(obb.read_bytes(), b"obb")

    def test_folder_bundle_is_discovered_without_modifying_it(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            apk = root / "game.apk"
            apk.write_bytes(b"apk")
            obb_dir = root / "com.studio.game"
            obb_dir.mkdir()
            obb = obb_dir / "main.42.com.studio.game.obb"
            obb.write_bytes(b"obb")
            manifest = root / "release.manifest"
            manifest.write_text(
                "#VRPRELEASEMANIFEST 1.0\n"
                "Game Name;Release Name;Package Name;Version Code;Last Updated;"
                "Size (MB);Downloads;Rating;Rating Count\n"
                "Example Game;Example;com.studio.game;42;;;0;0;0\n",
                encoding="utf-8",
            )

            bundle = LocalBundleInspector().inspect_folder(root)

            self.assertEqual(bundle.apk, apk.resolve())
            self.assertEqual(bundle.obbs, (obb.resolve(),))
            self.assertEqual(bundle.package_name, "com.studio.game")
            self.assertEqual(bundle.version_code, "42")
            self.assertEqual(bundle.game_name, "Example Game")

    def test_ambiguous_folder_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "one.apk").touch()
            (root / "two.apk").touch()

            with self.assertRaisesRegex(BundleSelectionError, "multiple APKs"):
                LocalBundleInspector().inspect_folder(root)

    def test_exact_apk_selection_works_in_a_folder_with_multiple_apks(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selected = root / "selected.apk"
            selected.write_bytes(b"selected")
            (root / "other.apk").write_bytes(b"other")

            bundle = LocalBundleInspector().inspect_apk(selected)

            self.assertEqual(bundle.apk, selected.resolve())

    def test_exact_apk_in_mixed_folder_does_not_claim_neighboring_obbs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selected = root / "selected.apk"
            selected.write_bytes(b"selected")
            (root / "other.apk").write_bytes(b"other")
            obb_dir = root / "com.other.game"
            obb_dir.mkdir()
            (obb_dir / "main.5.com.other.game.obb").write_bytes(b"other")

            bundle = LocalBundleInspector().inspect_apk(selected)

            self.assertEqual(bundle.obbs, ())

    def test_analyzed_apk_claims_only_matching_obbs_from_a_mixed_folder(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selected = root / "selected.apk"
            selected.write_bytes(b"selected")
            (root / "other.apk").write_bytes(b"other")
            wanted = root / "com.example.game"
            unrelated = root / "com.other.game"
            wanted.mkdir()
            unrelated.mkdir()
            expected = wanted / "patch.pakchunk0-Android_ASTC.com.example.game.obb"
            expected.write_bytes(b"wanted")
            (unrelated / "main.5.com.other.game.obb").write_bytes(b"other")

            inspector = LocalBundleInspector()
            initial = inspector.inspect_apk(selected)
            analyzed = inspector.apply_apk_identity(initial, "com.example.game")

            self.assertEqual(initial.obbs, ())
            self.assertEqual(analyzed.obbs, (expected.resolve(),))
            self.assertEqual(analyzed.package_name, "com.example.game")

    def test_analyzed_package_folder_rejects_mismatched_obb_names(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selected = root / "game.apk"
            selected.write_bytes(b"selected")
            expected = root / "com.example.game"
            expected.mkdir()
            (expected / "main.5.com.other.game.obb").write_bytes(b"other")

            inspector = LocalBundleInspector()
            initial = inspector.inspect_apk(selected)

            with self.assertRaisesRegex(BundleSelectionError, "mismatched"):
                inspector.apply_apk_identity(initial, "com.example.game")

    def test_empty_manifest_package_folder_does_not_trigger_broad_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            apk = root / "game.apk"
            apk.write_bytes(b"apk")
            (root / "com.example.game").mkdir()
            unrelated = root / "com.other.game"
            unrelated.mkdir()
            (unrelated / "main.5.com.other.game.obb").write_bytes(b"other")
            (root / "release.manifest").write_text(
                "Game Name;Package Name;Version Code\n"
                "Example;com.example.game;42\n",
                encoding="utf-8",
            )

            bundle = LocalBundleInspector().inspect_folder(root)

            self.assertEqual(bundle.obbs, ())

    def test_folder_with_multiple_obb_packages_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "game.apk").write_bytes(b"apk")
            for package in ("com.example.one", "com.example.two"):
                directory = root / package
                directory.mkdir()
                (directory / f"main.1.{package}.obb").write_bytes(package.encode())

            with self.assertRaisesRegex(BundleSelectionError, "multiple packages"):
                LocalBundleInspector().inspect_folder(root)

    def test_safe_asset_obb_in_selected_game_folder_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "game.apk").write_bytes(b"apk")
            asset = root / "first.obb"
            asset.write_bytes(b"data")

            bundle = LocalBundleInspector().inspect_folder(root)

            self.assertEqual(bundle.obbs, (asset.resolve(),))

    def test_unsafe_asset_obb_name_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "game.apk").write_bytes(b"apk")
            (root / "bad;asset.obb").write_bytes(b"data")

            with self.assertRaisesRegex(BundleSelectionError, "unsupported names"):
                LocalBundleInspector().inspect_folder(root)

    def test_tagless_patch_obb_in_package_folder_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "com.Cyborn.Hubris.apk").write_bytes(b"apk")
            obb_dir = root / "com.Cyborn.Hubris"
            obb_dir.mkdir()
            names = ("main.36988.com.Cyborn.Hubris.obb", "patch.com.Cyborn.Hubris.obb")
            for name in names:
                (obb_dir / name).write_bytes(name.encode())
            (root / "release.manifest").write_text(
                "Game Name;Package Name;Version Code\nHubris;com.Cyborn.Hubris;36988\n",
                encoding="utf-8",
            )

            bundle = LocalBundleInspector().inspect_folder(root)

            self.assertEqual([path.name for path in bundle.obbs], list(names))

    def test_unreal_pakchunk_obb_names_are_discovered(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "game.apk").write_bytes(b"apk")
            package = "com.Sanzaru.Wrath2"
            obb_dir = root / package
            obb_dir.mkdir()
            names = (
                f"main.5513.{package}.obb",
                f"patch.0.{package}.obb",
                f"patch.pakchunk0-Android_ASTC.{package}.obb",
                f"patch.pakchunk27_s1optional-Android_ASTC.{package}.obb",
            )
            for name in names:
                (obb_dir / name).write_bytes(name.encode())
            (root / "release.manifest").write_text(
                "Game Name;Package Name;Version Code\n"
                f"Asgard's Wrath 2;{package};5513\n",
                encoding="utf-8",
            )

            bundle = LocalBundleInspector().inspect_folder(root)

            self.assertEqual([path.name for path in bundle.obbs], sorted(names))


if __name__ == "__main__":
    unittest.main()
