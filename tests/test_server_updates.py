"""Exercise the standalone Linux updater with actual local Git tags, not a live server or release site."""

from http.client import HTTPException
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import uuid4

import pytest

from erp_api import backup_status, server_updates

KIT = Path(__file__).resolve().parents[1] / "packaging" / "linux"


@pytest.fixture
def updater(tmp_path, monkeypatch):
    # TemporaryDirectory can remove Git's read-only objects on Windows before the runner cleans up.
    with TemporaryDirectory(dir=tmp_path) as folder:
        yield _make_updater(Path(folder), monkeypatch)


def _make_updater(tmp_path, monkeypatch):
    worker = runpy.run_path(str(KIT / "update-server.py"))["main"].__globals__
    watcher = (KIT / "open-erp-retry@.path").read_text().replace("%i", "update")
    unit = (KIT / "open-erp-update.service").read_text()
    assert f"PathExists={worker['REQUEST'].as_posix()}\n" in watcher and "Unit=open-erp-update.service" in watcher
    assert f"ExecStopPost=/usr/bin/rm -f {worker['REQUEST'].as_posix()}\n" in unit
    assert worker["REQUEST"] == backup_status.request_file("open-erp-update")
    assert worker["STATUS"] == server_updates._STATUS and worker["PAUSED"] == server_updates._PAUSED
    source, code = tmp_path / "source", tmp_path / "code"
    source.mkdir()
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(folder, *args):
        return subprocess.run(
            ["git", "--no-pager", "-C", folder, "-c", "user.name=Fixture", "-c", "user.email=test@example.org", *args],
            check=True, stdout=subprocess.PIPE, text=True, timeout=30,
        ).stdout.strip()

    host = SimpleNamespace(events=[], failure=None, running=True, code=code, source=source)
    version_file = source / "packages" / "master-front-end" / "src" / "master_front_end" / "__init__.py"
    contract_file = source / "packages" / "erp-api" / "src" / "erp_api" / "compatibility.py"
    for path in (version_file, contract_file):
        path.parent.mkdir(parents=True)

    def publish(version, *, contract=2, oldest=2):
        version_file.write_text(f'__version__ = "{version}"\n')
        contract_file.write_text(f"CONTRACT = {contract}\nOLDEST_CLIENT_CONTRACT = {oldest}\n")
        git(source, "add", ".")
        git(source, "commit", "-qm", version)
        git(source, "tag", "-a", f"v{version}", "-m", f"Open ERP {version}")
        host.pin = git(source, "rev-parse", "HEAD")
        host.label = f"Open ERP {version} uses server contract {contract}.\nSource commit: {host.pin}\n"
        names = [f"OpenERP-Setup-{version}.exe", f"OpenERP-{version}-source.zip", "SHA256SUMS.txt",
                 f"OpenERP-contract-{contract}.txt"]
        base = f"{worker['DOWNLOADS']}/releases"
        host.release = dict(draft=False, prerelease=False, tag_name=f"v{version}", html_url=f"{base}/tag/v{version}",
                            assets=[dict(name=name, size=100, state="uploaded",
                                         browser_download_url=f"{base}/download/v{version}/{name}") for name in names])

    git(source, "init", "-q")
    publish("1.0.0")
    git(tmp_path, "clone", "-q", str(source), str(code))
    host.original = host.pin
    host.publish = publish
    host.head = lambda: git(code, "rev-parse", "HEAD")
    workspace = str(uuid4())
    attempt = tmp_path / f"{workspace}.open-erp-backup.attempt"
    verified = tmp_path / f"{workspace}.open-erp-backup.verified"
    verified.touch()
    os.utime(verified, (1000, 1000))
    monkeypatch.setenv("OPEN_ERP_MONITOR_WORKSPACE", workspace)
    monkeypatch.setenv("OPEN_ERP_PILOT_HOST", "shop.example")
    monkeypatch.setenv("OPEN_ERP_PORT", "8443")
    monkeypatch.setenv("OPEN_ERP_CA_CERTIFICATE", "shop-ca.crt")
    for flag in ("O_NOFOLLOW", "O_NONBLOCK"):
        if not hasattr(os, flag):  # Git for Windows test machine; not used for symlink tests.
            monkeypatch.setattr(os, flag, 0, raising=False)

    def urlopen(request, timeout):
        assert request.full_url in (worker["LATEST"], host.release["assets"][-1]["browser_download_url"])
        data = json.dumps(host.release) if request.full_url == worker["LATEST"] else host.label
        response = io.BytesIO(data.encode())
        response.url = request.full_url
        return response

    def systemctl(action, *args):
        name = args[-1]
        if action == "show":
            if args[1] == "DropInPaths":
                return " ".join(f"/etc/systemd/system/{name}.d/{file}.conf"
                                for file in ("workspace-backup", "backup-status"))
            return "active" if name == worker["API"] and host.running else "inactive"
        if action == "is-active":
            assert name == worker["API"] and host.running
        elif name == worker["BACKUP"]:
            assert action == "start" and not host.running and host.head() == host.original
            host.events.append("backup")
            attempt.touch()
            if host.failure == "backup":
                raise subprocess.CalledProcessError(1, "backup")
            if host.failure != "stale":
                verified.touch()
        else:
            assert name == worker["API"] and worker["PAUSED"].exists()
            host.events.append(action)
            host.running = action == "start"
            if not host.running:
                worker["REQUEST"].unlink()

    class HTTPS:
        def __init__(self, name, port, *, timeout, context):
            assert (name, port, context) == ("shop.example", 8443, "shop-ca.crt")

        def request(self, method, path):
            assert (method, path) == ("GET", "/v1/compatibility") and host.running
            host.events.append("verify")

        def getresponse(self):
            wrong = host.failure == "restart" and "start" in host.events
            data = dict(api_version="1", contract=3 if wrong else 2, oldest_client_contract=2)
            return SimpleNamespace(status=200, read=lambda limit: json.dumps(data).encode())

        def close(self):
            pass

    signal = tmp_path / "open-erp-update"
    worker.update(CODE=code, REPOSITORY=str(source), STATUS=tmp_path / "status.json", PAUSED=tmp_path / "paused",
                  RECORDS=tmp_path, REQUEST=signal, urlopen=urlopen, systemctl=systemctl,
                  git=lambda *args: git(code, *args), ssl=SimpleNamespace(create_default_context=lambda cafile: cafile),
                  http=SimpleNamespace(client=SimpleNamespace(HTTPSConnection=HTTPS, HTTPException=HTTPException)))

    def run(approval="", *, expired=False):
        signal.write_bytes(approval.encode())
        if expired:
            os.utime(signal, (1000, 1000))
        code = worker["main"]()
        signal.unlink(missing_ok=True)
        worker["PAUSED"].unlink(missing_ok=True)
        result = server_updates.ServerUpdate.model_validate_json(worker["STATUS"].read_bytes())
        assert (code == 1) == (result.state == "failed")
        return result

    host.run = run
    return host


def test_update_checks_never_install_and_only_the_reviewed_release_is_activated(updater):
    assert updater.run().state == "current"
    updater.publish("1.0.1")
    offer = updater.run()
    assert (offer.state, offer.installed, offer.available, offer.commit) == ("ready", "1.0.0", "1.0.1", updater.pin)
    assert not updater.events and updater.head() == updater.original
    result = updater.run(f"{offer.available} {offer.commit}")
    assert result.state == "installed" and result.installed == "1.0.1" and updater.head() == updater.pin
    assert updater.events == ["verify", "stop", "backup", "start", "verify"]
    assert updater.run(f"{offer.available} {offer.commit}").state == "manual"
    assert updater.events.count("stop") == 1


@pytest.mark.parametrize("failure", ["backup", "stale", "restart"])
def test_update_needs_a_fresh_verified_pair_and_a_verified_restart(updater, failure):
    updater.publish("1.0.1")
    offer = updater.run()
    updater.failure = failure
    assert updater.run(f"{offer.available} {offer.commit}").state == "failed"
    assert updater.running
    if failure == "restart":  # The new code may already have opened the database.
        assert updater.head() == updater.pin and updater.events[-1] == "verify"
    else:
        assert updater.head() == updater.original and updater.events[-2:] == ["backup", "start"]


def test_update_rechecks_release_provenance_and_rejects_unpublished_or_stale_targets(updater):
    updater.publish("1.0.1")
    for flag in ("draft", "prerelease"):
        updater.release[flag] = True
        assert updater.run().state == "failed"
        updater.release[flag] = False
    label = updater.label
    updater.label = label.splitlines()[0]
    assert updater.run().state == "manual"
    updater.label = label.replace(updater.pin, updater.original)
    assert "tag" in updater.run().message
    updater.label = label
    offer = updater.run()
    approval = f"{offer.available} {offer.commit}"
    assert updater.run(approval, expired=True).state == "failed"
    assert updater.run().state == "ready"
    updater.publish("1.0.2")
    assert "changed or expired" in updater.run(approval).message
    assert not updater.events and updater.head() == updater.original


def test_update_requires_unchanged_desktop_range_clean_code_and_same_linux_kit(updater):
    updater.publish("1.1.0", contract=3)
    assert "different desktop contract" in updater.run().message
    updater.publish("1.2.0", oldest=1)
    assert "compatibility range" in updater.run().message
    (updater.source / "pyproject.toml").write_text("[project]\n")
    updater.publish("1.3.0")
    assert "package requirements" in updater.run().message
    (updater.code / "shop-settings.txt").write_text("local change")
    assert "local edits" in updater.run().message
    assert not updater.events and updater.head() == updater.original
