"""Application-ID rewriting for decoded Android technical files.

Only the *application ID* changes: the manifest ``package`` attribute, provider
authorities, custom permissions, intent actions, and the same identity strings in
resources and code. Java classes keep their original names so native libraries
(JNI exports and ``FindClass`` lookups), reflection, and layout inflation keep
working; the manifest is adjusted so its components still point at those classes.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from quest_renamer.domain.build import PackageRewriteReport
from quest_renamer.domain.operations import CancellationToken
from quest_renamer.domain.package_ids import is_valid_package_id
from quest_renamer.infrastructure.apk_payload import PayloadReferences
from quest_renamer.infrastructure.reference_scanner import (
    MAX_SCAN_SIZE,
    PackagePatterns,
    collect_java_paths,
    count_file_patterns,
    find_jni_libraries,
    is_technical_file,
    iter_decoded_files,
)

MANIFEST_NAME = "AndroidManifest.xml"

# Elements whose android:name is a class that may be written relative to the package.
_COMPONENT_ELEMENT = re.compile(
    r"<(?:application|activity|activity-alias|service|receiver|provider|instrumentation)"
    r"\b[^>]*>",
    re.DOTALL,
)
_NAME_ATTRIBUTE = re.compile(r'(\bandroid:name=")([^"]*)(")')
# Attributes that always hold a (possibly relative) class name, on any element.
_CLASS_ATTRIBUTE = re.compile(
    r'(\bandroid:(?:targetActivity|parentActivityName|backupAgent|appComponentFactory'
    r'|zygotePreloadName)=")([^"]*)(")'
)
# <meta-data android:name="android.support.PARENT_ACTIVITY" android:value=".Parent"/>
_META_DATA_ELEMENT = re.compile(r"<meta-data\b[^>]*>", re.DOTALL)
_PARENT_ACTIVITY_NAMES = {"android.support.PARENT_ACTIVITY", "androidx.core.PARENT_ACTIVITY"}
_VALUE_ATTRIBUTE = re.compile(r'(\bandroid:value=")([^"]*)(")')
# Values that name *other* packages or classes and must never be rewritten.
_QUERIES_BLOCK = re.compile(r"<queries\b.*?</queries>", re.DOTALL)
_QUERY_AUTHORITY = re.compile(r"""(\bandroid:authorities\s*=\s*["'])([^"']*)(["'])""")
_PACKAGE_NAME_ELEMENT = re.compile(r'(<package\b[^>]*\bandroid:name=")([^"]*)(")')
_TARGET_PACKAGE = re.compile(r'(\bandroid:targetPackage=")([^"]*)(")')
_PLACEHOLDER = re.compile(rb"\x00(\d+)\x00")
# Gradle placeholders some mod toolchains leave unexpanded; Android takes them literally,
# so the original and the renamed copy would claim the same provider authority.
_GRADLE_ID_PLACEHOLDER = re.compile(r"\$\{(?:applicationId|packageName)\}")
_MANIFEST_TOKEN = re.compile(
    r'<!--.*?-->|<!\[CDATA\[.*?\]\]>|<(?P<tag>/?[\w:.-]+)(?=[\s/>])'
    r'(?P<attributes>(?:[^"\'<>]|"[^"]*"|\'[^\']*\')*)>',
    re.DOTALL,
)
_MANIFEST_ATTRIBUTE = re.compile(
    r'(?P<prefix>(?P<name>[\w:.-]+)\s*=\s*(?P<quote>["\']))'
    r'(?P<value>.*?)(?P=quote)',
    re.DOTALL,
)


# These authorities conventionally follow the application ID. Arbitrary public
# authorities can be external contracts, so don't invent new names for them.
_PROVIDER_SUFFIXES = {
    "firebaseinitprovider", "fileprovider", "androidx-startup", "androidxstartup",
}


def _provider_app_ids(text: str) -> set[str]:
    """Only app-wide initialization providers give evidence of a former app ID."""
    anchors = {
        "com.google.firebase.provider.FirebaseInitProvider": {"firebaseinitprovider"},
        "androidx.startup.InitializationProvider": {"androidx-startup", "androidxstartup"},
    }
    ids: set[str] = set()
    in_application = False
    for match in _MANIFEST_TOKEN.finditer(text):
        if match["tag"] == "application":
            in_application = not match[0].endswith("/>")
        elif match["tag"] == "/application":
            in_application = False
        elif in_application and match["tag"] == "provider":
            attrs = {
                a["name"]: a["value"]
                for a in _MANIFEST_ATTRIBUTE.finditer(match["attributes"])
            }
            suffixes = anchors.get(attrs.get("android:name", ""))
            if suffixes:
                for authority in attrs.get("android:authorities", "").split(";"):
                    prefix, _, suffix = authority.strip().rpartition(".")
                    if suffix in suffixes and is_valid_package_id(prefix):
                        ids.add(prefix)
    return ids


def _provider_authorities(
    text: str, package: str, *, repair_stale: bool
) -> tuple[str, int, dict[bytes, bytes]]:
    """After the normal package rewrite, repair only application provider declarations."""
    resolved = 0
    in_application = False
    aliases: dict[bytes, bytes] = {}
    claimed: dict[str, str] = {}
    app_ids = _provider_app_ids(text) if repair_stale else set()

    def resolve_attribute(match: re.Match[str]) -> str:
        nonlocal resolved
        if match["name"] != "android:authorities":
            return match[0]
        parts = match["value"].split(";")
        for index, part in enumerate(parts):
            original = part.strip()
            value, count = _GRADLE_ID_PLACEHOLDER.subn(package, original)
            resolved += count
            prefix, _, suffix = value.rpartition(".")
            if (
                not count and suffix in _PROVIDER_SUFFIXES
                and prefix in app_ids and not value.startswith(package + ".")
            ):
                value = f"{package}.{suffix}"
                aliases[original.encode()] = value.encode()
                resolved += 1
            if value and value in claimed and claimed[value] != original:
                raise ValueError(f"Multiple provider authorities would become {value}.")
            claimed[value] = original
            if value != original:
                parts[index] = part.replace(original, value)
        return match["prefix"] + ";".join(parts) + match["quote"]

    def resolve_tag(match: re.Match[str]) -> str:
        nonlocal in_application
        if match["tag"] == "application":
            in_application = not match[0].endswith("/>")
        elif match["tag"] == "/application":
            in_application = False
        if not in_application or match["tag"] != "provider":
            return match[0]
        return "<provider" + _MANIFEST_ATTRIBUTE.sub(
            resolve_attribute, match["attributes"]
        ) + ">"

    text = _MANIFEST_TOKEN.sub(resolve_tag, text)
    if aliases:
        # Metadata can appear before its provider. Don't rewrite component names,
        # package queries, or other attributes just because their text matches.
        def repair_metadata(match: re.Match[str]) -> str:
            nonlocal resolved
            if match["tag"] != "meta-data":
                return match[0]

            def repair_value(attr: re.Match[str]) -> str:
                nonlocal resolved
                if attr["name"] != "android:value":
                    return attr[0]
                result, count = _provider_literals(
                    attr[0].encode("utf-8", "surrogateescape"), aliases
                )
                resolved += count
                return result.decode("utf-8", "surrogateescape")

            return "<meta-data" + _MANIFEST_ATTRIBUTE.sub(
                repair_value, match["attributes"]
            ) + ">"

        text = _MANIFEST_TOKEN.sub(repair_metadata, text)
    return text, resolved, aliases


def _provider_literals(data: bytes, aliases: dict[bytes, bytes]) -> tuple[bytes, int]:
    """Match exact string literals and content URI hosts, never package prefixes."""
    changed = 0
    for old, new in aliases.items():
        if old not in data:
            continue
        literal = re.escape(old)
        pattern = re.compile(
            rb'(?<=content://)' + literal + rb"""(?=[/?#"' <]|$)"""
            + rb"""|(?<=["'])""" + literal + rb"""(?=["'])"""
            + rb'|(?<=>)' + literal + rb'(?=<)'
        )
        data, count = pattern.subn(new, data)
        changed += count
    return data, changed


def qualify_class_name(value: str, package: str) -> str:
    """Expand a manifest class name the way the package manager would.

    ``.Main`` and ``Main`` resolve against the package; anything containing a dot
    is already fully qualified.
    """
    if not value:
        return value
    if value.startswith("."):
        return package + value
    if "." not in value:
        return f"{package}.{value}"
    return value


def qualify_manifest_components(text: str, package: str) -> tuple[str, int]:
    """Make every component class name in a decoded manifest fully qualified.

    Android resolves relative names against the manifest ``package``. Once that
    attribute changes, ``.MainActivity`` would point at a class that does not exist,
    so relative names are expanded against the *original* package before the
    identity is rewritten. Returns the new text and the number of names expanded.
    """
    expanded = 0

    def qualify(match: re.Match[str]) -> str:
        nonlocal expanded
        value = match.group(2)
        qualified = qualify_class_name(value, package)
        if qualified != value:
            expanded += 1
        return f"{match.group(1)}{qualified}{match.group(3)}"

    def fix_element(match: re.Match[str]) -> str:
        return _NAME_ATTRIBUTE.sub(qualify, match.group(0))

    def fix_meta_data(match: re.Match[str]) -> str:
        element = match.group(0)
        name = _NAME_ATTRIBUTE.search(element)
        if name is None or name.group(2) not in _PARENT_ACTIVITY_NAMES:
            return element
        return _VALUE_ATTRIBUTE.sub(qualify, element)

    text = _COMPONENT_ELEMENT.sub(fix_element, text)
    text = _CLASS_ATTRIBUTE.sub(qualify, text)
    text = _META_DATA_ELEMENT.sub(fix_meta_data, text)
    return text, expanded


def protect_manifest_values(text: str, package: str) -> tuple[str, list[str]]:
    """Replace class names and foreign package names with placeholders.

    Component classes (whatever their shape: ``.NDK``, ``.a.b``), class-valued
    attributes, ``PARENT_ACTIVITY`` meta-data, ``<queries><package>`` entries and
    ``android:targetPackage`` (unless it is the app itself) keep their exact text.
    ``restore_manifest_values`` puts them back after the identity rewrite.
    """
    saved: list[str] = []

    def keep(match: re.Match[str]) -> str:
        saved.append(match.group(2))
        return f"{match.group(1)}\x00{len(saved) - 1}\x00{match.group(3)}"

    def keep_component(match: re.Match[str]) -> str:
        return _NAME_ATTRIBUTE.sub(keep, match.group(0))

    def keep_meta_data(match: re.Match[str]) -> str:
        element = match.group(0)
        name = _NAME_ATTRIBUTE.search(element)
        if name is None or name.group(2) not in _PARENT_ACTIVITY_NAMES:
            return element
        return _VALUE_ATTRIBUTE.sub(keep, element)

    def keep_foreign_package(match: re.Match[str]) -> str:
        if match.group(2) == package:
            return match.group(0)
        return keep(match)

    def keep_queries(match: re.Match[str]) -> str:
        block = _PACKAGE_NAME_ELEMENT.sub(keep_foreign_package, match.group(0))
        return _QUERY_AUTHORITY.sub(keep, block)

    text = _COMPONENT_ELEMENT.sub(keep_component, text)
    text = _CLASS_ATTRIBUTE.sub(keep, text)
    text = _META_DATA_ELEMENT.sub(keep_meta_data, text)
    text = _QUERIES_BLOCK.sub(keep_queries, text)
    text = _TARGET_PACKAGE.sub(keep_foreign_package, text)
    return text, saved


def restore_manifest_values(data: bytes, saved: list[str]) -> bytes:
    return _PLACEHOLDER.sub(lambda m: saved[int(m.group(1))].encode("utf-8"), data)


def replace_package_references(
    decoded: Path,
    old: str,
    new: str,
    *,
    token: CancellationToken,
    log: Callable[[str], None] | None = None,
    rename_java_packages: bool = False,
    payload: PayloadReferences | None = None,
) -> PackageRewriteReport:
    """Rewrite identity references to ``old`` inside Android technical files.

    Java namespace references (class descriptors, paths, and dotted class names)
    are counted but never modified unless ``rename_java_packages`` is set, and that
    legacy mode is refused when a native library exports JNI methods for the
    package. Game data (assets, native libraries, compiled code) is scanned and
    reported but never modified. Token boundaries guarantee that
    ``com.example.gamepad`` is left alone when ``com.example.game`` is renamed.
    ``payload`` reports the game data that was scanned without being decoded.
    """
    payload = payload or PayloadReferences()
    if not is_valid_package_id(old):
        raise ValueError("The source package ID is empty or invalid; nothing was rewritten.")
    if not is_valid_package_id(new):
        raise ValueError("The new package ID is empty or invalid; nothing was rewritten.")
    patterns = PackagePatterns.for_package(old, collect_java_paths(decoded, old))
    jni_libraries = (*find_jni_libraries(decoded, old, token), *payload.jni_libraries)
    if rename_java_packages and jni_libraries:
        raise ValueError(
            "Renaming the Java packages would break this app: its native code binds to "
            f"classes in {old} ({', '.join(jni_libraries[:3])}"
            + (f" and {len(jni_libraries) - 3} more" if len(jni_libraries) > 3 else "")
            + "). Turn off “Also rename Java packages” in Settings and build again."
        )
    if jni_libraries and log:
        count = len(jni_libraries)
        log(
            f"{count} native {'library exports' if count == 1 else 'libraries export'} "
            f"JNI methods for {old}; Java class names are kept so they still bind."
        )
    changed_files = 0
    changed_occurrences = 0
    namespace_references = 0
    qualified_components = 0
    preserved: list[str] = [*payload.preserved_files]
    # The walk yields the root manifest before descending into res/ and smali*/.
    aliases: dict[bytes, bytes] = {}

    for path, relative, size in iter_decoded_files(decoded):
        token.raise_if_cancelled()
        if is_technical_file(relative):
            if size > MAX_SCAN_SIZE:
                raise ValueError(
                    f"Android technical file is too large to rewrite safely: {relative} "
                    f"({size / 1024**2:.1f} MiB; limit {MAX_SCAN_SIZE / 1024**2:.0f} MiB)."
                )
            try:
                data = path.read_bytes()
            except OSError as exc:
                raise ValueError(
                    f"Android technical file could not be read: {relative} ({exc})."
                ) from exc
            saved: list[str] = []
            resolved = 0
            if relative == MANIFEST_NAME:
                text, qualified_components = qualify_manifest_components(
                    data.decode("utf-8", errors="surrogateescape"), old
                )
                if not rename_java_packages:
                    text, saved = protect_manifest_values(text, old)
                data = text.encode("utf-8", errors="surrogateescape")
            updated, occurrences, namespace = patterns.rewrite(
                data, new, namespace=rename_java_packages
            )
            if saved:
                updated = restore_manifest_values(updated, saved)
            if relative == MANIFEST_NAME:
                text, resolved, aliases = _provider_authorities(
                    updated.decode("utf-8", errors="surrogateescape"),
                    new, repair_stale=old != new,
                )
                updated = text.encode("utf-8", errors="surrogateescape")
                if resolved and log:
                    log(f"Resolved {resolved} stale or placeholder provider reference(s).")
            elif aliases and relative.lower().endswith((".smali", ".xml")):
                updated, resolved = _provider_literals(updated, aliases)
            namespace_references += namespace
            occurrences += resolved
            if not occurrences and not (relative == MANIFEST_NAME and qualified_components):
                continue
            try:
                path.write_bytes(updated)
            except OSError as exc:
                raise ValueError(
                    f"Android technical file could not be updated: {relative} ({exc})."
                ) from exc
            changed_files += 1
            changed_occurrences += occurrences
            continue
        if size > MAX_SCAN_SIZE:
            continue
        counts = count_file_patterns(path, patterns, token, max_size=MAX_SCAN_SIZE, size=size)
        if counts is None or not sum(counts):
            continue
        preserved.append(relative)

    if log:
        if rename_java_packages:
            log(
                f"Updated {changed_occurrences} package reference(s), Java packages "
                f"included, in {changed_files} Android technical file(s)."
            )
        else:
            log(
                f"Updated {changed_occurrences} application-ID reference(s) in "
                f"{changed_files} Android technical file(s); "
                f"{namespace_references} Java class reference(s) kept for native-code "
                "compatibility."
            )
        if qualified_components:
            log(
                f"Expanded {qualified_components} relative component name(s) in the "
                "manifest so they still point at the original classes."
            )
        if preserved:
            log(
                "Preserved matching game data outside Android technical files: "
                + ", ".join(preserved[:3])
                + (f" and {len(preserved) - 3} more" if len(preserved) > 3 else "")
            )
    return PackageRewriteReport(
        changed_files=changed_files,
        changed_occurrences=changed_occurrences,
        preserved_files=tuple(preserved),
        namespace_references=namespace_references,
        qualified_components=qualified_components,
        jni_libraries=jni_libraries,
        java_packages_renamed=rename_java_packages,
    )
