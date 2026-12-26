"""Verify package metadata and the public certificate, not the keystore file hash."""

from __future__ import annotations

import hashlib
import tempfile
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from quest_renamer.domain.installation import BundleInstallError
from quest_renamer.domain.library import GameProfile
from quest_renamer.domain.models import BundleDraft
from quest_renamer.domain.operations import CancellationToken
from quest_renamer.infrastructure.apk_analyzer import ApktoolAnalyzer
from quest_renamer.infrastructure.process_runner import CommandFailed, CommandTimedOut
from quest_renamer.infrastructure.signing_identity import (
    SigningIdentity,
    SigningIdentityError,
    SigningIdentityStore,
)


def certificate_digest(
    analyzer: ApktoolAnalyzer, identity: SigningIdentity, token: CancellationToken
) -> str:
    tool = analyzer.toolchain.keytool
    if not tool:
        raise ValueError("Repair the signing tools before checking an update key.")
    with tempfile.TemporaryDirectory() as tmp:
        password = Path(tmp) / "pass"
        password.write_text(identity.password, encoding="utf-8")
        certificate = Path(tmp) / "public.der"
        analyzer.runner.run(
            (tool, "-exportcert", "-keystore", identity.keystore, "-alias", identity.alias,
             "-storepass:file", password, "-file", certificate),
            token=token,
        )
        return hashlib.sha256(certificate.read_bytes()).hexdigest()


class InstallGuard:
    def __init__(
        self, analyzer: ApktoolAnalyzer,
        lookup: Callable[[BundleDraft, str], GameProfile | None],
        save: Callable[[str, GameProfile], None],
        wait: Callable[[str, CancellationToken], None] | None = None,
        cached: Callable[[str], tuple[GameProfile, ...]] | None = None,
    ) -> None:
        self.analyzer = analyzer
        self.lookup = lookup
        self.save = save
        self.wait = wait
        self.cached = cached

    def prepare(
        self, bundle: BundleDraft, serial: str, token: CancellationToken
    ) -> tuple[BundleDraft, GameProfile | None]:
        actual = self.analyzer.analyze(bundle.apk, token=token)
        if actual.package_name != bundle.package_name:
            raise BundleInstallError("The APK and folder have different app IDs. Rebuild it.")
        try:
            if self.wait:
                self.wait(serial, token)
            profile = self.lookup(bundle, serial)
        except ValueError as exc:
            raise BundleInstallError(str(exc)) from exc
        if profile:
            tool = self.analyzer.toolchain.keytool
            if not tool or not profile.key_available:
                raise BundleInstallError("Restore the saved key and repair the signing tools.")
            key = Path(profile.signing_keystore)
            identity = SigningIdentityStore(key.parent, tool).load_existing(
                key, Path(profile.signing_metadata)
            )
            if actual.certificate_sha256 != certificate_digest(self.analyzer, identity, token):
                raise BundleInstallError(
                    "This APK doesn't match the saved update key. Select the installed game "
                    "in Library and rebuild from the original with its saved key. "
                    "Your installed app and saves were left alone."
                )
        else:
            profile = self._cached_profile(
                bundle.package_name, actual.certificate_sha256, token
            )
        return replace(bundle, version_code=actual.version_code), profile

    def _cached_profile(
        self, package: str, certificate: str, token: CancellationToken
    ) -> GameProfile | None:
        """The key that signed this APK, if it was cached from another headset."""
        tool = self.analyzer.toolchain.keytool
        if not self.cached or not tool or not certificate:
            return None
        for profile in self.cached(package):
            key = Path(profile.signing_keystore)
            try:
                identity = SigningIdentityStore(key.parent, tool).load_existing(
                    key, Path(profile.signing_metadata)
                )
                if certificate == certificate_digest(self.analyzer, identity, token):
                    return profile
            except (OSError, CommandFailed, CommandTimedOut, SigningIdentityError):
                continue  # An unusable cached key must not stop the install.
        return None
