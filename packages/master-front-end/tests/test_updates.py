from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from threading import Event, get_ident
from urllib.error import HTTPError, URLError

import pytest

from erp_api.compatibility import CLIENT_TOO_OLD, SERVER_TOO_OLD, ServerContract
from master_front_end import update_dialogs, updates


def release_payload(version="0.1.9"):
    return {
        "tag_name": f"v{version}", "draft": False, "prerelease": False,
        "html_url": f"{updates.REPOSITORY_URL}/releases/tag/v{version}",
        "assets": [{"name": f"OpenERP-Setup-{version}.exe", "state": "uploaded", "size": 1000}],
    }


def listed(version, *contracts, **changes):
    payload = release_payload(version) | changes
    payload["assets"] = payload["assets"] + [
        {"name": f"OpenERP-contract-{contract}.txt", "state": "uploaded", "size": 40} for contract in contracts
    ]
    return payload


def test_release_list_reads_contract_labels_and_skips_unusable_releases(monkeypatch):
    listing = [
        listed("0.6.0", 2), listed("0.5.9", 1, draft=True), listed("0.5.8", 3, prerelease=True),
        listed("0.5.1", 1, 2), listed("0.5.0", html_url="https://example.com/fake"), listed("0.4.9", 1),
        listed("0.4.8"),
    ]
    requested = []

    def open_url(request, *, timeout):
        requested.append(request.full_url)
        return BytesIO(json.dumps(listing).encode())

    monkeypatch.setattr(updates, "urlopen", open_url)
    found = updates.fetch_releases()
    assert [(release.version, release.contract) for release in found] == [("0.6.0", 2), ("0.4.9", 1), ("0.4.8", 1)]
    assert requested == [updates.RELEASES_API_URL]
    monkeypatch.setattr(updates, "urlopen", lambda *_a, **_kw: BytesIO(json.dumps(listed("0.6.0")).encode()))
    with pytest.raises(ValueError, match="invalid release list"):
        updates.fetch_releases()


def test_release_for_server_only_moves_toward_the_server():
    published = [updates.Release(version, "unused", contract=contract)
                 for version, contract in (("0.6.1", 1), ("0.6.0", 2), ("0.5.3", 1), ("0.5.2", 1))]
    first = ServerContract(1, 1)
    # 0.6.1 was published without its label, so it looks like contract 1.
    assert updates.newest_for_server(published, first).version == "0.6.1"
    assert updates.release_for_server(published, first, "0.6.0", SERVER_TOO_OLD).version == "0.5.3"
    assert updates.release_for_server(published, ServerContract(2, 2), "0.5.2", CLIENT_TOO_OLD).version == "0.6.0"
    assert updates.release_for_server(published, ServerContract(3, 3), "0.6.0", CLIENT_TOO_OLD) is None


def test_windows_uses_newest_stable_installer_not_the_shared_latest_flag(monkeypatch):
    calls = []
    listing = [
        listed("0.5.3", 2), listed("0.7.0", 2, prerelease=True), listed("0.6.0", 2),
        listed("0.6.1", 2, assets=[{"name": "server.tar.gz", "state": "uploaded", "size": 100}]),
        listed("0.5.4", 2),
    ]

    def open_url(request, *, timeout):
        calls.append((request, timeout))
        return BytesIO(json.dumps(listing).encode())

    monkeypatch.setattr(updates, "urlopen", open_url)
    release = updates.fetch_latest_release()
    assert release == updates.Release("0.6.0", f"{updates.REPOSITORY_URL}/releases/tag/v0.6.0", contract=2)
    [(request, timeout)] = calls
    assert request.full_url == updates.RELEASES_API_URL
    assert request.data is None
    assert "authorization" not in {key.lower() for key in request.headers}
    assert timeout == 10


@pytest.mark.parametrize("code", [404, 403, 429, 500])
def test_fetch_http_errors_and_no_release(monkeypatch, code):
    def fail(*_args, **_kwargs):
        raise HTTPError(updates.RELEASES_API_URL, code, "GitHub response", {}, None)

    monkeypatch.setattr(updates, "urlopen", fail)
    if code == 404:
        assert updates.fetch_latest_release() is None
    else:
        with pytest.raises(HTTPError):
            updates.fetch_latest_release()


@pytest.mark.parametrize("changes", [
    {"draft": True}, {"prerelease": True}, {"tag_name": "v1.0.0-rc1"},
    {"tag_name": None}, {"html_url": "https://example.com/fake"},
    {"assets": []}, {"assets": [{"name": "OpenERP.exe", "state": "uploaded", "size": 100}]},
    {"assets": [{"name": "OpenERP-Setup-0.1.9.exe", "state": "new", "size": 100}]},
])
def test_invalid_release_is_not_offered(monkeypatch, changes):
    payload = release_payload()
    payload.update(changes)
    monkeypatch.setattr(updates, "urlopen", lambda *_a, **_kw: BytesIO(json.dumps([payload]).encode()))
    assert updates.fetch_latest_release() is None


@pytest.mark.parametrize("content", [b"not JSON", b"{}", b"x" * (updates.MAX_RELEASE_LIST_BYTES + 1)],
                         ids=["malformed-json", "not-a-list", "oversized"])
def test_invalid_or_oversized_responses(monkeypatch, content):
    monkeypatch.setattr(updates, "urlopen", lambda *_a, **_kw: BytesIO(content))
    with pytest.raises(ValueError):
        updates.fetch_latest_release()


def test_numeric_versions():
    assert updates.version_key("v0.1.10") > updates.version_key("0.1.9")
    assert updates.version_key("1.0.0") > updates.version_key("0.99.99")
    for invalid in ("0.1", "next", "0.1.9-beta", "v0.1.9/other"):
        with pytest.raises(ValueError):
            updates.version_key(invalid)


def test_state_roundtrip_corruption_and_timezone(tmp_path, caplog):
    path = tmp_path / "update-check.json"
    assert updates.last_attempt(path) is None
    now = datetime.now(timezone.utc)
    updates.save_attempt(path, now)
    assert updates.last_attempt(path) == now
    assert not list(tmp_path.glob("*.tmp"))
    for text in ("{", "[]", '{"last_attempt": 12}', '{"last_attempt":"2026-01-01T00:00:00"}'):
        path.write_text(text)
        assert updates.last_attempt(path) is None
    assert "Could not read update-check state" in caplog.text


class FakeRoot:
    def __init__(self):
        self.callbacks = {}
        self.sequence = 0
        self.modal = None

    def after(self, milliseconds, callback):
        self.sequence += 1
        identity = f"after{self.sequence}"
        self.callbacks[identity] = (milliseconds, callback)
        return identity

    def after_cancel(self, identity):
        self.callbacks.pop(identity, None)

    def grab_current(self):
        return self.modal

    def tick(self):
        identity = next(iter(self.callbacks))
        _, callback = self.callbacks.pop(identity)
        callback()


class ImmediateThread:
    def __init__(self, *, target, **_kwargs):
        self.target = target

    def start(self):
        self.target()


@pytest.fixture
def checker(tmp_path, monkeypatch):
    root = FakeRoot()
    controller = update_dialogs.UpdateChecker(root)
    monkeypatch.setattr(update_dialogs, "get_config_dir", lambda: tmp_path)
    monkeypatch.setattr(update_dialogs, "Thread", ImmediateThread)
    monkeypatch.setattr(update_dialogs, "__version__", "0.1.8")
    dialogs = []
    for name in ("showinfo", "showwarning", "showerror", "askyesno"):
        monkeypatch.setattr(update_dialogs.messagebox, name,
                            lambda *args, _name=name, **_kw: dialogs.append((_name, args)) or False)
    return controller, root, dialogs, tmp_path / "update-check.json"


def test_daily_startup_throttle_and_manual_override(checker, monkeypatch):
    controller, root, dialogs, path = checker
    calls = []
    monkeypatch.setattr(update_dialogs, "fetch_latest_release", lambda: calls.append(True))
    controller.schedule_startup()
    assert next(iter(root.callbacks.values()))[0] == 2500
    root.tick()
    root.tick()
    assert len(calls) == 1
    assert not dialogs
    assert updates.last_attempt(path) is not None
    controller.check()
    assert len(calls) == 1 and not root.callbacks
    restarted = update_dialogs.UpdateChecker(root)
    restarted.check()
    assert len(calls) == 1 and not root.callbacks
    controller.check(manual=True)
    root.tick()
    assert len(calls) == 2
    assert "No installer release" in dialogs[-1][1][1]
    updates.save_attempt(path, datetime.now(timezone.utc) - timedelta(days=1, seconds=1))
    controller.check()
    root.tick()
    assert len(calls) == 3


def test_future_cache_clock_does_not_suppress_checks_forever(checker, monkeypatch):
    controller, root, _dialogs, path = checker
    updates.save_attempt(path, datetime.now(timezone.utc) + timedelta(days=30))
    monkeypatch.setattr(update_dialogs, "fetch_latest_release", lambda: None)
    controller.check()
    root.tick()
    assert updates.last_attempt(path) < datetime.now(timezone.utc)


def test_automatic_failure_logs_and_is_throttled_manual_failure_visible(checker, monkeypatch, caplog):
    controller, root, dialogs, _path = checker
    calls = []

    def fail():
        calls.append(True)
        raise URLError("offline")

    monkeypatch.setattr(update_dialogs, "fetch_latest_release", fail)
    controller.check()
    root.tick()
    assert not dialogs
    assert "Update check failed" in caplog.text
    controller.check()
    assert len(calls) == 1
    controller.check(manual=True)
    root.tick()
    assert dialogs[-1][0] == "showwarning"
    assert "offline" in dialogs[-1][1][1]


@pytest.mark.parametrize("version", ["0.1.8", "0.1.7"])
def test_current_or_newer_installed_version_has_no_startup_prompt(checker, monkeypatch, version):
    controller, root, dialogs, _path = checker
    monkeypatch.setattr(update_dialogs, "fetch_latest_release", lambda: updates.Release(version, "unused"))
    controller.check()
    root.tick()
    assert not dialogs
    controller.check(manual=True)
    root.tick()
    assert dialogs[-1][0] == "showinfo"
    assert "up to date" in dialogs[-1][1][1]


def test_new_version_prompts_and_opens_only_after_acceptance(checker, monkeypatch):
    controller, root, dialogs, _path = checker
    url = f"{updates.REPOSITORY_URL}/releases/tag/v0.1.9"
    monkeypatch.setattr(update_dialogs, "fetch_latest_release", lambda: updates.Release("0.1.9", url))
    opened = []
    monkeypatch.setattr(update_dialogs.webbrowser, "open", lambda value: opened.append(value) or True)
    controller.check()
    root.tick()
    assert dialogs[-1][0] == "askyesno"
    assert not opened
    monkeypatch.setattr(update_dialogs.messagebox, "askyesno", lambda *_a, **_kw: True)
    controller.check(manual=True)
    root.tick()
    assert opened == [url]
    monkeypatch.setattr(update_dialogs.webbrowser, "open", lambda _value: False)
    controller.check(manual=True)
    root.tick()
    assert dialogs[-1][0] == "showerror"


def test_poll_waits_for_modals_and_manual_reuses_inflight_check(checker, monkeypatch):
    controller, root, dialogs, _path = checker
    calls = []
    monkeypatch.setattr(update_dialogs, "fetch_latest_release", lambda: calls.append(True))
    controller.check()
    controller.check(manual=True)
    assert len(calls) == 1
    root.modal = object()
    root.tick()
    assert not dialogs and controller._running
    root.modal = None
    root.tick()
    assert dialogs[-1][0] == "showinfo"


def test_manual_check_cancels_scheduled_startup_and_stop_cancels_poll(checker, monkeypatch):
    controller, root, dialogs, _path = checker
    monkeypatch.setattr(update_dialogs, "fetch_latest_release", lambda: None)
    controller.schedule_startup()
    controller.check(manual=True)
    assert len(root.callbacks) == 1
    controller.stop()
    assert not root.callbacks
    controller._poll()
    controller.check(manual=True)
    assert not dialogs


def test_settings_failures_are_logged_not_mistaken_for_success(checker, monkeypatch, caplog):
    controller, root, dialogs, _path = checker

    def fail(*_args):
        raise PermissionError("read-only settings")

    monkeypatch.setattr(update_dialogs, "save_attempt", fail)
    monkeypatch.setattr(update_dialogs, "fetch_latest_release", lambda: None)
    controller.check()
    root.tick()
    assert "Could not save update-check state" in caplog.text
    monkeypatch.setattr(update_dialogs, "get_config_dir", fail)
    controller.check(manual=True)
    assert dialogs[-1][0] == "showwarning"
    assert "read-only settings" in dialogs[-1][1][1]


def test_network_worker_never_calls_tk_and_does_not_block_startup(tmp_path, monkeypatch):
    root = FakeRoot()
    controller = update_dialogs.UpdateChecker(root)
    monkeypatch.setattr(update_dialogs, "get_config_dir", lambda: tmp_path)
    started, finish = Event(), Event()
    threads = []

    def fetch():
        threads.append(get_ident())
        started.set()
        assert finish.wait(5)
        return None

    monkeypatch.setattr(update_dialogs, "fetch_latest_release", fetch)
    try:
        controller.check()
        assert started.wait(2)
        assert len(threads) == 1 and threads[0] != get_ident()
        root.tick()
        assert controller._running
        controller.stop()
        assert not root.callbacks
    finally:
        finish.set()
