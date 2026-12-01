"""Module packages: a .zip with ``module.toml`` at its top level and the helper program inside."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
import shutil
import stat
from uuid import uuid4
import zipfile

from .helper import ModuleError
from .manifest import MANIFEST_NAME, MAX_MANIFEST_BYTES, ManifestError, ModuleManifest, parse_manifest

MAX_FILES = 20_000
MAX_TOTAL_BYTES = 1024 * 1024 * 1024
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{n}" for n in range(1, 10)), *(f"lpt{n}" for n in range(1, 10))}


class PackageError(ModuleError):
    """The file is not a module package Open ERP will install."""


def _parts(name: str) -> tuple[str, ...]:
    """Safe relative path parts for a zip entry, or ``PackageError``."""
    text = name.replace("\\", "/")
    if text.startswith("/") or ":" in text or any(ord(character) < 32 for character in text):
        raise PackageError(f"The package contains an unsafe path: {name!r}.")
    parts = tuple(part for part in PurePosixPath(text).parts if part not in ("", "."))
    for part in parts:
        if part == ".." or part != part.rstrip(". ") or part.split(".", 1)[0].lower() in _RESERVED:
            raise PackageError(f"The package contains an unsafe path: {name!r}.")
    return parts


def _members(archive: zipfile.ZipFile) -> list[tuple[zipfile.ZipInfo, tuple[str, ...]]]:
    infos = archive.infolist()
    if len(infos) > MAX_FILES:
        raise PackageError(f"The package has more than {MAX_FILES} files.")
    total, seen, members = 0, set(), []
    for info in infos:
        parts = _parts(info.filename)
        if not parts:
            continue
        if info.flag_bits & 0x1:
            raise PackageError("Encrypted packages are not supported.")
        if stat.S_ISLNK(info.external_attr >> 16):
            raise PackageError(f"The package contains a link, which is not allowed: {info.filename!r}.")
        key = "/".join(parts).lower()
        if key in seen and not info.is_dir():
            raise PackageError(f"The package contains {info.filename!r} more than once.")
        seen.add(key)
        total += info.file_size
        if total > MAX_TOTAL_BYTES:
            raise PackageError("The package is larger than 1 GB when extracted.")
        members.append((info, parts))
    return members


def _open(package: Path) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(package)
    except (OSError, zipfile.BadZipFile) as error:
        raise PackageError(f"{package.name} is not a readable .zip module package: {error}") from error


def inspect_package(package: Path) -> ModuleManifest:
    """Read and check the manifest without extracting anything."""
    with _open(package) as archive:
        members = _members(archive)
        files = {"/".join(parts).lower(): info for info, parts in members if not info.is_dir()}
        manifest_info = files.get(MANIFEST_NAME)
        if manifest_info is None:
            nested = next((name for name in files if name.endswith("/" + MANIFEST_NAME)), None)
            hint = f" It is inside {nested.rsplit('/', 1)[0]}/; zip that folder's contents instead." if nested else ""
            raise PackageError(f"module.toml must be at the top level of the package.{hint}")
        if manifest_info.file_size > MAX_MANIFEST_BYTES:
            raise PackageError("module.toml is too large.")
        try:
            manifest = parse_manifest(archive.read(manifest_info).decode("utf-8"))
        except (ManifestError, UnicodeDecodeError, zipfile.BadZipFile, OSError) as error:
            raise PackageError(f"module.toml: {error}") from error
        if not manifest.packaged_program:
            raise PackageError("run.program must be a file inside the package, not an absolute path.")
        program = "/".join(_parts(manifest.program)).lower()
        if program not in files:
            raise PackageError(f"The package does not contain its program {manifest.program!r}.")
        return manifest


def extract_package(package: Path, root: Path) -> Path:
    """Extract into a hidden staging folder under ``root``; the caller swaps it into place."""
    staging = root / f".staging-{uuid4().hex}"
    try:
        staging.mkdir(parents=True)
        with _open(package) as archive:
            for info, parts in _members(archive):
                target = staging.joinpath(*parts)
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as source, open(target, "xb") as destination:
                    shutil.copyfileobj(source, destination, 1024 * 1024)
    except (OSError, zipfile.BadZipFile) as error:
        shutil.rmtree(staging, ignore_errors=True)
        raise PackageError(f"Could not extract {package.name}: {error}") from error
    except PackageError:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return staging
