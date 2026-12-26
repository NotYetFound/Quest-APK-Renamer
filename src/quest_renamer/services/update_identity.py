"""Rules for building a Library update with an installed app's saved key."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from quest_renamer.domain.library import GameProfile
from quest_renamer.domain.models import BundleDraft


class IdentityLookup(Protocol):
    """The connected headset's saved identities, as the Library knows them."""

    @property
    def identity_wait(self) -> str: ...
    def identity_error(self, package_name: str) -> str: ...
    def profiles_for_target(self, target_package: str) -> tuple[GameProfile, ...]: ...
    def key_ready(self, profile_id_value: str) -> bool: ...


@dataclass(frozen=True, slots=True)
class UpdateIdentity:
    """Whether a source may use an app ID, and the saved key it must be signed with."""

    error: str = ""
    profile: GameProfile | None = None

    @property
    def keystore(self) -> Path | None:
        path = self.profile.signing_keystore if self.profile else ""
        return Path(path) if path else None

    @property
    def metadata(self) -> Path | None:
        path = self.profile.signing_metadata if self.profile else ""
        return Path(path) if path else None


def check_update_identity(
    lookup: IdentityLookup, source: BundleDraft, target: str, *, signing: bool
) -> UpdateIdentity:
    """Decide if ``source`` may update the installed app ``target``.

    Ordinary renames never ask: they don't depend on the headset's keys.

    A profile is only returned when it belongs to this source, so one game's key
    can never sign another game.
    """
    if waiting := lookup.identity_wait:
        return UpdateIdentity(waiting)
    if lookup.identity_error(target):
        return UpdateIdentity(
            "Restore the saved update key in Library before building for this ID."
        )
    profiles = lookup.profiles_for_target(target)
    if not profiles:
        return UpdateIdentity()
    if any(item.original_package != source.package_name for item in profiles):
        return UpdateIdentity("This app ID belongs to a different game. Choose another ID.")
    if len(profiles) > 1:
        return UpdateIdentity(
            "Multiple update keys match this app. Restore its key in Library."
        )
    profile = profiles[0]
    return UpdateIdentity(_profile_error(lookup, source, profile, signing), profile)


def _profile_error(
    lookup: IdentityLookup, source: BundleDraft, profile: GameProfile, signing: bool
) -> str:
    signer = source.signer_identity
    if signer and signer.id != "unknown" and profile.source_signer_id not in {
        "", "unknown", signer.id,
    }:
        return "Signer changed. Use the original publisher's APK or choose a new ID."
    if not signing:
        return "Enable APK signing to reuse this saved signing identity."
    if not (profile.signing_keystore and profile.signing_metadata):
        return "This saved identity has no signing key. Choose another app ID."
    if not lookup.key_ready(profile.id):
        return "The saved signing key is missing or changed. Restore it before updating."
    return ""
