"""``module.toml``: what a module is and how Open ERP starts its helper program."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import tomllib

PROTOCOL_VERSION = 1
MANIFEST_NAME = "module.toml"
MAX_MANIFEST_BYTES = 64 * 1024
SUPPORTED_KINDS = ("measurement",)
_ID = re.compile(r"^[a-z0-9](?:[a-z0-9._-]{0,62}[a-z0-9])?$")
_VERSION = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+-]{0,39}$")
_REPOSITORY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_][A-Za-z0-9._-]{0,99}$")
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{n}" for n in range(1, 10)), *(f"lpt{n}" for n in range(1, 10))}


class ManifestError(ValueError):
    """The manifest is missing or does not describe a module Open ERP can start."""


@dataclass(frozen=True)
class ModuleManifest:
    module_id: str
    name: str
    version: str
    publisher: str
    protocol: int
    kind: str
    program: str
    args: tuple[str, ...] = ()
    description: str = ""
    update_repository: str = ""

    @property
    def packaged_program(self) -> bool:
        """True when the program ships inside the module folder (required for packages)."""
        return not Path(self.program).is_absolute()

    def program_path(self, folder: Path) -> Path:
        program = Path(self.program)
        return program if program.is_absolute() else folder / program

    def incompatibility(self) -> str:
        """Why this Open ERP cannot run the module, or an empty string."""
        if self.protocol != PROTOCOL_VERSION:
            newer = "a newer" if self.protocol > PROTOCOL_VERSION else "an older"
            return f"Needs {newer} Open ERP (module protocol {self.protocol}; this Open ERP uses {PROTOCOL_VERSION})."
        if self.kind not in SUPPORTED_KINDS:
            return f"This Open ERP does not support {self.kind!r} modules."
        return ""


def _text(table: dict, key: str, limit: int, *, required: bool = True) -> str:
    value = table.get(key, "")
    if not isinstance(value, str):
        raise ManifestError(f"{key} must be text.")
    value = value.strip()
    if required and not value:
        raise ManifestError(f"{key} is required.")
    if len(value) > limit or any(ord(character) < 32 for character in value):
        raise ManifestError(f"{key} must be at most {limit} printable characters.")
    return value


def valid_module_id(module_id: object) -> bool:
    return (
        isinstance(module_id, str) and bool(_ID.match(module_id))
        and module_id.split(".", 1)[0] not in _RESERVED
    )


def parse_manifest(text: str) -> ModuleManifest:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ManifestError(f"module.toml is not valid TOML: {error}") from error
    module_id = data.get("id")
    if not valid_module_id(module_id):
        raise ManifestError(
            "id must be 1-64 lowercase letters, digits, '.', '_' or '-', starting and ending with a "
            "letter or digit, and must not be a reserved Windows name."
        )
    protocol = data.get("protocol")
    if type(protocol) is not int or protocol < 1:
        raise ManifestError("protocol must be a positive whole number.")
    version = _text(data, "version", 40)
    if not _VERSION.match(version):
        raise ManifestError("version may use letters, digits, '.', '+' and '-' only.")
    run = data.get("run")
    if not isinstance(run, dict):
        raise ManifestError("A [run] table with the helper program is required.")
    program = _text(run, "program", 260)
    path = Path(program)
    if not path.is_absolute() and (path.anchor or ".." in path.parts):
        raise ManifestError("run.program must be inside the module folder or an absolute path.")
    args = run.get("args", [])
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        raise ManifestError("run.args must be a list of text values.")
    repository = _text(data, "update_repository", 140, required=False)
    if repository and not _REPOSITORY.match(repository):
        raise ManifestError('update_repository must be a GitHub repository written as "owner/name".')
    return ModuleManifest(
        module_id=module_id, name=_text(data, "name", 80), version=version,
        publisher=_text(data, "publisher", 80), protocol=protocol, kind=_text(data, "kind", 40),
        program=program, args=tuple(args), description=_text(data, "description", 500, required=False),
        update_repository=repository,
    )


def load_manifest(folder: Path) -> ModuleManifest:
    path = folder / MANIFEST_NAME
    try:
        if path.stat().st_size > MAX_MANIFEST_BYTES:
            raise ManifestError("module.toml is too large.")
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as error:
        raise ManifestError("module.toml is missing.") from error
    except (OSError, UnicodeDecodeError) as error:
        raise ManifestError(f"module.toml could not be read: {error}") from error
    return parse_manifest(text)
