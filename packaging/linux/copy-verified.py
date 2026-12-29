"""Copy retained, verified Restic snapshots to a separately initialized rclone repository."""

import argparse
import json
import os
import re
import stat
import subprocess
from pathlib import Path
from uuid import UUID


class TransferError(RuntimeError):
    """The off-site copy could not be confirmed."""


def check_private_mode(name: str, path: Path, *, mode: int, uid: int) -> None:
    if not mode & 0o077:
        return
    # LoadCredential can grant just the service user a read ACL. Its mask appears as 0440.
    key = {"RESTIC_PASSWORD_FILE": "local-key", "OPEN_ERP_OFFSITE_PASSWORD_FILE": "remote-key"}.get(name)
    if (mode == 0o440 and uid == 0 and path.name == key
            and path.parent.parent == Path("/run/credentials") and path.parent.suffix == ".service"
            and str(path.parent) == os.environ.get("CREDENTIALS_DIRECTORY")):
        return
    raise TransferError(f"Remove group and other access to {name}.")


def private_file(name: str) -> Path:
    path = Path(os.environ.get(name, ""))
    if not path.is_absolute() or not path.is_file() or path.resolve(strict=True) != path:
        raise TransferError(f"Set {name} to an existing private file.")
    if os.name == "posix":
        info = path.stat()
        check_private_mode(name, path, mode=stat.S_IMODE(info.st_mode), uid=info.st_uid)
    return path


def copy_verified(workspace: UUID) -> None:
    monitored = os.environ.get("OPEN_ERP_MONITOR_WORKSPACE")
    if monitored is not None and monitored != str(workspace):
        raise TransferError("The monitored workspace must match the off-site workspace.")
    if monitored is not None and os.environ.get("OPEN_ERP_MONITOR_OFFSITE") != "1":
        raise TransferError("The monitored off-site job is not enabled.")
    scope = f"open-erp-{workspace}"
    source = Path(os.environ.get("RESTIC_REPOSITORY", ""))
    destination = os.environ.get("OPEN_ERP_OFFSITE_REPOSITORY", "")
    if not source.is_absolute() or not (source / "config").is_file() or source.resolve() != source:
        raise TransferError("Expected an initialized local RESTIC_REPOSITORY.")
    if not re.fullmatch(r"rclone:[\w-]+:[\w-]+", destination):
        raise TransferError("Set OPEN_ERP_OFFSITE_REPOSITORY to rclone:remote:dedicated-folder.")
    local_key = private_file("RESTIC_PASSWORD_FILE")
    remote_key = private_file("OPEN_ERP_OFFSITE_PASSWORD_FILE")
    config = private_file("RCLONE_CONFIG")
    if local_key.read_bytes().strip() == remote_key.read_bytes().strip():
        raise TransferError("Use an independent off-site repository password.")
    environment = {k: v for k, v in os.environ.items()
                   if not k.upper().startswith(("RESTIC_", "RCLONE_")) and k.upper() != "PGPASSWORD"}
    environment["RCLONE_CONFIG"] = str(config)
    executable = os.environ.get("OPEN_ERP_RESTIC", "restic")

    def run(command: str, *args: str, local: bool = False) -> str:
        location, key = (str(source), local_key) if local else (destination, remote_key)
        result = subprocess.run(
            [executable, "--no-cache", "--quiet", "--json", "--repo", location,
             "--password-file", str(key), command, *args],
            stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
            env=environment, timeout=3600,
        )
        if result.returncode:
            # Cloud backend diagnostics can include authorization URLs. Never journal them.
            side = "local" if local else "off-site"
            raise TransferError(f"Restic {side} {command} failed (exit {result.returncode}). "
                                "Check connectivity, repository access, credentials and available space.")
        return result.stdout

    def snapshots(*, local: bool) -> dict[tuple[str, str, str], str]:
        items = json.loads(run("snapshots", "--host", scope, "--tag", scope, local=local))
        if not isinstance(items, list):
            raise TransferError("Unexpected Restic snapshot list.")
        points = {}
        for item in items:
            if not isinstance(item, dict) or item.get("hostname") != scope or item.get("tags") != [scope]:
                raise TransferError("Unexpected workspace or tags in the verified snapshot list.")
            # Both 'tag' and 'copy' change the ID but preserve the earliest original ID.
            snapshot = item.get("id")
            origin, tree, when = item.get("original", snapshot), item.get("tree"), item.get("time")
            if not all(isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value)
                       for value in (snapshot, origin, tree)) or not isinstance(when, str) or not when:
                raise TransferError("Incomplete Restic snapshot identity.")
            points[origin, tree, when] = snapshot
        return points

    retained = snapshots(local=True)
    if not retained:
        raise TransferError("No verified local snapshots for the selected workspace.")
    copied = snapshots(local=False)
    missing = [snapshot for point, snapshot in retained.items() if point not in copied]
    if missing:
        run("copy", "--from-repo", str(source), "--from-password-file", str(local_key), *missing)
        copied = snapshots(local=False)
    if retained.keys() - copied.keys():
        raise TransferError("Some verified recovery points are missing or different off-site.")
    run("check")
    print(f"Off-site repository check passed: {len(retained)} matching points, {len(missing)} newly copied.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=UUID, help="Workspace UUID from the verified local tag.")
    try:
        copy_verified(parser.parse_args().workspace)
    except (TransferError, OSError, subprocess.TimeoutExpired, ValueError) as error:
        parser.exit(1, f"Off-site backup failed: {error}\n")
