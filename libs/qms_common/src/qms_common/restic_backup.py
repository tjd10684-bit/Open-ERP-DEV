"""Local Restic provider for paired Open ERP server backups."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

from .database import DatabaseError


class ResticBackup:
    def __init__(self, workspace: str, documents: Path, dumps: Path) -> None:
        self.scope = f"open-erp-{workspace}"
        self.executable = os.environ.get("OPEN_ERP_RESTIC", "restic")
        repo = Path(os.environ.get("RESTIC_REPOSITORY", ""))
        password = Path(os.environ.get("RESTIC_PASSWORD_FILE", ""))
        if not repo.is_absolute() or not (repo / "config").is_file():
            raise DatabaseError("Set RESTIC_REPOSITORY to an initialized, local Restic repository.")
        if not password.is_absolute() or not password.is_file():
            raise DatabaseError("Set RESTIC_PASSWORD_FILE to a private password file.")
        if repo.resolve(strict=True) != repo or (repo / "config").is_symlink() or password.resolve(strict=True) != password:
            raise DatabaseError("Use direct paths for the Restic repository and password file, not links.")
        self.repository = repo
        self.password_file = password
        for location in (documents, dumps, self.repository):
            if self.password_file.is_relative_to(location):
                raise DatabaseError("Keep the Restic password outside the documents, dumps and repository.")
        for location in (documents, dumps):
            if location.is_relative_to(self.repository) or self.repository.is_relative_to(location):
                raise DatabaseError("The Restic repository must be separate from the documents and dumps.")

    def _run(self, *arguments: str, cwd: Path | None = None) -> str:
        # Do not inherit another repository, password command or repository-wide retention filters.
        environment = {
            key: value for key, value in os.environ.items()
            if not key.upper().startswith("RESTIC_") and key.upper() != "PGPASSWORD"
        }
        result = subprocess.run(
            [self.executable, "--repo", str(self.repository), "--password-file", str(self.password_file),
             "--json", "--quiet", "--no-cache", *arguments],
            cwd=cwd, env=environment, stdin=subprocess.DEVNULL, capture_output=True,
            encoding="utf-8", errors="replace", timeout=3600,
        )
        if result.returncode:
            # Exit 3 can leave a partial snapshot. Never treat it as a recovery point.
            raise DatabaseError(
                f"Restic {arguments[0]} failed (exit {result.returncode}): {result.stderr.strip()}"
            )
        return result.stdout

    @staticmethod
    def _snapshot_id(output: str, field: str, previous: str | None = None) -> str:
        for line in output.splitlines():
            message = json.loads(line)
            if not isinstance(message, dict) or message.get("old_snapshot_id") != previous:
                continue
            value = message.get(field)
            if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value):
                return value
        raise DatabaseError(f"Restic did not report a valid {field}. Check the installed version.")

    def preflight(self) -> None:
        self._run("cat", "config")

    def capture(self, base: Path, paths: tuple[Path, ...]) -> str:
        output = self._run(
            "backup", "--host", self.scope, "--group-by", "host", "--tag", f"{self.scope}-pending",
            "--", *(str(path.relative_to(base)) for path in paths), cwd=base,
        )
        return self._snapshot_id(output, "snapshot_id")

    def restore(self, snapshot: str, destination: Path) -> None:
        if not re.fullmatch(r"[0-9a-f]{64}", snapshot):
            raise DatabaseError("A full Restic snapshot ID is required for verification.")
        if destination.exists() or destination.is_symlink():
            raise DatabaseError("Restore only to a new scratch folder.")
        self._run("restore", snapshot, "--verify", "--target", str(destination))
        self._run("check")

    def confirm(self, snapshot: str) -> str:
        # Changing tags creates a new snapshot ID. Only this ID belongs in the recovery log.
        output = self._run("tag", "--set", self.scope, snapshot)
        return self._snapshot_id(output, "new_snapshot_id", snapshot)

    def retain(self, days: int) -> None:
        # Each dump has a different filename, so the default grouping by paths would keep every run.
        self._run("forget", "--host", self.scope, "--tag", self.scope, "--group-by", "tags",
                  "--keep-daily", str(days), "--prune")
