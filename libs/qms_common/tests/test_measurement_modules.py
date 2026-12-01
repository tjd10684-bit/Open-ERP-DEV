import gc
import json
import sys
import time
import tkinter as tk
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from tkinter import ttk
from types import SimpleNamespace

import pytest

from qms_common import measurement_accessory as contract, theme
from qms_common.measurement_accessory import (
    CaptureRequest, Equipment, expected_acquisition_mode, validate_reading,
)
from qms_common.measurement_modules import (
    ManifestError, ModuleError, ModuleManager, PackageError, inspect_package, module_data_dir, parse_manifest,
)
from qms_common.measurement_modules import helper
from qms_common.measurement_modules import manager as modules_manager
from qms_common.measurement_modules import window as window_module
from qms_common.measurement_modules.host import start_measurement_modules, stop_measurement_modules, sync_registration
from qms_common.measurement_modules.rpc import ConnectionClosed

FAKE = Path(__file__).with_name("fake_measurement_module.py")


@pytest.fixture(autouse=True)
def collect_tk_before_starting_workers():
    # Earlier GUI tests leave cycles; Tcl objects must not be collected by an RPC worker.
    gc.collect()
    yield
    gc.collect()


def manifest_text(module_id="fake-gauge", program=sys.executable, args=(), version="1.0", protocol=1,
                  update_repository=""):
    repository = f"update_repository = {json.dumps(update_repository)}\n" if update_repository else ""
    return (
        f"id = {json.dumps(module_id)}\nname = \"Fake Gauge\"\nversion = {json.dumps(version)}\n"
        f"publisher = \"Tests\"\nprotocol = {protocol}\nkind = \"measurement\"\n{repository}\n"
        f"[run]\nprogram = {json.dumps(str(program))}\nargs = {json.dumps([str(arg) for arg in args])}\n"
    )


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OPEN_ERP_MODULES_HOME", str(tmp_path))
    return tmp_path


def add_module(home, behavior="normal", assets="asset-1", module_id="fake-gauge"):
    folder = home / "modules" / module_id
    folder.mkdir(parents=True)
    (folder / "module.toml").write_text(
        manifest_text(module_id, args=(FAKE, behavior, assets, module_id)), encoding="utf-8",
    )
    return folder


def wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def started(home, *specs):
    for spec in specs:
        add_module(home, *spec)
    manager = ModuleManager(host_version="test")
    manager.start_all()
    assert wait_for(lambda: all(
        status.state not in ("stopped", "starting") for status in manager.statuses()
    ))
    return manager


def status(manager, module_id="fake-gauge"):
    return next(item for item in manager.statuses() if item.module_id == module_id)


def request(asset_id="asset-1"):
    return CaptureRequest("cap-" + str(time.monotonic_ns()), asset_id, "mm", "measurement", datetime.now(timezone.utc))


@pytest.mark.parametrize(("change", "message"), [
    ({"module_id": "CON"}, "id must"),
    ({"module_id": "gauge."}, "id must"),
    ({"protocol": "true"}, "protocol"),
    ({"program": "../outside.exe"}, "inside the module folder"),
])
def test_manifest_rejects_unsafe_or_malformed_values(change, message):
    with pytest.raises(ManifestError, match=message):
        parse_manifest(manifest_text(**change))


def test_manifest_reports_newer_protocol_as_needing_update():
    manifest = parse_manifest(manifest_text(protocol=2))
    assert "newer Open ERP" in manifest.incompatibility()


def test_update_repository_is_optional_and_must_be_owner_slash_name():
    assert parse_manifest(manifest_text()).update_repository == ""
    assert parse_manifest(manifest_text(update_repository="tjd10684-bit/U-wave-module")).update_repository \
        == "tjd10684-bit/U-wave-module"
    for bad in ("U-wave-module", "https://github.com/owner/name", "owner/name/extra", "owner/na me", "/name"):
        with pytest.raises(ManifestError, match="update_repository"):
            parse_manifest(manifest_text(update_repository=bad))


def test_status_carries_the_update_repository(home):
    folder = add_module(home)
    (folder / "module.toml").write_text(
        manifest_text(args=(FAKE, "normal", "asset-1", "fake-gauge"), update_repository="owner/gauge"),
        encoding="utf-8",
    )
    manager = started(home)
    try:
        assert status(manager).update_repository == "owner/gauge"
    finally:
        manager.shutdown()


def test_capture_round_trip_uses_the_owning_modules_mode_and_data_folder(home):
    manager = started(home, ("normal", "asset-1", "latest-gauge"), ("fresh", "asset-2", "fresh-gauge"))
    try:
        assert {item.state for item in manager.statuses()} == {"running"}
        for asset_id, mode in (("asset-1", "latest"), ("asset-2", "fresh")):
            capture = request(asset_id)
            reading = manager.capture(capture).result(5)
            assert expected_acquisition_mode(manager, capture.capture_id) == mode
            assert validate_reading(capture, reading, mode, datetime.now(timezone.utc)) == 1.25
        assert module_data_dir("latest-gauge").is_dir()
        assert "fake helper starting" in status(manager, "latest-gauge").log_path.read_text(encoding="utf-8")
    finally:
        manager.shutdown()


def test_capture_routing_explains_unlinked_and_doubly_linked_assets(home):
    manager = started(home, ("normal", "asset-1,shared", "one"), ("normal", "shared", "two"))
    try:
        with pytest.raises(ModuleError, match="not linked"):
            manager.capture(request("asset-9"))
        with pytest.raises(ModuleError, match=r"more than one module \(Fake Gauge, Fake Gauge\)"):
            manager.capture(request("shared"))
    finally:
        manager.shutdown()


@pytest.mark.parametrize(("behavior", "state", "message"), [
    ("wrong-id", "failed", "reports module id 'someone-else'"),
    ("protocol-2", "incompatible", "protocol 2"),
])
def test_handshake_problems_are_contained_to_the_module(home, behavior, state, message):
    manager = started(home, (behavior,))
    try:
        assert status(manager).state == state and message in status(manager).message
        with pytest.raises(ModuleError, match="Not running: Fake Gauge"):
            manager.capture(request())
    finally:
        manager.shutdown()


def test_module_error_reply_is_shown_to_the_operator(home):
    manager = started(home, ("capture-error",))
    try:
        with pytest.raises(ModuleError, match="Transmitter 02 is out of range"):
            manager.capture(request()).result(5)
        assert status(manager).state == "running"
    finally:
        manager.shutdown()


@pytest.mark.parametrize(("behavior", "message"), [
    ("crash-on-capture", "exit code 3"),
    ("noise", "Protocol error: stdout must carry only JSON-RPC messages"),
])
def test_crash_or_stdout_noise_fails_the_pending_capture_and_stops_the_module(home, behavior, message):
    manager = started(home, (behavior,))
    try:
        with pytest.raises(ModuleError):
            manager.capture(request()).result(5)
        assert wait_for(lambda: status(manager).state == "failed")
        assert message in status(manager).message
        with pytest.raises(ModuleError, match=r"Fake Gauge is not running \(Failed\)\. Restart it"):
            manager.capture(request())
    finally:
        manager.shutdown()


def test_cancelled_capture_ignores_the_late_reply(home):
    manager = started(home, ("slow-capture",))
    try:
        first = request()
        abandoned = manager.capture(first)
        manager.cancel(first.capture_id)
        reading = manager.capture(request()).result(5)
        assert reading.source_id == "CH01" and not abandoned.done()
    finally:
        manager.shutdown()


def test_unresponsive_helper_is_killed_on_shutdown(home, monkeypatch):
    monkeypatch.setattr(helper, "SHUTDOWN_TIMEOUT_SECONDS", 0.3)
    manager = started(home, ("ignore-shutdown",))
    process = manager._modules["fake-gauge"]._process
    manager.shutdown(timeout=10)
    assert process.poll() is not None and status(manager).state == "stopped"


def test_setup_window_result_refreshes_links_and_shows_helper_status(home):
    manager = started(home, ("record-setup",))
    try:
        manager.open_setup("fake-gauge", [Equipment("asset-1", "G-1", "Gauge", "Caliper")]).result(5)
        assert json.loads((module_data_dir("fake-gauge") / "setup.json").read_text(encoding="utf-8")) == {
            "equipment": [{"asset_id": "asset-1", "tag": "G-1", "name": "Gauge", "category": "Caliper"}],
        }
        assert wait_for(lambda: status(manager).linked_assets == 2)
        assert status(manager).message == "Warning: Battery low"
        assert manager.capture(request("asset-added")).result(5).value == 1.25
    finally:
        manager.shutdown()


def test_malformed_setup_reply_fails_the_waiting_request(home):
    manager = started(home, ("bad-setup-reply",))
    try:
        pending = manager.open_setup("fake-gauge", [])
        with pytest.raises(ConnectionClosed, match="Protocol error"):
            pending.result(timeout=3)
        assert wait_for(lambda: status(manager).state == "failed")
    finally:
        manager.shutdown()


def write_package(path, files, *, manifest=None):
    with zipfile.ZipFile(path, "w") as archive:
        if manifest is not None:
            archive.writestr("module.toml", manifest)
        for name, data in files.items():
            archive.writestr(name, data)
    return path


@pytest.mark.parametrize(("files", "manifest", "message"), [
    ({"../evil.txt": "x", "helper.exe": "x"}, manifest_text(program="helper.exe"), "unsafe path"),
    ({"C:/evil.txt": "x", "helper.exe": "x"}, manifest_text(program="helper.exe"), "unsafe path"),
    ({"inner/module.toml": manifest_text(program="helper.exe")}, None, "It is inside inner/"),
    ({}, manifest_text(program="helper.exe"), "does not contain its program"),
    ({}, manifest_text(), "inside the package"),
])
def test_package_rejects_unsafe_or_incomplete_contents(tmp_path, files, manifest, message):
    with pytest.raises(PackageError, match=message):
        inspect_package(write_package(tmp_path / "module.zip", files, manifest=manifest))


def test_install_replaces_older_copy_and_remove_keeps_settings(home, tmp_path):
    manager = ModuleManager()
    for version in ("1.0", "2.0"):
        package = write_package(tmp_path / f"v{version}.zip", {"bin/helper.exe": "not a program"},
                                manifest=manifest_text(program="bin/helper.exe", version=version))
        with pytest.raises(ModuleError, match="did not start"):
            manager.install_package(package).result(10)
        assert status(manager).version == version
    modules = home / "modules"
    assert sorted(path.name for path in modules.iterdir()) == ["fake-gauge"]
    assert module_data_dir("fake-gauge").is_dir()
    manager.remove("fake-gauge").result(10)
    assert list(modules.iterdir()) == [] and module_data_dir("fake-gauge").is_dir()
    assert not manager.has_modules()


def test_child_environment_drops_frozen_bundle_settings(monkeypatch, tmp_path):
    bundle = tmp_path / "_internal"
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    monkeypatch.setenv("_PYI_APPLICATION_HOME_DIR", str(bundle))
    monkeypatch.setenv("TCL_LIBRARY", str(bundle / "_tcl_data"))
    monkeypatch.setenv("PATH", f"{bundle}{';'}{tmp_path / 'tools'}")
    environment = helper.child_environment()
    assert "_PYI_APPLICATION_HOME_DIR" not in environment and "TCL_LIBRARY" not in environment
    assert environment["PATH"] == str(tmp_path / "tools")

def test_host_registers_while_modules_are_installed_and_leaves_other_providers_alone(home, monkeypatch):
    monkeypatch.setattr(contract, "_registration", None)
    monkeypatch.setattr(modules_manager, "_current", None)
    manager = start_measurement_modules("test")
    try:
        assert contract.get_accessory() is None
        add_module(home)
        manager.discover()
        sync_registration(manager)
        assert contract.get_accessory().accessory is manager
        assert start_measurement_modules("test") is manager
    finally:
        stop_measurement_modules()
    assert contract.get_accessory() is None and modules_manager.current_manager(create=False) is None
    other = SimpleNamespace(api_version=contract.API_VERSION, accessory_id="other", name="Other", acquisition_mode="latest")
    contract.register_accessory(other, lambda parent, equipment: None)
    try:
        start_measurement_modules("test")
        assert contract.get_accessory().accessory is other
    finally:
        stop_measurement_modules()
    assert contract.get_accessory().accessory is other


def pump(root, predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        root.update()
        time.sleep(0.02)
    assert predicate()


def test_module_setup_receives_the_active_theme_again_on_each_open(home, monkeypatch):
    root = tk.Tk()
    root.withdraw()
    previous_mode = theme.current_mode()
    manager = started(home, ("record-setup",))
    monkeypatch.setattr(theme, "get_config_dir", lambda: home)
    theme.save_theme_preference(theme.DARK)
    monkeypatch.setitem(theme.PALETTES, theme.DARK, {
        **theme.PALETTES[theme.DARK], "bg": "#123456", "fg": "#abcdef",
    })
    try:
        window = window_module.ModulesWindow(root, manager, [Equipment("asset-1", "G-1", "Gauge", "Caliper")])
        for mode in (theme.DARK, theme.LIGHT):
            theme.apply_theme(root, mode)
            window.open_setup()
            pump(root, lambda: window.setup is None)
            sent = json.loads((module_data_dir("fake-gauge") / "setup.json").read_text(encoding="utf-8"))
            assert sent["equipment"] == [
                {"asset_id": "asset-1", "tag": "G-1", "name": "Gauge", "category": "Caliper"},
            ]
            assert sent["theme"]["version"] == 1
            assert sent["theme"]["mode"] == mode
            colors = sent["theme"]["colors"]
            style = ttk.Style(root)
            assert colors["background"] == style.lookup("TFrame", "background")
            assert colors["text"] == style.lookup("TLabel", "foreground")
            assert colors["field"] == style.lookup("TEntry", "fieldbackground")
            assert colors["text_muted"] == style.lookup("Hint.TLabel", "foreground")
            assert colors["selection"] == theme.palette()["select_bg"]
            assert colors["text_disabled"] == theme.palette()["disabled_fg"]
            assert "invoice_soon" not in colors
            assert manager.capture(request()).result(5).value == 1.25
        assert theme.load_theme_preference() == theme.DARK
        window.close()
    finally:
        theme.apply_theme(root, previous_mode)
        manager.shutdown()
        root.destroy()


def test_modules_window_opens_setup_adds_and_removes_modules(home, tmp_path, monkeypatch):
    root = tk.Tk()
    root.withdraw()
    manager = started(home, ("normal", "asset-1"))
    prompts, errors = [], []
    monkeypatch.setattr(window_module.messagebox, "askyesno", lambda title, text, **kwargs: prompts.append(text) or True)
    monkeypatch.setattr(window_module.messagebox, "showerror", lambda title, text, **kwargs: errors.append(text))
    monkeypatch.setattr(window_module.messagebox, "showinfo", lambda title, text, **kwargs: errors.append(text))
    try:
        window = window_module.ModulesWindow(root, manager, [Equipment("asset-added", "T-1", "Gauge", "Caliper")])
        assert window.tree.item("fake-gauge", "values")[3] == "Running"
        assert "Linked assets: 1." in window.detail_var.get()
        window.open_setup()
        assert str(window.buttons["add"].cget("state")) == "disabled"
        pump(root, lambda: window.setup is None and "Linked assets: 2." in window.detail_var.get())
        assert window.tree.item("fake-gauge", "values")[3] == "Running"

        package = write_package(tmp_path / "other.zip", {"helper.exe": "not a program"},
                                manifest=manifest_text("other-gauge", program="helper.exe"))
        monkeypatch.setattr(window_module.filedialog, "askopenfilename", lambda **kwargs: str(package))
        window.add_module()
        assert "Publisher: Tests" in prompts[-1] and "publishers you trust" in prompts[-1]
        pump(root, lambda: window.task is None)
        assert "did not start" in errors[-1]
        assert window.tree.exists("other-gauge")

        window.tree.selection_set("fake-gauge")
        window.remove()
        window.close()
        assert window.window.winfo_exists()
        pump(root, lambda: window.task is None)
        assert not window.tree.exists("fake-gauge") and "was removed" in window.busy_var.get()
        window.close()
        assert not window.window.winfo_exists()
    finally:
        manager.shutdown()
        root.destroy()
