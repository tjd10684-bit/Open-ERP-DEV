"""Capture the stopped server's workspace, then verify the exact snapshot after API restart."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol
from uuid import UUID

from .database import WORKSPACE_ID_KEY, Connection, DatabaseError, get_database_target, open_connection
from .database_targets import CredentialStoreError, PostgreSQLTarget
from .document_store import DocumentRootRegistry, DocumentStoreError, file_sha256, is_document_root, read_root_setting
from .postgresql_backup import create_postgresql_snapshot, pg_restore_executable, verify_postgresql_snapshot
from .restic_backup import ResticBackup


class BackupProvider(Protocol):
    """A provider for one workspace. New captures must stay outside verified retention until confirmed."""

    def preflight(self) -> None: ...

    def capture(self, base: Path, paths: tuple[Path, ...]) -> str: ...

    def restore(self, snapshot: str, destination: Path) -> None: ...

    def confirm(self, snapshot: str) -> str: ...

    def retain(self, days: int) -> None: ...


def inventory_entries(
    base: Path, paths: tuple[Path, ...], *, include: Callable[[Path], bool] | None = None,
) -> dict[str, str]:
    """Relative names and SHA-256 hashes, with an empty value for each directory."""
    entries: dict[str, str] = {}

    def visit(path: Path) -> None:
        relative = path.relative_to(base)
        if include is not None and not include(relative):
            return
        if path.is_symlink() or path.resolve(strict=True) != path:
            raise DatabaseError(f"Cannot back up a redirected path: {path}")
        name = relative.as_posix()
        if path.is_dir():
            entries[name] = ""
            for child in path.iterdir():
                visit(child)
        elif path.is_file():
            entries[name] = file_sha256(path)
        else:
            raise DatabaseError(f"Not a regular document or directory: {path}")

    for path in paths:
        for parent in path.relative_to(base).parents:
            if parent != Path("."):
                entries[parent.as_posix()] = ""
        visit(path)
    return entries


def _inventory(base: Path, paths: tuple[Path, ...]) -> str:
    entries = inventory_entries(base, paths)
    return hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()


def capture(provider: BackupProvider, documents: Path, archive: Path, state: Path) -> None:
    """Run while the API is stopped. Include just this dump, never the entire dump history."""
    base = Path(os.path.commonpath((documents, archive.parent)))
    paths = (documents, archive)
    digest = _inventory(base, paths)
    snapshot = provider.capture(base, paths)
    with state.open("x", encoding="utf-8") as stream:
        json.dump({"snapshot": snapshot, "inventory": digest, "archive": archive.name}, stream)
    print(f"Captured {snapshot}. Verification pending.")


def verify(provider: BackupProvider, documents: Path, dumps: Path, state: Path) -> None:
    """Restore outside the live tree. Never promote or prune on a partial or mismatched restore."""
    pending = json.loads(state.read_text(encoding="utf-8"))
    if not isinstance(pending, dict) or not all(isinstance(pending.get(key), str) and pending[key]
                                               for key in ("archive", "snapshot", "inventory")):
        raise DatabaseError("Missing or incomplete pending backup details.")
    archive = pending["archive"]
    if not archive.startswith("open-erp-") or not archive.endswith(".dump") or Path(archive).name != archive:
        raise DatabaseError("Invalid pending database archive name.")
    base = Path(os.path.commonpath((documents, dumps)))
    with TemporaryDirectory(dir=dumps, prefix=".open-erp-verify-") as folder:
        restored = Path(folder) / "workspace"
        provider.restore(pending["snapshot"], restored)
        restored_archive = restored / dumps.relative_to(base) / archive
        if _inventory(restored, tuple(restored.iterdir())) != pending["inventory"]:
            raise DatabaseError("The restored database or documents differ from the captured workspace.")
        verify_postgresql_snapshot(restored_archive)
    verified = provider.confirm(pending["snapshot"])
    print(f"Verified local snapshot {verified}: {archive} and documents. Local verification only.", flush=True)
    provider.retain(14)
    print("Applied local retention: 14 daily recovery points.")


def registered_documents(connection: Connection) -> tuple[str, Path]:
    """Use only the host's registered folder, never a discovered copy with the same root ID."""
    row = connection.execute("SELECT value FROM suite_metadata WHERE key = ?", (WORKSPACE_ID_KEY,)).fetchone()
    setting = read_root_setting(connection)
    if row is None or setting is None:
        raise DatabaseError("This workspace needs an identity and a configured document folder.")
    workspace = str(UUID(str(row[0])))
    root = DocumentRootRegistry().get(setting.root_id)
    if root is None or not root.is_absolute() or not is_document_root(root, setting.root_id):
        raise DatabaseError("The registered document folder is unavailable or its marker does not match.")
    if root.resolve(strict=True) != root:
        raise DatabaseError("Use a direct path for the document folder, not a link.")
    return workspace, root


def _workspace(connection_id: str) -> tuple[PostgreSQLTarget, str, Path, Path]:
    target = get_database_target()
    if not isinstance(target, PostgreSQLTarget) or target.id != connection_id:
        raise DatabaseError("The backup connection must match the API account's selected PostgreSQL database.")
    with open_connection(target) as connection:
        workspace, documents = registered_documents(connection)
    if os.environ.get("OPEN_ERP_MONITOR_WORKSPACE", workspace) != workspace:
        raise DatabaseError("The monitored workspace must match the selected backup database.")
    dumps = Path(os.environ.get("OPEN_ERP_POSTGRES_BACKUP_DIR", "")).expanduser()
    if not dumps.is_absolute() or not dumps.is_dir():
        raise DatabaseError("Set OPEN_ERP_POSTGRES_BACKUP_DIR to the existing database backup directory.")
    if dumps.resolve(strict=True) != dumps:
        raise DatabaseError("Use direct paths for the document and database backup folders, not links.")
    if dumps.is_relative_to(documents) or documents.is_relative_to(dumps):
        raise DatabaseError("Keep the database backup directory separate from the document folder.")
    return target, workspace, documents, dumps


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("preflight", "capture", "verify"))
    parser.add_argument("--connection", required=True, help="Saved PostgreSQL connection ID.")
    args = parser.parse_args()
    try:
        runtime = Path(os.environ.get("RUNTIME_DIRECTORY", ""))
        if not runtime.is_absolute() or not runtime.is_dir() or runtime.resolve(strict=True) != runtime:
            raise DatabaseError("Run through the workspace backup service with its private runtime directory.")
        target, workspace, documents, dumps = _workspace(args.connection)
        state = runtime / f"{workspace}.json"
        if runtime.is_relative_to(documents) or runtime.is_relative_to(dumps):
            raise DatabaseError("Keep the runtime directory outside the documents and dumps.")
        provider: BackupProvider = ResticBackup(workspace, documents, dumps)
        if args.action == "preflight":
            pg_restore_executable()
            provider.preflight()
        elif args.action == "capture":
            archive = create_postgresql_snapshot(target, timeout=1800)
            print(f"Database dump: {archive}")
            capture(provider, documents, archive, state)
        else:
            verify(provider, documents, dumps, state)
    except (DatabaseError, DocumentStoreError, CredentialStoreError, sqlite3.Error, OSError,
            ValueError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f"Workspace backup {args.action} failed: {error}\n")


if __name__ == "__main__":
    main()
