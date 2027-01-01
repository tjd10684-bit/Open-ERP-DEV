import hashlib
from io import BytesIO
from pathlib import Path
from threading import Event
import tkinter as tk

import pytest

from master_front_end import update_dialogs, updates

BASE = f"{updates.REPOSITORY_URL}/releases/download/v0.1.9/"
INSTALLER = b"MZ fake installer bytes" * 50
DIGEST = hashlib.sha256(INSTALLER).hexdigest()


def installable(size=len(INSTALLER)):
    return updates.Release("0.1.9", f"{updates.REPOSITORY_URL}/releases/tag/v0.1.9",
                           installer_url=BASE + "OpenERP-Setup-0.1.9.exe", installer_size=size,
                           checksums_url=BASE + "SHA256SUMS.txt")


def payload(**installer):
    asset = {"name": "OpenERP-Setup-0.1.9.exe", "state": "uploaded", "size": 1000,
             "browser_download_url": BASE + "OpenERP-Setup-0.1.9.exe"} | installer
    return {"tag_name": "v0.1.9", "draft": False, "prerelease": False,
            "html_url": f"{updates.REPOSITORY_URL}/releases/tag/v0.1.9",
            "assets": [asset, {"name": "SHA256SUMS.txt", "state": "uploaded", "size": 90,
                               "browser_download_url": BASE + "SHA256SUMS.txt"}]}


def serve(monkeypatch, files):
    import json
    requested = []

    def open_url(request, *, timeout):
        url = request.full_url
        requested.append(url)
        value = files[url]
        return BytesIO(json.dumps(value).encode() if isinstance(value, list) else value)

    monkeypatch.setattr(updates, "urlopen", open_url)
    return requested


def test_release_exposes_verified_installer_and_checksums(monkeypatch):
    serve(monkeypatch, {updates.RELEASES_API_URL: [payload()]})
    release = updates.fetch_latest_release()
    assert release.can_install
    assert release.installer_url == BASE + "OpenERP-Setup-0.1.9.exe"
    assert release.installer_size == 1000
    assert release.checksums_url == BASE + "SHA256SUMS.txt"


@pytest.mark.parametrize("changes", [
    {"browser_download_url": "https://example.com/OpenERP-Setup-0.1.9.exe"},
    {"browser_download_url": None},
    {"size": updates.MAX_INSTALLER_BYTES + 1},
])
def test_unapproved_installer_url_falls_back_to_download_page(monkeypatch, changes):
    serve(monkeypatch, {updates.RELEASES_API_URL: [payload(**changes)]})
    release = updates.fetch_latest_release()
    assert release.version == "0.1.9" and not release.can_install


def test_missing_checksums_disables_automatic_install(monkeypatch):
    data = payload()
    data["assets"].pop()
    serve(monkeypatch, {updates.RELEASES_API_URL: [data]})
    assert not updates.fetch_latest_release().can_install


def test_expected_sha256_parsing():
    text = f"{'a' * 64}  OpenERP-Setup-0.1.8.exe\r\n{DIGEST.upper()} *OpenERP-Setup-0.1.9.exe\n"
    assert updates.expected_sha256(text, "OpenERP-Setup-0.1.9.exe") == DIGEST
    with pytest.raises(ValueError, match="does not list"):
        updates.expected_sha256(text, "OpenERP-Setup-0.2.0.exe")


def test_download_verifies_and_replaces_old_updates(monkeypatch, tmp_path):
    (tmp_path / "OpenERP-Setup-0.1.5.exe").write_bytes(b"old")
    (tmp_path / "OpenERP-Setup-0.1.6.part").write_bytes(b"old")
    (tmp_path / "keep.txt").write_text("other")
    requested = serve(monkeypatch, {
        BASE + "SHA256SUMS.txt": f"{DIGEST}  OpenERP-Setup-0.1.9.exe\n".encode(),
        BASE + "OpenERP-Setup-0.1.9.exe": INSTALLER,
    })
    progress = []
    path = updates.download_installer(installable(), lambda *a: progress.append(a), Event(), tmp_path)
    assert path == tmp_path / "OpenERP-Setup-0.1.9.exe"
    assert path.read_bytes() == INSTALLER
    assert progress[-1] == (len(INSTALLER), len(INSTALLER))
    assert requested == [BASE + "SHA256SUMS.txt", BASE + "OpenERP-Setup-0.1.9.exe"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["OpenERP-Setup-0.1.9.exe", "keep.txt"]


@pytest.mark.parametrize("problem", ["tampered", "short", "long", "unlisted"])
def test_download_rejects_bad_installer_and_leaves_nothing(monkeypatch, tmp_path, problem):
    body = {"tampered": b"X" + INSTALLER[1:], "short": INSTALLER[:-1], "long": INSTALLER + b"!",
            "unlisted": INSTALLER}[problem]
    listed = "OpenERP-Setup-0.1.8.exe" if problem == "unlisted" else "OpenERP-Setup-0.1.9.exe"
    serve(monkeypatch, {BASE + "SHA256SUMS.txt": f"{DIGEST}  {listed}\n".encode(),
                        BASE + "OpenERP-Setup-0.1.9.exe": body})
    with pytest.raises(ValueError):
        updates.download_installer(installable(), lambda *a: None, Event(), tmp_path)
    assert not list(tmp_path.glob("OpenERP-Setup-*"))


def test_cancel_stops_download_and_removes_partial(monkeypatch, tmp_path):
    serve(monkeypatch, {BASE + "SHA256SUMS.txt": f"{DIGEST}  OpenERP-Setup-0.1.9.exe\n".encode(),
                        BASE + "OpenERP-Setup-0.1.9.exe": INSTALLER})
    cancel = Event()
    cancel.set()
    with pytest.raises(updates.DownloadCancelled):
        updates.download_installer(installable(), lambda *a: None, cancel, tmp_path)
    assert not list(tmp_path.iterdir())


def test_uninstallable_release_is_refused():
    with pytest.raises(ValueError, match="download page"):
        updates.download_installer(updates.Release("0.1.9", "page"), lambda *a: None, Event())


class FakeRoot:
    def __init__(self):
        self.callbacks = {}

    def after(self, _ms, callback):
        self.callbacks[len(self.callbacks)] = callback
        return len(self.callbacks)

    def after_cancel(self, identity):
        self.callbacks.pop(identity, None)

    def grab_current(self):
        return None


@pytest.fixture
def flow(monkeypatch):
    calls = {"confirm": [], "finish": [], "started": [], "dialogs": [], "opened": [], "downloads": []}
    confirm = {"value": True}

    def confirm_close():
        calls["confirm"].append(True)
        return confirm["value"]

    controller = update_dialogs.UpdateChecker(FakeRoot(), confirm_close, lambda: calls["finish"].append(True))
    answers = {"askyesno": True}
    for name in ("showinfo", "showwarning", "showerror", "askyesno"):
        monkeypatch.setattr(update_dialogs.messagebox, name,
                            lambda *args, _n=name, **_k: calls["dialogs"].append((_n, args))
                            or answers.get(_n))
    monkeypatch.setattr(update_dialogs.os, "startfile", lambda path: calls["started"].append(path), raising=False)
    monkeypatch.setattr(update_dialogs.webbrowser, "open", lambda url: calls["opened"].append(url) or True)
    outcome = {"result": ("done", Path("C:/temp/OpenERP-Setup-0.1.9.exe"))}

    def dialog(_root, release, on_success, on_failure):
        calls["downloads"].append(release)
        kind, value = outcome["result"]
        (on_success if kind == "done" else on_failure)(release, value)

    monkeypatch.setattr(update_dialogs, "_DownloadDialog", dialog)
    return controller, calls, answers, confirm, outcome


def test_accepting_update_downloads_closes_then_runs_installer(flow):
    controller, calls, _answers, _confirm, _outcome = flow
    controller._offer_update(installable())
    assert "Update now?" in calls["dialogs"][0][1][1]
    assert calls["downloads"] and calls["confirm"] == [True]
    assert calls["started"] == [str(Path("C:/temp/OpenERP-Setup-0.1.9.exe"))]
    assert calls["finish"] == [True]
    assert not calls["opened"]


def test_declining_update_downloads_nothing(flow):
    controller, calls, answers, _confirm, _outcome = flow
    answers["askyesno"] = False
    controller._offer_update(installable())
    assert not calls["downloads"] and not calls["started"] and not calls["finish"]


def test_staying_open_does_not_install(flow):
    controller, calls, _answers, confirm, _outcome = flow
    confirm["value"] = False
    controller._offer_update(installable())
    assert not calls["started"] and not calls["finish"]
    assert calls["dialogs"][-1][0] == "showinfo"
    assert not controller._installing


def test_installer_launch_failure_keeps_app_open(flow, monkeypatch):
    controller, calls, _answers, _confirm, _outcome = flow

    def fail(_path):
        raise OSError("blocked")

    monkeypatch.setattr(update_dialogs.os, "startfile", fail, raising=False)
    controller._offer_update(installable())
    assert not calls["finish"]
    assert calls["dialogs"][-1][0] == "showerror" and "blocked" in calls["dialogs"][-1][1][1]


def test_download_failure_offers_download_page_and_cancel_is_silent(flow):
    controller, calls, _answers, _confirm, outcome = flow
    outcome["result"] = ("failed", ValueError("SHA-256 check"))
    controller._offer_update(installable())
    assert "SHA-256 check" in calls["dialogs"][-1][1][1]
    assert calls["opened"] == [installable().url]
    assert not calls["confirm"] and not calls["finish"]
    count = len(calls["dialogs"])
    outcome["result"] = ("cancelled", None)
    controller._offer_update(installable())
    assert len(calls["dialogs"]) == count + 1  # only the "Update now?" prompt
    assert not controller._installing


def test_release_without_installer_or_shell_uses_download_page(flow):
    controller, calls, _answers, _confirm, _outcome = flow
    controller._offer_update(updates.Release("0.1.9", "https://page"))
    assert "Open the download page" in calls["dialogs"][-1][1][1]
    assert calls["opened"] == ["https://page"] and not calls["downloads"]
    plain = update_dialogs.UpdateChecker(FakeRoot())
    plain._offer_update(installable())
    assert calls["opened"][-1] == installable().url and not calls["downloads"]


def test_download_dialog_reports_progress_and_completion(monkeypatch, tmp_path):
    def fake_download(release, progress, cancel):
        progress(5, 10)
        return tmp_path / release.installer_name

    monkeypatch.setattr(update_dialogs, "download_installer", fake_download)
    root = tk.Tk()
    root.withdraw()
    try:
        done = []
        dialog = update_dialogs._DownloadDialog(root, installable(10), lambda r, p: done.append(p),
                                         lambda r, e: done.append(e))
        for _ in range(100):
            root.update()
            if done:
                break
            root.after(20)
        assert done == [tmp_path / "OpenERP-Setup-0.1.9.exe"]
        assert not dialog.window.winfo_exists()
    finally:
        root.destroy()


def test_download_dialog_cancel(monkeypatch):
    def fake_download(release, progress, cancel):
        assert cancel.wait(5)
        raise updates.DownloadCancelled()

    monkeypatch.setattr(update_dialogs, "download_installer", fake_download)
    root = tk.Tk()
    root.withdraw()
    try:
        results = []
        dialog = update_dialogs._DownloadDialog(root, installable(), lambda r, p: results.append(p),
                                         lambda r, e: results.append(("failed", e)))
        dialog._cancel()
        for _ in range(100):
            root.update()
            if results:
                break
            root.after(20)
        assert results == [("failed", None)]
    finally:
        root.destroy()
