"""The optional systemd server updater. Never import the checkout or run commands supplied by the API."""

import http.client
import json
import logging
import os
from pathlib import Path
import re
import ssl
import stat
import subprocess
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import UUID

CODE = Path("/opt/open-erp/code")
REQUEST = Path("/run/open-erp-retry/open-erp-update")
PAUSED = Path("/run/open-erp-update/paused")
STATUS = Path("/var/lib/open-erp-update/status.json")
RECORDS = Path("/var/lib/open-erp-backup-status")
API = "open-erp-api.service"
BACKUP = "open-erp-backup.service"
REPOSITORY = "https://github.com/tjd10684-bit/Open-ERP-DEV.git"
DOWNLOADS = "https://github.com/tjd10684-bit/Open-ERP-Downloads"
LATEST = "https://api.github.com/repos/tjd10684-bit/Open-ERP-Downloads/releases/latest"
VERSION = r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}"


class ManualUpdate(Exception):
    """A known reason to leave the installation alone, safe to show on the desktop."""


def git(*args):
    return subprocess.run(
        ["/usr/bin/git", "--no-pager", "-C", CODE, *args], text=True, stdout=subprocess.PIPE,
        stdin=subprocess.DEVNULL, check=True, timeout=120,
    ).stdout.strip()


def get(url, limit):
    with urlopen(Request(url, headers={"User-Agent": "Open-ERP-Server-Updater"}), timeout=15) as response:
        final = urlsplit(response.url)
        if final.scheme != "https" or final.hostname not in (
            "api.github.com", "github.com", "release-assets.githubusercontent.com",
        ):
            raise ValueError("Unexpected release host.")
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Release response too large.")
    return data.decode("utf-8")


def release():
    data = json.loads(get(LATEST, 256 * 1024))
    if not isinstance(data, dict) or data.get("draft") is not False or data.get("prerelease") is not False:
        raise ValueError("Expected a published stable release.")
    tag = data.get("tag_name")
    if (not isinstance(tag, str) or not re.fullmatch("v" + VERSION, tag)
            or data.get("html_url") != f"{DOWNLOADS}/releases/tag/{tag}"):
        raise ValueError("Invalid release tag or repository.")
    version = tag[1:]
    assets = data.get("assets")
    if not isinstance(assets, list):
        raise ValueError("Missing release assets.")
    base = f"{DOWNLOADS}/releases/download/{tag}/"
    names = [item["name"] for item in assets if isinstance(item, dict) and item.get("state") == "uploaded"
             and isinstance(item.get("name"), str) and item.get("browser_download_url") == base + item["name"]
             and isinstance(item.get("size"), int) and item["size"] > 0]
    labels = [name for name in names if name.startswith("OpenERP-contract-")]
    required = {f"OpenERP-Setup-{version}.exe", f"OpenERP-{version}-source.zip", "SHA256SUMS.txt"}
    if not required.issubset(names) or len(labels) != 1:
        raise ManualUpdate("The published release is incomplete or has no unique contract label.")
    label = re.fullmatch(r"OpenERP-contract-([1-9][0-9]{0,8})\.txt", labels[0])
    if not label:
        raise ManualUpdate("The release contract label is invalid.")
    return version, int(label[1]), base + labels[0]


def source_info(revision):
    # Read declarations as data. Neither an installed nor a proposed release runs as the updater.
    version = git("show", f"{revision}:packages/master-front-end/src/master_front_end/__init__.py")
    contract = git("show", f"{revision}:packages/erp-api/src/erp_api/compatibility.py")
    numbers = re.findall(r'^__version__ = "(' + VERSION + r')"$', version, re.MULTILINE)
    current = re.findall(r"^CONTRACT = ([1-9][0-9]*)$", contract, re.MULTILINE)
    oldest = re.findall(r"^OLDEST_CLIENT_CONTRACT = ([1-9][0-9]*)$", contract, re.MULTILINE)
    if not len(numbers) == len(current) == len(oldest) == 1:
        raise ManualUpdate("Cannot verify the release and desktop compatibility. Update manually.")
    return numbers[0], int(current[0]), int(oldest[0])


def require_clean(revision):
    if git("rev-parse", "HEAD") != revision or git("status", "--porcelain"):
        raise ManualUpdate("The server checkout changed or contains local edits. Review it on the server.")


def candidate(installed, revision, version, contract, label_url):
    if tuple(map(int, version.split("."))) <= tuple(map(int, installed[0].split("."))):
        return None
    if contract != installed[1]:
        raise ManualUpdate("This release uses a different desktop contract. Plan a coordinated update.")
    label = get(label_url, 1024).splitlines()
    if (len(label) != 2 or label[0] != f"Open ERP {version} uses server contract {contract}."
            or not re.fullmatch(r"Source commit: [0-9a-f]{40}", label[1])):
        raise ManualUpdate("This release does not identify the exact server source. Update manually.")
    commit = label[1].split()[-1]
    ref = f"refs/tags/v{version}"
    git("fetch", "--no-tags", "--no-recurse-submodules", REPOSITORY, f"{ref}:{ref}")
    if git("rev-parse", "--verify", ref + "^{commit}") != commit:
        raise ManualUpdate("The source tag does not match the published release.")
    if git("merge-base", revision, commit) != revision:
        raise ManualUpdate("The published release does not follow the installed revision.")
    if source_info(commit) != (version, *installed[1:]):
        raise ManualUpdate("The release version or desktop compatibility range changed. Update manually.")
    # The Linux kit installs all server packages in editable mode. Never run downloaded install
    # scripts as root, change site settings, or silently skip a service or dependency change.
    if git("diff", "--name-only", "--no-renames", revision, commit, "--",
           "packaging/linux", ":(glob)**/pyproject.toml"):
        raise ManualUpdate("Linux services, monitoring rules or package requirements changed. Update manually.")
    return commit


def systemctl(*args):
    return subprocess.run(
        ["/usr/bin/systemctl", "--no-pager", *args], text=True, stdout=subprocess.PIPE,
        stdin=subprocess.DEVNULL, check=True,
    ).stdout.strip()


def verify_api(installed):
    authority = os.environ.get("OPEN_ERP_CA_CERTIFICATE") or "/etc/open-erp/tls/shop-ca.crt"
    context = ssl.create_default_context(cafile=authority)
    host, port = os.environ["OPEN_ERP_PILOT_HOST"], int(os.environ["OPEN_ERP_PORT"])
    deadline = time.monotonic() + 60
    while True:
        connection = http.client.HTTPSConnection(host, port, timeout=5, context=context)
        try:
            connection.request("GET", "/v1/compatibility")
            reply = connection.getresponse()
            data = json.loads(reply.read(1024))
            if (reply.status != 200 or not isinstance(data, dict) or data.get("api_version") != "1"
                    or (data.get("contract"), data.get("oldest_client_contract")) != installed[1:]):
                raise ValueError("Unexpected HTTPS compatibility response.")
            systemctl("is-active", "--quiet", API)
            return
        except (ConnectionError, TimeoutError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)
        finally:
            connection.close()


def backup_stamp(workspace, event):
    try:
        info = (RECORDS / f"{workspace}.open-erp-backup.{event}").lstat()
    except FileNotFoundError:
        return 0
    if not stat.S_ISREG(info.st_mode) or info.st_size:
        raise ValueError("Invalid paired backup record.")
    return info.st_mtime_ns


def install(installed, revision, commit):
    workspace = str(UUID(os.environ["OPEN_ERP_MONITOR_WORKSPACE"]))
    dropins = systemctl("show", "-p", "DropInPaths", "--value", BACKUP).split()
    if not all(f"/etc/systemd/system/{BACKUP}.d/{name}.conf" in dropins
               for name in ("workspace-backup", "backup-status")):
        raise ManualUpdate("Set up the monitored database-and-documents backup first.")
    verify_api(installed)
    require_clean(revision)
    if systemctl("show", "-p", "ActiveState", "--value", BACKUP) != "inactive":
        raise ManualUpdate("The backup service is busy or needs attention. Check Backup Status first.")
    # Stop first so the paired backup's normal resume hook leaves the API down through checkout.
    try:
        systemctl("stop", API)
        before = max(backup_stamp(workspace, "attempt"), backup_stamp(workspace, "verified"))
        systemctl("start", BACKUP)
        if not before < backup_stamp(workspace, "attempt") <= backup_stamp(workspace, "verified"):
            raise RuntimeError("No fresh verified paired backup.")
        if systemctl("show", "-p", "ActiveState", "--value", API) != "inactive":
            raise RuntimeError("API restarted during backup.")
        require_clean(revision)
        git("switch", "--detach", "--no-overwrite-ignore", commit)
        require_clean(commit)
    finally:
        # A failed backup must not strand the old service. Never rewind a database once a
        # newer server may have opened it, and never start a partially switched checkout.
        head = git("rev-parse", "HEAD")
        if head in (revision, commit) and not git("status", "--porcelain"):
            systemctl("start", API)
    verify_api(installed)


def request():
    descriptor = os.open(REQUEST, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 128:
            raise ValueError("Invalid update request.")
        approval = stream.read(128).decode("ascii")
        if approval:
            if not re.fullmatch(VERSION + " [0-9a-f]{40}", approval):
                raise ValueError("Invalid update approval.")
            # Keep admission closed even through a slow fetch and the API's runtime directory
            # being removed at shutdown. systemd removes this separate directory on every exit.
            PAUSED.touch(exist_ok=False)
        if not 0 <= time.time() - info.st_mtime <= 120:
            raise ValueError("Invalid or expired update request.")
        return approval


def report(state, message, installed=None, available=None, commit=None):
    data = dict(state=state, message=message, installed=installed, available=available, commit=commit,
                updated_at=datetime.now(timezone.utc).isoformat())
    temporary = STATUS.with_suffix(".tmp")
    temporary.write_text(json.dumps(data) + "\n", encoding="utf-8")
    temporary.replace(STATUS)


def main():
    current = available = None
    step = "check the installed server"
    try:
        approval = request()
        revision = git("rev-parse", "HEAD")
        installed = source_info(revision)
        current = installed[0]
        require_clean(revision)
        if git("rev-parse", "--verify", f"refs/tags/v{current}^{{commit}}") != revision:
            raise ManualUpdate("The server is not on its published release tag.")
        step = "verify the latest published release"
        available, contract, url = release()
        commit = candidate(installed, revision, available, contract, url)
        if not approval:
            if commit:
                report("ready", "Current desktops stay compatible. Installation requires a verified backup "
                       "of the database and documents.", current, available, commit)
            else:
                report("current", "No newer published release.", current, available)
            return
        previous = json.loads(STATUS.read_text(encoding="utf-8"))
        if (not commit or approval != f"{available} {commit}" or not isinstance(previous, dict)
                or previous.get("state") != "ready"
                or (previous.get("installed"), previous.get("available"), previous.get("commit"))
                != (current, available, commit) or not 0 <= time.time() - STATUS.stat().st_mtime <= 1800):
            raise ManualUpdate("The reviewed release changed or expired. Check for updates again.")
        step = "back up, switch releases and verify HTTPS"
        report("installing", "Updating Open ERP. Sign back in after the server restarts.", current, available)
        install(installed, revision, commit)
        report("installed", "Paired backup and updated server verified.", available, available)
    except ManualUpdate as error:
        report("manual", str(error), current, available)
    except (OSError, subprocess.SubprocessError, http.client.HTTPException, KeyError, ValueError, RuntimeError):
        logging.exception("Could not %s", step)
        report("failed", f"Could not {step}. Check the open-erp-update service log on the server.", available=available)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
