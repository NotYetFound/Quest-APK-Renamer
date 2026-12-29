"""Transactional staged APK decode, rewrite, rebuild, sign, and output pipeline."""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from quest_renamer.domain.build import BuildError, BuildResult, PackageRewriteReport
from quest_renamer.domain.library import profile_id
from quest_renamer.domain.models import BuildRequest
from quest_renamer.domain.operations import CancellationToken, OperationCancelled
from quest_renamer.domain.replacement import source_replacement_problem
from quest_renamer.domain.signers import (
    build_lineage_dn,
    describe_previous_signer,
    rename_signature_text,
)
from quest_renamer.infrastructure.apk_analyzer import ApktoolAnalyzer
from quest_renamer.infrastructure.apk_payload import ApkPayload, split_payload
from quest_renamer.infrastructure.apk_verification import certificate_digest
from quest_renamer.infrastructure.app_icons import (
    cache_decoded_app_icon,
    decoded_app_label,
)
from quest_renamer.infrastructure.app_label import AppLabelError, apply_app_label
from quest_renamer.infrastructure.app_paths import (
    build_workspace_root,
    workspace_identity,
    workspace_record,
)
from quest_renamer.infrastructure.build_recovery import (
    Moves,
    clear_build_recovery,
    restore_moved_files,
    write_build_recovery,
)
from quest_renamer.infrastructure.bundle_output import (
    copy_file,
    extra_package_files,
    obb_destinations,
    write_build_report,
    write_release_manifest,
)
from quest_renamer.infrastructure.game_fixes import GameFixContext, fixes_for
from quest_renamer.infrastructure.in_place import movable_files
from quest_renamer.infrastructure.older_firmware_patch import (
    PATCH_ID,
    OlderFirmwarePatchError,
    apply_older_firmware_patch,
)
from quest_renamer.infrastructure.package_rewriter import replace_package_references
from quest_renamer.infrastructure.process_runner import (
    CommandFailed,
    CommandTimedOut,
    ProcessRunner,
)
from quest_renamer.infrastructure.signing_identity import (
    SIGNING_KEYS_IN_USE,
    PendingKeys,
    SigningIdentityError,
    SigningIdentityStore,
)
from quest_renamer.infrastructure.toolchain import Toolchain

ProgressCallback = Callable[[float, str], None]
LogCallback = Callable[[str], None]


@contextmanager
def _build_workspace(cache_root: Path, log: LogCallback) -> Iterator[Path]:
    """Keep best-effort scratch cleanup separate from the build's outcome.

    Windows scanners can briefly hold decoded files after the tools exit. Retry
    only our unique scratch directory, never the source or staged output.
    """
    # mkdtemp's random name and private permissions also make a shared root safe.
    root = build_workspace_root(cache_root)
    try:
        work = Path(tempfile.mkdtemp(prefix="quest-renamer-build-", dir=root))
    except OSError:
        if root == cache_root:
            raise
        work = Path(tempfile.mkdtemp(prefix="quest-renamer-build-", dir=cache_root))
    record = workspace_record(cache_root, work) if work.parent != cache_root else None
    try:
        if record is not None:
            record.write_text(workspace_identity(work), encoding="ascii")
        yield work
    finally:
        for attempt in range(3):
            try:
                shutil.rmtree(work)
                break
            except FileNotFoundError:
                break
            except OSError as exc:
                if attempt < 2:
                    time.sleep(0.1 * (attempt + 1))
                else:
                    log(
                        f"Warning: temporary build files could not be removed: {work}. "
                        f"This does not affect the build result. You can remove this "
                        f"cache folder after closing the app. Cleanup error: {exc}"
                    )
        if record is not None and not work.exists():
            try:
                record.unlink(missing_ok=True)
            except OSError as exc:
                log(f"Could not remove workspace record: {exc}")


def _format_bytes(value: int) -> str:
    amount = float(max(0, value))
    units = ("B", "KB", "MB", "GB", "TB")
    for unit in units:
        if amount < 1024 or unit == units[-1]:
            return f"{amount:.0f} {unit}" if unit == "B" else f"{amount:.1f} {unit}"
        amount /= 1024
    return f"{amount:.1f} TB"


def _current_umask() -> int:
    value = os.umask(0)
    os.umask(value)
    return value


def _unique_recovery_path(source: Path, label: str = "Original Backup") -> Path:
    base = source.parent / f"{source.name} — {label}"
    if not base.exists():
        return base
    number = 2
    while True:
        candidate = source.parent / f"{source.name} — {label} {number}"
        if not candidate.exists():
            return candidate
        number += 1


def activate_source_replacement(
    source: Path,
    staging: Path,
    move_to_trash: Callable[[Path], None] | None = None,
    recovery_record: Path | None = None,
    moves: Moves = (),
) -> Path | None:
    """Swap a verified sibling build into place and restore on activation failure."""
    source = source.resolve(strict=False)
    staging = staging.resolve(strict=False)
    if source == Path(source.anchor) or source == Path.home().resolve():
        raise BuildError("The selected source folder is too broad to replace safely.")
    if source.parent != staging.parent or ".staging-" not in staging.name:
        raise BuildError("The verified replacement is not a recognized sibling staging folder.")
    if not source.is_dir() or not staging.is_dir():
        raise BuildError("The source or verified replacement folder is no longer available.")

    recovery = _unique_recovery_path(source, "Source Backup")
    if recovery_record:
        write_build_recovery(
            recovery_record, staging=staging, source=source, output=source, backup=recovery,
            moves=moves,
        )
    os.replace(source, recovery)
    try:
        os.replace(staging, source)
    except OSError as activation_error:
        try:
            if source.exists():
                raise OSError("the original source path was unexpectedly recreated")
            os.replace(recovery, source)
        except OSError as rollback_error:
            raise BuildError(
                "The replacement could not be activated or rolled back automatically. "
                f"The original folder is preserved at {recovery}. "
                f"Activation error: {activation_error}; rollback error: {rollback_error}",
                partial_output=staging,
            ) from activation_error
        raise BuildError(
            "The replacement could not be activated, so the original source folder was "
            "restored unchanged.",
            partial_output=staging,
        ) from activation_error
    if move_to_trash is not None:
        try:
            move_to_trash(recovery)
            return None
        except Exception:  # The platform adapter may wrap native errors differently.
            pass

    visible_recovery = _unique_recovery_path(source)
    try:
        os.replace(recovery, visible_recovery)
    except OSError:
        visible_recovery = recovery
    return visible_recovery


@contextmanager
def _undo_moves_on_failure(
    record: Path | None, staging: Path, log: LogCallback
) -> Iterator[None]:
    """Give the source folder its files back if an in-place rename cannot finish."""
    try:
        yield
    except BaseException as error:
        if record is not None:
            try:
                restored = restore_moved_files(record, staging)
            except OSError as exc:
                raise BuildError(
                    f"{error} Some game files could not be moved back. They are safe in "
                    f"{staging}. Restart the app to try again. Reason: {exc}",
                    partial_output=staging,
                ) from error
            if restored:
                log(f"Moved {restored} game file(s) back to the source folder.")
        raise


class StagedApkBuildEngine:
    def __init__(
        self,
        toolchain: Toolchain,
        *,
        signing_root: Path,
        cache_root: Path,
        runner: ProcessRunner | None = None,
        older_firmware_asset: Path | None = None,
        move_to_trash: Callable[[Path], None] | None = None,
        recovery_record: Path | None = None,
        verifier: ApktoolAnalyzer | None = None,
    ) -> None:
        self.toolchain = toolchain
        self.signing_root = signing_root
        self.cache_root = cache_root
        self.runner = runner or ProcessRunner()
        self.older_firmware_asset = older_firmware_asset
        self.move_to_trash = move_to_trash
        self.recovery_record = recovery_record
        self.verifier = verifier

    def _move_files(
        self,
        moves: list[tuple[Path, Path]],
        staging: Path,
        source_root: Path,
        output: Path,
        token: CancellationToken,
        progress: ProgressCallback,
        log: LogCallback,
    ) -> Moves:
        """Save the whole plan, then move the files. The caller undoes a failure."""
        if not moves:
            return ()
        assert self.recovery_record is not None
        planned = tuple(
            (original.parent.resolve() / original.name, staged) for original, staged in moves
        )
        write_build_recovery(
            self.recovery_record,
            staging=staging, source=source_root, output=output, moves=planned,
        )
        for index, (original, staged) in enumerate(planned, start=1):
            token.raise_if_cancelled()
            progress(0.955, f"Moving game file {index} of {len(planned)} • {original.name}")
            staged.parent.mkdir(parents=True, exist_ok=True)
            os.replace(original, staged)
        log(f"Moved {len(planned)} game file(s) into the renamed folder without copying.")
        return planned

    def build(
        self,
        request: BuildRequest,
        *,
        token: CancellationToken | None = None,
        progress: ProgressCallback | None = None,
        log: LogCallback | None = None,
    ) -> BuildResult:
        with SIGNING_KEYS_IN_USE:
            return self._build(
                request,
                token or CancellationToken(),
                progress or (lambda _value, _message: None),
                log or (lambda _message: None),
            )

    def _build(
        self,
        request: BuildRequest,
        token: CancellationToken,
        progress: ProgressCallback,
        log: LogCallback,
    ) -> BuildResult:
        if not self.toolchain.analysis_ready or (
            request.sign_apk and not self.toolchain.build_ready
        ):
            raise BuildError(
                "; ".join(self.toolchain.problems) or "Build tools are unavailable."
            )
        assert self.toolchain.java is not None
        assert self.toolchain.apktool is not None
        token.raise_if_cancelled()
        try:
            request.source.check_obb_links()
        except (ValueError, OSError, RuntimeError) as exc:
            raise BuildError(f"Cannot read game data: {exc}") from exc
        if not request.source.package_name:
            raise BuildError(
                "The source package ID is unknown; analyze the APK before building."
            )

        if request.replace_output and request.output_root.is_symlink():
            raise BuildError("A linked output folder cannot be replaced safely.")
        output = request.output_root.resolve(strict=False)
        source_root = request.source.root.resolve(strict=False)
        if request.source.archive and request.source.archive.is_relative_to(output):
            raise BuildError("The output folder cannot contain the ZIP archive.")
        existing_output = None
        if request.replace_output:
            if request.replace_source or not output.is_dir():
                raise BuildError("The output folder is no longer available for replacement.")
            existing_output = output.stat()
        if request.replace_source:
            if output != source_root:
                raise BuildError("Renaming in place must use the exact source folder.")
            if not source_root.is_dir() or request.source.apk.parent.resolve() != source_root:
                raise BuildError("The selected source is not a safe, direct game folder.")
            try:
                source_auxiliary = request.source.extra_files
            except (OSError, ValueError) as exc:
                raise BuildError(f"Could not check the source folder: {exc}") from exc
            request = replace(
                request,
                source=replace(request.source, auxiliary_files=source_auxiliary),
            )
            if problem := source_replacement_problem(request):
                raise BuildError(problem)
        elif (
            output.is_relative_to(source_root) or source_root.is_relative_to(output)
        ):
            raise BuildError("The output folder and source folder must not overlap.")
        elif existing_output is None and output.exists() and (
            not output.is_dir() or any(output.iterdir())
        ):
            raise BuildError("The output folder already exists and is not empty.")
        try:
            planned_obbs = obb_destinations(request, output) if request.copy_obbs else ()
        except ValueError as exc:
            raise BuildError(str(exc)) from exc
        try:
            output.parent.mkdir(parents=True, exist_ok=True)
            self.cache_root.mkdir(parents=True, exist_ok=True)
            framework = self.cache_root / "apktool-framework"
            framework.mkdir(parents=True, exist_ok=True)
            staging = Path(
                tempfile.mkdtemp(prefix=f".{output.name}.staging-", dir=output.parent)
            ).resolve()
            # mkdtemp creates 0700; the published folder should be a normal directory.
            os.chmod(staging, 0o777 & ~_current_umask())
            if self.recovery_record is not None:
                write_build_recovery(
                    self.recovery_record,
                    staging=staging,
                    source=source_root,
                    output=output,
                )
        except OSError as exc:
            raise BuildError(f"The output location could not be prepared: {exc}") from exc
        published = False
        app_label = ""
        app_icon: Path | None = None
        log(f"Staging output beside its final destination: {staging.name}")

        try:
            progress(0.03, "Preparing isolated workspace")
            with (
                _undo_moves_on_failure(self.recovery_record, staging, log),
                _build_workspace(self.cache_root, log) as work,
            ):
                if work.parent != self.cache_root:
                    # aapt2 reads the framework too, so keep it on the same plain path.
                    framework = work / "apktool-framework"
                    framework.mkdir()
                decoded = work / "decoded"
                unsigned = work / f"{request.package_name}-unsigned.apk"
                signed = work / "signed"

                # Game-specific fixes run only for an exactly matching source
                # package, and only when the package ID actually changes.
                active_fixes = (
                    fixes_for(request.source.package_name)
                    if request.package_name != request.source.package_name
                    else ()
                )
                source_apk = request.source.apk
                payload: ApkPayload | None = None
                if not active_fixes and not request.patches:
                    # Fixes and patches edit game data, so they need all of it decoded.
                    progress(0.04, "Checking game data")
                    payload = split_payload(
                        source_apk,
                        request.source.package_name,
                        work / "code" / source_apk.name,
                        token,
                    )
                if payload is not None:
                    source_apk = work / "code" / source_apk.name
                    log(f"Keeping {len(payload.names)} game data file(s) exactly as they are.")

                progress(0.06, "Decoding APK")
                self.runner.run(
                    (
                        self.toolchain.java,
                        "-jar",
                        self.toolchain.apktool,
                        "d",
                        "-f",
                        "-p",
                        framework,
                        source_apk,
                        "-o",
                        decoded,
                    ),
                    token=token,
                    log=log,
                )
                app_label = decoded_app_label(decoded)
                if request.package_name == request.source.package_name:
                    if PATCH_ID not in request.patches:
                        raise BuildError(
                            "Keeping the original package ID is only supported for a "
                            "patch-only build."
                        )
                    progress(0.30, "Keeping existing app identity")
                    rewrite = PackageRewriteReport(0, 0)
                    log(
                        "Package ID is unchanged for this patch-only build; "
                        "package-reference rewriting was skipped."
                    )
                else:
                    progress(0.30, "Updating app identity")
                    rewrite = replace_package_references(
                        decoded,
                        request.source.package_name,
                        request.package_name,
                        token=token,
                        log=log,
                        rename_java_packages=request.rename_java_packages,
                        payload=payload.references if payload is not None else None,
                    )
                    if rewrite.changed_occurrences == 0:
                        raise BuildError(
                            "The original package ID was not found in the decoded "
                            "Android files."
                        )
                game_fix_lines: list[str] = []
                game_fix_context = GameFixContext(
                    request.source.package_name,
                    request.package_name,
                    token,
                    log,
                )
                rewritten_by_fixes: set[str] = set()
                for game_fix in active_fixes:
                    decoded_result = game_fix.apply_to_decoded_apk(
                        game_fix_context, decoded
                    )
                    rewritten_by_fixes.update(decoded_result.rewritten_files)
                    game_fix_lines.extend(
                        f"{game_fix.fix_id}: {line}" for line in decoded_result.report
                    )
                if request.app_label.strip() or request.app_label_suffix.strip():
                    progress(0.32, "Updating display name")
                    try:
                        label_before, label_after = apply_app_label(
                            decoded,
                            label=request.app_label,
                            suffix=request.app_label_suffix,
                            log=log,
                        )
                    except AppLabelError as exc:
                        if request.app_label.strip():
                            raise BuildError(str(exc)) from exc
                        log(f"Display-name suffix skipped: {exc}")
                        label_before = label_after = ""
                    if label_after:
                        app_label = label_after
                        rewrite = replace(
                            rewrite, label_before=label_before, label_after=label_after
                        )
                if PATCH_ID in request.patches:
                    progress(0.34, "Applying older-firmware compatibility patch")
                    apply_older_firmware_patch(
                        decoded,
                        self.older_firmware_asset,
                        token=token,
                        log=log,
                    )

                progress(0.38, "Rebuilding APK")
                self.runner.run(
                    (
                        self.toolchain.java,
                        "-jar",
                        self.toolchain.apktool,
                        "b",
                        "-p",
                        framework,
                        decoded,
                        "-o",
                        unsigned,
                    ),
                    token=token,
                    log=log,
                )
                if not unsigned.is_file():
                    raise BuildError("Apktool completed but did not produce a rebuilt APK.")
                if payload is not None:
                    progress(0.60, "Adding game data")
                    payload.restore(unsigned, token)

                built_apk = unsigned
                signing_identity = None
                if request.sign_apk:
                    assert self.toolchain.keytool is not None
                    assert self.toolchain.signer is not None
                    progress(0.63, "Preparing signing identity")
                    previous_signer = describe_previous_signer(request.source.signer_identity)
                    signing_dname = None
                    if previous_signer:
                        signing_dname = build_lineage_dn(
                            signature_text=rename_signature_text(
                                request.source.package_name,
                                request.package_name,
                            ),
                            previous=previous_signer,
                        )
                        log(
                            "Embedding source signing lineage in the new certificate: "
                            f"previously signed by {previous_signer[0]} "
                            f"({previous_signer[1]})."
                        )
                    identity_root = PendingKeys(self.signing_root).folder(
                        profile_id(request.source.package_name, request.package_name)
                    )
                    identity_store = SigningIdentityStore(
                        identity_root,
                        self.toolchain.keytool,
                        self.runner,
                    )
                    if request.signing_keystore and request.signing_metadata:
                        identity = identity_store.load_existing(
                            request.signing_keystore,
                            request.signing_metadata,
                        )
                        log(f"Reusing saved signing key: {identity.keystore.name}")
                    elif request.signing_keystore or request.signing_metadata:
                        raise BuildError(
                            "The saved signing identity is incomplete. Restore both key files."
                        )
                    else:
                        identity = identity_store.load_or_create(
                            token=token,
                            log=log,
                            dname=signing_dname,
                            ensure_canonical=False,
                        )
                    signing_identity = identity
                    signed.mkdir()
                    progress(0.67, "Signing and aligning APK")
                    self.runner.run(
                        (
                            self.toolchain.java,
                            "-jar",
                            self.toolchain.signer,
                            "--apks",
                            unsigned,
                            "--out",
                            signed,
                            "--ks",
                            identity.keystore,
                            "--ksAlias",
                            identity.alias,
                            "--ksPass",
                            identity.password,
                            "--ksKeyPass",
                            identity.password,
                            "--allowResign",
                            "--verbose",
                        ),
                        token=token,
                        log=log,
                        secret_values={identity.password},
                    )
                    candidates = sorted(signed.glob("*-aligned-signed.apk"))
                    if not candidates:
                        candidates = sorted(signed.glob("*.apk"))
                    if not candidates:
                        raise BuildError("The signer completed but did not produce an APK.")
                    built_apk = candidates[0]
                    if self.verifier is None:
                        progress(0.78, "Verifying APK signature")
                        self.runner.run(
                            (
                                self.toolchain.java,
                                "-jar",
                                self.toolchain.signer,
                                "--apks",
                                built_apk,
                                "--onlyVerify",
                            ),
                            token=token,
                            log=log,
                        )

                apk_hash = ""
                if self.verifier:
                    # Reads the app ID, checks the signature and hashes the APK in one pass.
                    progress(0.78, "Verifying the finished APK")
                    actual = self.verifier.analyze(built_apk, token=token)
                    if actual.package_name != request.package_name:
                        raise BuildError("The rebuilt APK has the wrong app ID.")
                    if signing_identity and not actual.certificate_sha256:
                        raise BuildError("The rebuilt APK's signature could not be verified.")
                    if signing_identity and actual.certificate_sha256 != certificate_digest(
                        self.verifier, signing_identity, token
                    ):
                        raise BuildError("The rebuilt APK does not match the signing key.")
                    request = replace(
                        request,
                        source=replace(request.source, version_code=actual.version_code),
                    )
                    apk_hash = actual.sha256
                progress(0.83, "Saving APK")
                apk_output = staging / f"{request.package_name}.apk"

                def report_apk_copy(copied: int, total: int) -> None:
                    fraction = copied / total if total else 1.0
                    progress(
                        0.83 + fraction * 0.02,
                        f"Saving APK • {_format_bytes(copied)} of {_format_bytes(total)}",
                    )

                if apk_hash and built_apk.stat().st_dev == staging.stat().st_dev:
                    os.replace(built_apk, apk_output)
                else:
                    copied_hash = copy_file(
                        built_apk,
                        apk_output,
                        token=token,
                        progress=report_apk_copy,
                        hash_output=True,
                    )
                    if apk_hash and copied_hash != apk_hash:
                        raise BuildError("The finished APK changed while it was being saved.")
                    apk_hash = copied_hash

                # Moving needs the recovery record, so without one everything is copied.
                movable = (
                    set(movable_files(request)) if self.recovery_record is not None else set()
                )
                moves: list[tuple[Path, Path]] = []
                obb_outputs: list[Path] = []
                if request.copy_obbs and request.source.obbs:
                    total_bytes = sum(
                        path.stat().st_size
                        for path in request.source.obbs
                        if path not in movable
                    )
                    completed = 0
                    for index, (source_obb, planned) in enumerate(
                        zip(request.source.obbs, planned_obbs, strict=True),
                        start=1,
                    ):
                        destination = staging / planned.relative_to(output)
                        obb_outputs.append(destination)
                        if source_obb in movable:
                            movable.remove(source_obb)
                            moves.append((source_obb, destination))
                            continue
                        base = completed

                        def report_copy(
                            copied: int,
                            _total: int,
                            base_bytes: int = base,
                            item_index: int = index,
                        ) -> None:
                            fraction = (
                                (base_bytes + copied) / total_bytes if total_bytes else 1.0
                            )
                            progress(
                                0.85 + fraction * 0.10,
                                f"Copying OBB {item_index} of {len(request.source.obbs)} • "
                                f"{_format_bytes(base_bytes + copied)} of "
                                f"{_format_bytes(total_bytes)}",
                            )

                        copy_file(
                            source_obb,
                            destination,
                            token=token,
                            progress=report_copy,
                        )
                        for game_fix in active_fixes:
                            game_fix_lines.extend(
                                f"{game_fix.fix_id}: {line}"
                                for line in game_fix.apply_to_obb(
                                    game_fix_context, destination
                                )
                            )
                        completed += source_obb.stat().st_size

                extra_outputs: list[Path] = []
                extras = extra_package_files(request) if request.copy_obbs else ()
                for index, (source_extra, relative) in enumerate(extras, start=1):
                    destination = staging / relative
                    extra_outputs.append(destination)
                    if source_extra in movable:
                        movable.remove(source_extra)
                        moves.append((source_extra, destination))
                        continue
                    progress(
                        0.95 + 0.005 * (index - 1) / len(extras),
                        f"Copying extra file {index} of {len(extras)} • "
                        f"{source_extra.name}",
                    )

                    def report_extra_copy(
                        copied: int,
                        total: int,
                        *,
                        number: int = index,
                        name: str = source_extra.name,
                    ) -> None:
                        fraction = copied / total if total else 1.0
                        progress(
                            0.95 + 0.005 * ((number - 1 + fraction) / len(extras)),
                            f"Copying extra file {number} of {len(extras)} • {name} • "
                            f"{_format_bytes(copied)} of {_format_bytes(total)}",
                        )

                    copy_file(
                        source_extra, destination, token=token, progress=report_extra_copy
                    )
                copied_extras = len(extra_outputs) - sum(
                    destination in extra_outputs for _source, destination in moves
                )
                if copied_extras:
                    log(f"Copied {copied_extras} additional game file(s).")
                if request.replace_source:
                    # Check before anything leaves the source folder.
                    if request.source.root.resolve() != source_root:
                        raise BuildError("The source folder changed during the build.")
                    if problem := source_replacement_problem(request):
                        raise BuildError(problem)
                saved_moves = self._move_files(
                    moves, staging, source_root, output, token, progress, log
                )
                if rewritten_by_fixes:
                    rewrite = replace(
                        rewrite,
                        preserved_files=tuple(
                            name
                            for name in rewrite.preserved_files
                            if name not in rewritten_by_fixes
                        ),
                    )
                if game_fix_lines:
                    rewrite = replace(rewrite, game_fixes=tuple(game_fix_lines))

                progress(0.96, "Writing bundle metadata")
                manifest = write_release_manifest(
                    request,
                    staging,
                    apk_output,
                    tuple(obb_outputs),
                    release_name=output.name,
                    extra_files=tuple(extra_outputs),
                )
                report = write_build_report(
                    request,
                    staging,
                    apk_output,
                    tuple(obb_outputs),
                    rewrite,
                    token=token,
                    extra_files=tuple(extra_outputs),
                    apk_hash=apk_hash,
                )
                app_icon = cache_decoded_app_icon(
                    decoded,
                    app_label or request.source.game_name,
                    self.signing_root / "app-icons",
                )
                token.raise_if_cancelled()

            recovery: Path | None = None
            if request.replace_source:
                progress(0.99, "Renaming the folder in place")
                with _undo_moves_on_failure(self.recovery_record, staging, log):
                    recovery = activate_source_replacement(
                        source_root,
                        staging,
                        self.move_to_trash,
                        self.recovery_record,
                        saved_moves,
                    )
                if recovery is None:
                    log("Original APK and leftover files moved to Trash after the swap.")
                else:
                    log(f"Trash was unavailable; original files kept as: {recovery.name}")
            elif existing_output is not None:
                current_output = request.output_root.lstat()
                if (
                    request.output_root.is_symlink()
                    or not os.path.samestat(current_output, existing_output)
                    or current_output.st_mtime_ns != existing_output.st_mtime_ns
                    or current_output.st_ctime_ns != existing_output.st_ctime_ns
                ):
                    raise BuildError(
                        "The existing output changed during the build. It was not replaced."
                    )
                progress(0.99, "Activating verified output")
                recovery = activate_source_replacement(
                    output, staging, self.move_to_trash, self.recovery_record
                )
            else:
                if output.exists():
                    output.rmdir()  # Preflight only permits an existing empty directory.
                os.replace(staging, output)
            published = True
            # The output exists from here on; bookkeeping problems are logged, never
            # reported as a failed build (which would hide a finished folder).
            try:
                clear_build_recovery(self.recovery_record, staging)
            except OSError as exc:
                log(f"The build-recovery marker could not be cleared: {exc}")
            progress(1.0, "Build complete")
            final_apk = output / apk_output.relative_to(staging)
            final_obbs = tuple(output / path.relative_to(staging) for path in obb_outputs)
            key_digest = ""
            if signing_identity:
                try:
                    key_digest = hashlib.sha256(
                        signing_identity.keystore.read_bytes()
                    ).hexdigest()
                except OSError as exc:
                    log(f"The signing key could not be hashed for the report: {exc}")
            return BuildResult(
                output,
                final_apk,
                final_obbs,
                output / manifest.relative_to(staging),
                output / report.relative_to(staging),
                rewrite,
                recovery,
                output / "RENAME-REPORT.txt",
                signing_identity.keystore if signing_identity else None,
                signing_identity.metadata if signing_identity else None,
                key_digest,
                app_label,
                app_icon,
            )
        except OperationCancelled:
            partial = staging if staging.exists() and any(staging.iterdir()) else None
            if partial is None:
                shutil.rmtree(staging, ignore_errors=True)
                clear_build_recovery(self.recovery_record, staging)
            raise BuildError("Build cancelled safely.", partial_output=partial) from None
        except BuildError as exc:
            partial = staging if staging.exists() and any(staging.iterdir()) else None
            if partial is None:
                shutil.rmtree(staging, ignore_errors=True)
                clear_build_recovery(self.recovery_record, staging)
            raise BuildError(str(exc), partial_output=exc.partial_output or partial) from exc
        except (
            CommandFailed,
            CommandTimedOut,
            OlderFirmwarePatchError,
            SigningIdentityError,
            ValueError,
            OSError,
        ) as exc:
            partial = staging if staging.exists() and any(staging.iterdir()) else None
            if partial is None:
                shutil.rmtree(staging, ignore_errors=True)
                clear_build_recovery(self.recovery_record, staging)
            raise BuildError(str(exc), partial_output=partial) from exc
        except Exception:
            if not published and staging.exists() and not any(staging.iterdir()):
                shutil.rmtree(staging, ignore_errors=True)
                clear_build_recovery(self.recovery_record, staging)
            raise
