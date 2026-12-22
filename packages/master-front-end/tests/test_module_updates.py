import hashlib
import json
from concurrent.futures import Future
from datetime import datetime, timedelta, timezone
from io import BytesIO
from threading import Event
from types import SimpleNamespace
import zipfile

import pytest

from master_front_end import module_update_dialogs, module_updates, update_dialogs, updates

REPO = "tjd10684-bit/U-wave-module"
MODULE_ID = "mitutoyo-u-wave"
BASE = f"https://github.com/{REPO}/releases/download/v0.1.1/"
PACKAGE_NAME = f"{MODULE_ID}-0.1.1.zip"


def module_toml(**changes):
    values = {"id": MODULE_ID, "name": "Mitutoyo U-WAVE", "version": "0.1.1", "publisher": "Open ERP",
              "update_repository": REPO} | changes
    lines = [f'{key} = "{value}"' for key, value in values.items()]
    return "\n".join([*lines, "protocol = 1", 'kind = "measurement"', "", "[run]", 'program = "helper.exe"', ""])


def package_bytes(**changes):
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("module.toml", module_toml(**changes))
        archive.writestr("helper.exe", "not a program")
    return buffer.getvalue()


def installed(version="0.1.0"):
    return SimpleNamespace(module_id=MODULE_ID, name="Mitutoyo U-WAVE", publisher="Open ERP",
                           version=version, update_repository=REPO)


def release_payload(**changes):
    def asset(name, size=1000):
        return {"name": name, "state": "uploaded", "size": size, "browser_download_url": BASE + name}

    payload = {"tag_name": "v0.1.1", "draft": False, "prerelease": False,
               "html_url": f"https://github.com/{REPO}/releases/tag/v0.1.1",
               "assets": [asset(PACKAGE_NAME), asset("SHA256SUMS.txt", 90)]}
    return payload | changes


def serve(monkeypatch, files):
    requested = []

    def open_url(request, *, timeout):
        requested.append(request.full_url)
        value = files[request.full_url]
        return BytesIO(json.dumps(value).encode() if isinstance(value, dict) else value)

    monkeypatch.setattr(updates, "urlopen", open_url)
    return requested


LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"


def test_newer_stable_release_is_offered(monkeypatch):
    serve(monkeypatch, {LATEST: release_payload()})
    update = module_updates.fetch_module_update(installed())
    assert update.version == "0.1.1" and update.installed_version == "0.1.0"
    assert update.package_url == BASE + PACKAGE_NAME and update.checksums_url == BASE + "SHA256SUMS.txt"
    assert update.package_name == PACKAGE_NAME


@pytest.mark.parametrize("version", ["0.1.1", "0.2.0"])
def test_current_or_newer_installed_module_is_left_alone(monkeypatch, version):
    serve(monkeypatch, {LATEST: release_payload()})
    assert module_updates.fetch_module_update(installed(version)) is None


def test_repository_without_a_stable_release_is_not_an_error(monkeypatch):
    from urllib.error import HTTPError

    def missing(request, *, timeout):
        raise HTTPError(request.full_url, 404, "Not Found", {}, None)

    monkeypatch.setattr(updates, "urlopen", missing)
    assert module_updates.fetch_module_update(installed()) is None


@pytest.mark.parametrize("changes", [
    {"prerelease": True},
    {"draft": True},
    {"tag_name": "latest"},
    {"html_url": "https://example.com/release"},
    {"assets": []},
])
def test_unapproved_release_is_rejected(monkeypatch, changes):
    serve(monkeypatch, {LATEST: release_payload(**changes)})
    with pytest.raises(ValueError):
        module_updates.fetch_module_update(installed())


@pytest.mark.parametrize("change", [
    {"browser_download_url": "https://example.com/" + PACKAGE_NAME},
    {"size": module_updates.MAX_PACKAGE_BYTES + 1},
    {"state": "starter"},
    {"name": "other-0.1.1.zip"},
])
def test_package_asset_must_be_the_approved_file(monkeypatch, change):
    data = release_payload()
    data["assets"][0] = data["assets"][0] | change
    serve(monkeypatch, {LATEST: data})
    with pytest.raises(ValueError, match="does not contain"):
        module_updates.fetch_module_update(installed())


def test_release_without_checksums_is_rejected(monkeypatch):
    data = release_payload()
    data["assets"].pop()
    serve(monkeypatch, {LATEST: data})
    with pytest.raises(ValueError, match="SHA256SUMS"):
        module_updates.fetch_module_update(installed())


def update_for(package):
    return module_updates.ModuleUpdate(
        MODULE_ID, "Mitutoyo U-WAVE", "Open ERP", REPO, "0.1.0", "0.1.1", "page",
        BASE + PACKAGE_NAME, len(package), BASE + "SHA256SUMS.txt",
    )


def serve_package(monkeypatch, package, listed=PACKAGE_NAME):
    digest = hashlib.sha256(package).hexdigest()
    serve(monkeypatch, {BASE + "SHA256SUMS.txt": f"{digest}  {listed}\n".encode(), BASE + PACKAGE_NAME: package})


def test_download_verifies_checksum_and_package_identity(monkeypatch, tmp_path):
    package = package_bytes()
    serve_package(monkeypatch, package)
    path = module_updates.download_package(update_for(package), lambda *a: None, Event(), tmp_path)
    assert path == tmp_path / PACKAGE_NAME and path.read_bytes() == package


@pytest.mark.parametrize("changes", [
    {"id": "other-module"}, {"publisher": "Someone Else"}, {"version": "0.9.9"},
    {"update_repository": "someone/else"},
])
def test_download_rejects_a_package_for_a_different_module(monkeypatch, tmp_path, changes):
    package = package_bytes(**changes)
    serve_package(monkeypatch, package)
    with pytest.raises(ValueError, match="does not match"):
        module_updates.download_package(update_for(package), lambda *a: None, Event(), tmp_path)
    assert not list(tmp_path.iterdir())


def test_download_rejects_tampered_package(monkeypatch, tmp_path):
    package = package_bytes()
    serve(monkeypatch, {
        BASE + "SHA256SUMS.txt": f"{hashlib.sha256(package).hexdigest()}  {PACKAGE_NAME}\n".encode(),
        BASE + PACKAGE_NAME: package[:-1] + b"X",
    })
    with pytest.raises(ValueError, match="SHA-256"):
        module_updates.download_package(update_for(package), lambda *a: None, Event(), tmp_path)
    assert not list(tmp_path.iterdir())


class FakeManager:
    def __init__(self, *statuses, outcome=None):
        self._statuses = list(statuses)
        self.outcome = outcome
        self.installed = []

    def statuses(self):
        return self._statuses

    def install_package(self, package):
        self.installed.append(package)
        future = Future()
        if self.outcome is None:
            future.set_result(None)
        else:
            future.set_exception(self.outcome)
        return future


def test_scan_checks_only_modules_that_name_a_repository_and_reports_failures(monkeypatch):
    plain = SimpleNamespace(module_id="plain", name="Plain", update_repository="")
    broken = SimpleNamespace(module_id="broken", name="Broken", version="1.0.0", update_repository="a/b")
    monkeypatch.setattr(module_updates, "current_manager",
                        lambda create=True: FakeManager(plain, installed(), broken))

    def fetch(status):
        if status.module_id == "broken":
            raise ValueError("offline")
        return update_for(b"x")

    monkeypatch.setattr(module_updates, "fetch_module_update", fetch)
    scan = module_updates.ModuleUpdates().scan()
    assert [u.module_id for u in scan.updates] == [MODULE_ID]
    assert scan.problems == ("Broken: offline",) and scan.checked == 2
    assert "Could not check measurement modules" in scan.note and "Broken: offline" in scan.note


def test_scan_without_modules_or_manager_does_nothing(monkeypatch):
    monkeypatch.setattr(module_updates, "current_manager", lambda create=True: None)
    scan = module_updates.ModuleUpdates().scan()
    assert scan == module_updates.ModuleScan() and scan.note == ""
    assert module_updates.ModuleScan(checked=1).note.endswith("up to date.")


@pytest.fixture
def offer(monkeypatch, tmp_path):
    calls = {"dialogs": [], "downloads": []}
    answers = {"askyesno": True}
    for name in ("showinfo", "showerror", "askyesno"):
        monkeypatch.setattr(update_dialogs.messagebox, name,
                            lambda *args, _n=name, **_k: calls["dialogs"].append((_n, args)) or answers.get(_n))
    package = tmp_path / PACKAGE_NAME
    outcome = {"result": ("done", package)}

    def dialog(_root, release, on_success, on_failure, **options):
        calls["downloads"].append((release, options))
        package.write_bytes(b"zip")
        kind, value = outcome["result"]
        (on_success if kind == "done" else on_failure)(release, value)

    monkeypatch.setattr(update_dialogs, "_DownloadDialog", dialog)
    manager = FakeManager()
    monkeypatch.setattr(module_update_dialogs, "current_manager", lambda create=True: manager)
    return module_update_dialogs.TkModuleUpdates(), calls, answers, outcome, manager, package


def root():
    return SimpleNamespace(after=lambda *_a: None)


def test_declining_downloads_nothing(offer):
    helper, calls, answers, _outcome, manager, _package = offer
    answers["askyesno"] = False
    helper.offer(root(), [update_for(b"x")])
    assert not calls["downloads"] and not manager.installed
    assert "Update now?" in calls["dialogs"][0][1][1] and "0.1.1" in calls["dialogs"][0][1][1]


def test_accepting_downloads_installs_and_removes_the_zip(offer):
    helper, calls, _answers, _outcome, manager, package = offer
    helper.offer(root(), [update_for(b"x")])
    assert manager.installed == [package] and not package.exists()
    assert calls["dialogs"][-1][0] == "showinfo" and "updated to 0.1.1" in calls["dialogs"][-1][1][1]
    assert calls["downloads"][0][1]["total"] == 1 and not helper._active


def test_install_failure_is_reported_and_zip_removed(offer):
    helper, calls, _answers, _outcome, manager, package = offer
    manager.outcome = RuntimeError("did not start")
    helper.offer(root(), [update_for(b"x")])
    assert calls["dialogs"][-1][0] == "showerror" and "did not start" in calls["dialogs"][-1][1][1]
    assert not package.exists() and not helper._active


def test_download_failure_is_reported_and_next_update_is_still_offered(offer):
    helper, calls, _answers, outcome, manager, _package = offer
    outcome["result"] = ("failed", ValueError("SHA-256 check"))
    second = module_updates.ModuleUpdate(**{**update_for(b"x").__dict__, "module_id": "second", "name": "Second"})
    helper.offer(root(), [update_for(b"x"), second])
    errors = [args[1] for name, args in calls["dialogs"] if name == "showerror"]
    assert len(errors) == 2 and "SHA-256 check" in errors[0] and not manager.installed


def test_a_module_already_updating_is_not_offered_again(offer):
    helper, calls, _answers, _outcome, _manager, _package = offer
    helper._active.add(MODULE_ID)
    helper.offer(root(), [update_for(b"x")])
    assert not calls["dialogs"]


def test_download_dialog_runs_a_caller_supplied_download(tmp_path):
    import tkinter as tk

    root = tk.Tk()
    root.withdraw()
    try:
        done, seen = [], []

        def download(progress, cancel):
            progress(5, 10)
            return tmp_path / PACKAGE_NAME

        dialog = update_dialogs._DownloadDialog(
            root, update_for(b"x"), lambda r, p: done.append(p), lambda r, e: done.append(e),
            title="Downloading Module Update", heading="Downloading Mitutoyo U-WAVE 0.1.1...", total=10,
            download=download,
        )
        seen.append((dialog.window.title(), float(dialog.progress["maximum"])))
        for _ in range(100):
            root.update()
            if done:
                break
            root.after(20)
        assert done == [tmp_path / PACKAGE_NAME] and seen == [("Downloading Module Update", 10.0)]
        assert not dialog.window.winfo_exists()
    finally:
        root.destroy()


class FakeRoot:
    def __init__(self):
        self.callbacks = {}
        self.sequence = 0

    def after(self, milliseconds, callback):
        self.sequence += 1
        identity = f"after{self.sequence}"
        self.callbacks[identity] = callback
        return identity

    def after_cancel(self, identity):
        self.callbacks.pop(identity, None)

    def grab_current(self):
        return None

    def tick(self):
        self.callbacks.pop(next(iter(self.callbacks)))()


class ImmediateThread:
    def __init__(self, *, target, **_kwargs):
        self.target = target

    def start(self):
        self.target()


class FakeModules:
    def __init__(self, scan):
        self._scan = scan
        self.offered = []

    def scan(self):
        if isinstance(self._scan, Exception):
            raise self._scan
        return self._scan

    def offer(self, _parent, available):
        self.offered.append(list(available))


@pytest.fixture
def checker(tmp_path, monkeypatch):
    def build(scan, release):
        root_ = FakeRoot()
        modules = FakeModules(scan)
        controller = update_dialogs.UpdateChecker(root_, module_updates=modules)
        monkeypatch.setattr(update_dialogs, "get_config_dir", lambda: tmp_path)
        monkeypatch.setattr(update_dialogs, "Thread", ImmediateThread)
        monkeypatch.setattr(update_dialogs, "__version__", "0.1.8")
        monkeypatch.setattr(update_dialogs, "fetch_latest_release", lambda: release)
        dialogs = []
        for name in ("showinfo", "showwarning", "showerror", "askyesno"):
            monkeypatch.setattr(update_dialogs.messagebox, name,
                                lambda *args, _n=name, **_k: dialogs.append((_n, args)) or False)
        return controller, root_, modules, dialogs

    return build


CURRENT = updates.Release("0.1.8", "unused")


def run(controller, root_, manual):
    controller.check(manual=manual)
    root_.tick()


def test_module_updates_are_offered_when_open_erp_is_current(checker):
    scan = module_updates.ModuleScan((update_for(b"x"),), (), 1)
    controller, root_, modules, dialogs = checker(scan, CURRENT)
    run(controller, root_, manual=True)
    assert modules.offered == [[update_for(b"x")]]
    assert not dialogs  # the module prompt replaces the "up to date" message


def test_module_updates_are_offered_after_declining_an_open_erp_update(checker):
    scan = module_updates.ModuleScan((update_for(b"x"),), (), 1)
    controller, root_, modules, dialogs = checker(scan, updates.Release("0.1.9", "https://page"))
    run(controller, root_, manual=False)
    assert dialogs[0][0] == "askyesno" and modules.offered == [[update_for(b"x")]]


def test_manual_up_to_date_message_reports_module_checks(checker):
    controller, root_, modules, dialogs = checker(module_updates.ModuleScan((), (), 1), CURRENT)
    run(controller, root_, manual=True)
    assert "up to date" in dialogs[-1][1][1] and "Measurement modules are up to date" in dialogs[-1][1][1]
    assert not modules.offered


def test_failed_module_check_is_not_hidden_by_an_up_to_date_message(checker):
    scan = module_updates.ModuleScan((), ("Mitutoyo U-WAVE: offline",), 1)
    controller, root_, _modules, dialogs = checker(scan, CURRENT)
    run(controller, root_, manual=True)
    assert "Mitutoyo U-WAVE: offline" in dialogs[-1][1][1]


def test_automatic_check_stays_quiet_without_updates(checker):
    controller, root_, modules, dialogs = checker(module_updates.ModuleScan((), ("x: offline",), 1), CURRENT)
    run(controller, root_, manual=False)
    assert not dialogs and not modules.offered


def test_unexpected_module_scan_error_does_not_break_open_erp_checks(checker, caplog):
    controller, root_, _modules, dialogs = checker(RuntimeError("boom"), CURRENT)
    run(controller, root_, manual=True)
    assert "up to date" in dialogs[-1][1][1] and "Measurement module update check failed" in caplog.text
    assert not controller._running


def test_module_updates_wait_while_an_open_erp_update_installs(checker):
    scan = module_updates.ModuleScan((update_for(b"x"),), (), 1)
    controller, root_, modules, _dialogs = checker(scan, updates.Release("0.1.9", "https://page"))
    controller._installing = True
    run(controller, root_, manual=False)
    assert not modules.offered


def test_throttle_applies_to_module_checks_too(checker, tmp_path):
    controller, root_, modules, _dialogs = checker(module_updates.ModuleScan((update_for(b"x"),), (), 1), CURRENT)
    updates.save_attempt(tmp_path / "update-check.json", datetime.now(timezone.utc) - timedelta(hours=1))
    controller.check()
    assert not root_.callbacks and not modules.offered
