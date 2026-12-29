"""Offline smoke test using only the two pinned JARs and an original test manifest."""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

from quest_renamer.domain.installation import BundleInstallError
from quest_renamer.domain.library import GameProfile
from quest_renamer.domain.models import BuildRequest, BundleDraft
from quest_renamer.domain.operations import CancellationToken
from quest_renamer.infrastructure.apk_analyzer import ApktoolAnalyzer
from quest_renamer.infrastructure.apk_build_engine import StagedApkBuildEngine
from quest_renamer.infrastructure.apk_verification import InstallGuard
from quest_renamer.infrastructure.app_paths import platform_app_paths
from quest_renamer.infrastructure.signing_identity import SigningIdentityStore
from quest_renamer.infrastructure.toolchain import resolve_toolchain


class RealPipelineTests(unittest.TestCase):
    def test_rebuild_and_verify(self) -> None:
        tools = resolve_toolchain(
            resource_root=Path(__file__).resolve().parents[1] / "src" / "quest_renamer",
            executable=Path(os.sys.executable),
            data_root=Path(os.getenv("QAPKR_TEST_RUNTIME") or platform_app_paths().data),
        )
        if not tools.build_ready or not shutil.which("java"):
            if os.getenv("QAPKR_TEST_RUNTIME"):
                self.fail("Missing required CI signing tools")
            self.skipTest("Install the pinned QAPKR build tools for the offline APK test")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "José test"
            root.mkdir()
            # Only the build under test should face the accented path. aapt2.exe can't.
            plain = Path(temp) / "fixture"
            plain.mkdir()
            project = plain / "source"
            project.mkdir()
            values = project / "res" / "values"
            values.mkdir(parents=True)
            (values / "strings.xml").write_text(
                '<resources><string name="title">Fixture</string></resources>'
            )
            library = project / "lib" / "arm64-v8a" / "libgame.so"
            library.parent.mkdir(parents=True)
            library.write_bytes(b"\x7fELF" + b"org.example.fixture\0" * 500)
            (project / "assets").mkdir()
            (project / "assets" / "données.bin").write_bytes(bytes(range(256)) * 40)
            (project / "AndroidManifest.xml").write_text(
                '<manifest xmlns:android="http://schemas.android.com/apk/res/android" '
                'package="org.example.fixture" android:versionCode="42">'
                '<uses-sdk android:minSdkVersion="24" android:targetSdkVersion="33"/>'
                '<application android:hasCode="false" android:label="@string/title"/>'
                '</manifest>'
            )
            (project / "apktool.yml").write_text(
                "version: 3.0.3\napkFileName: fixture.apk\n"
                "sdkInfo:\n  minSdkVersion: 24\n  targetSdkVersion: 33\n"
                "versionInfo:\n  versionCode: 42\n  versionName: 1\n"
                "usesFramework:\n  ids:\n  - 1\ndoNotCompress:\n  - arsc\n"
            )
            apk = root / "input" / "fixture.apk"
            apk.parent.mkdir()
            subprocess.run(
                [str(tools.java), "-jar", str(tools.apktool), "b", str(project),
                 "-p", str(plain / "framework"), "-o", str(plain / "fixture.apk")],
                check=True, timeout=120,
            )
            shutil.copyfile(plain / "fixture.apk", apk)
            engine = StagedApkBuildEngine(
                tools, signing_root=root / "keys", cache_root=root / "cache",
                verifier=ApktoolAnalyzer(tools),
            )
            bundle = BundleDraft(apk.parent, apk, package_name="org.example.fixture")
            result = engine.build(
                BuildRequest(bundle, "org.mr.example.fixture", root / "out")
            )
            with zipfile.ZipFile(apk) as before, zipfile.ZipFile(result.apk) as after:
                self.assertIsNone(after.testzip())
                data = [n for n in before.namelist() if n.startswith(("assets/", "lib/"))]
                self.assertEqual(len(data), 2)
                for name in data:
                    self.assertEqual(before.read(name), after.read(name))
            self.assertEqual(result.rewrite.preserved_files, ("lib/arm64-v8a/libgame.so",))
            self.assertEqual(
                json.loads(result.report.read_text(encoding="utf-8"))["apk"]["sha256"],
                hashlib.sha256(result.apk.read_bytes()).hexdigest(),
            )
            analysis = ApktoolAnalyzer(tools).analyze(result.apk)
            self.assertEqual(analysis.package_name, "org.mr.example.fixture")
            self.assertEqual(analysis.version_code, "42")
            self.assertEqual(len(analysis.certificate_sha256), 64)
            profile = GameProfile.create(
                game_name="Fixture", original_package=bundle.package_name,
                target_package=analysis.package_name,
                signing_keystore=str(result.signing_keystore),
                signing_metadata=str(result.signing_metadata),
            )
            guard = InstallGuard(ApktoolAnalyzer(tools), lambda *_: profile, lambda *_: None)
            draft = BundleDraft(
                result.output_root, result.apk, package_name=analysis.package_name,
                version_code="999",
            )
            checked, _ = guard.prepare(draft, "QUEST", CancellationToken())
            self.assertEqual(checked.version_code, "42")
            other = SigningIdentityStore(root / "other", tools.keytool).load_or_create(
                token=CancellationToken()
            )
            profile = profile.updated(
                signing_keystore=str(other.keystore), signing_metadata=str(other.metadata)
            )
            with self.assertRaisesRegex(BundleInstallError, "doesn't match"):
                guard.prepare(draft, "QUEST", CancellationToken())
            # Another headset's cached key is only used if it signed this APK.
            right = profile.updated(
                signing_keystore=str(result.signing_keystore),
                signing_metadata=str(result.signing_metadata),
            )
            broken = profile.updated(signing_keystore=str(root / "gone.p12"))
            for cached, expected in (((broken, profile, right), right), ((profile,), None)):
                second = InstallGuard(
                    ApktoolAnalyzer(tools), lambda *_: None, lambda *_: None,
                    cached=lambda _package, found=cached: found,
                )
                _, found = second.prepare(draft, "SECOND", CancellationToken())
                self.assertEqual(found, expected)
            with self.assertRaisesRegex(BundleInstallError, "different app IDs"):
                guard.prepare(
                    BundleDraft(root, result.apk, package_name="org.wrong"),
                    "QUEST", CancellationToken(),
                )
