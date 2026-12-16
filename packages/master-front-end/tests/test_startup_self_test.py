"""A screen that handles an error with a dialog must still fail the startup self-test."""

import pytest

from master_front_end import __main__ as startup


@pytest.mark.parametrize("keyword_arguments", [False, True])
def test_error_dialog_fails_self_test_and_messagebox_is_restored(monkeypatch, keyword_arguments):
    original = startup.messagebox.showerror
    monkeypatch.setattr(startup, "setup_logging", lambda: None)

    def run_session(_modules):
        if keyword_arguments:
            startup.messagebox.showerror(title="Master Schedule", message="Query failed")
        else:
            startup.messagebox.showerror("Master Schedule", "Query failed")
        return []

    monkeypatch.setattr(startup, "_run_self_test_session", run_session)
    assert startup.run_self_test() == 1
    assert startup.messagebox.showerror is original


def test_informational_dialog_does_not_fail_self_test(monkeypatch):
    monkeypatch.setattr(startup, "setup_logging", lambda: None)

    def run_session(_modules):
        startup.messagebox.showinfo("Information", "No records yet")
        return []

    monkeypatch.setattr(startup, "_run_self_test_session", run_session)
    assert startup.run_self_test() == 0


def test_prepare_failure_returns_to_picker_with_recovery_available(monkeypatch, tmp_path):
    from unittest.mock import Mock
    import sqlite3

    root = Mock()
    monkeypatch.setattr(startup.tk, "Tk", lambda: root)
    for name in ("setup_logging", "install_error_handler", "_set_window_icon", "apply_saved_theme"):
        monkeypatch.setattr(startup, name, lambda *args: None)
    monkeypatch.setattr(startup, "register_example_on_first_run", lambda registry: None)
    monkeypatch.setenv("OPEN_ERP_API", "0")
    monkeypatch.setattr(startup, "DatabaseRegistry", Mock)
    calls, errors = [], []
    def choose(*args, **kwargs):
        calls.append(kwargs)
        return tmp_path / "corrupt.sqlite3" if len(calls) == 1 else None
    def prepare(path):
        raise sqlite3.DatabaseError("database disk image is malformed")
    monkeypatch.setattr(startup, "choose_database", choose)
    monkeypatch.setattr(startup, "_prepare_database", prepare)
    monkeypatch.setattr(startup.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))
    startup.main()
    assert len(calls) == 2
    assert all(call["recover_database"] is startup.recover_database_dialog for call in calls)
    assert all(call["workspace_view"] for call in calls)
    assert "Returning to the workspace chooser" in errors[0][1]
    root.destroy.assert_called_once()


@pytest.mark.parametrize(("frozen", "environment", "expected"), [
    (False, {}, True),
    (True, {}, True),
    (False, {"OPEN_ERP_API": "0"}, False),
    (True, {"OPEN_ERP_API": "0"}, False),
    (True, {"OPEN_ERP_API": "1"}, True),
])
def test_the_api_is_the_default_and_the_setting_overrides(monkeypatch, frozen, environment, expected):
    monkeypatch.delenv("OPEN_ERP_API", raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(startup.sys, "frozen", frozen, raising=False)
    assert startup._api_enabled() is expected


@pytest.mark.parametrize("api_version", [None, "1", "99"])
def test_workspace_requires_compatible_api_before_opening_shell(monkeypatch, tmp_path, api_version):
    from unittest.mock import Mock

    root = Mock()
    monkeypatch.setattr(startup.tk, "Tk", lambda: root)
    for name in ("setup_logging", "install_error_handler", "_set_window_icon", "apply_saved_theme",
                 "_prepare_database", "stop_measurement_modules"):
        monkeypatch.setattr(startup, name, lambda *args: None)
    monkeypatch.setattr(startup, "register_example_on_first_run", lambda registry: None)
    choices = iter((tmp_path / "shop.sqlite3", None))
    monkeypatch.setattr(startup, "choose_database", lambda *args, **kwargs: next(choices))
    monkeypatch.setattr(startup, "_is_shared_database_file", lambda path: False)
    monkeypatch.setattr(startup.sync_guard, "end_session", Mock())
    devices = Mock()
    shell = Mock()
    show_error = Mock()
    server = Mock()
    client = Mock()
    client.health.return_value = {"status": "ok", "api_version": api_version}
    client.workspace.return_value = {
        "workspace_id": "949cfa76-a8f7-4e16-a4cf-29eb84f77f5f", "backend": "sqlite", "api_version": "1",
    }
    start_server = Mock(return_value=server)
    monkeypatch.setattr(startup, "start_measurement_modules", devices)
    monkeypatch.setattr(startup, "MasterShell", shell)
    monkeypatch.setattr(startup.messagebox, "showerror", show_error)
    monkeypatch.setattr("erp_api.local.LocalApiServer", start_server)
    monkeypatch.setattr("erp_api.client.ApiClient", Mock(return_value=client))
    monkeypatch.setenv("OPEN_ERP_API", "0" if api_version is None else "1")

    startup.main()

    if api_version is None:
        start_server.assert_not_called()
        assert shell.call_args.kwargs["api_client"] is None
    else:
        client.health.assert_called_once()
        if api_version == "1":
            client.prepare_workspace.assert_called_once()
            client.workspace.assert_called_once()
            assert callable(start_server.call_args.kwargs["workspace_preparer"])
            server.stop.assert_called_once()
            assert shell.call_args.kwargs["api_client"] is client
        else:
            client.prepare_workspace.assert_not_called()
            server.stop.assert_called_once()
            assert "incompatible" in show_error.call_args.args[1]
            shell.assert_not_called()
            devices.assert_not_called()
            root.destroy.assert_called_once()


def test_api_prepare_failure_returns_to_picker_without_direct_database_fallback(monkeypatch, tmp_path):
    from unittest.mock import Mock

    root = Mock()
    monkeypatch.setattr(startup.tk, "Tk", lambda: root)
    for name in ("setup_logging", "install_error_handler", "_set_window_icon", "apply_saved_theme"):
        monkeypatch.setattr(startup, name, lambda *args: None)
    direct_prepare = Mock()
    monkeypatch.setattr(startup, "_prepare_database", direct_prepare)
    monkeypatch.setattr(startup, "register_example_on_first_run", lambda registry: None)
    choices = iter((tmp_path / "shop.sqlite3", None))
    monkeypatch.setattr(startup, "choose_database", lambda *args, **kwargs: next(choices))
    monkeypatch.setattr(startup, "_is_shared_database_file", lambda path: False)
    monkeypatch.setattr(startup.sync_guard, "end_session", Mock())
    server, client = Mock(), Mock()
    client.health.return_value = {"status": "ok", "api_version": "1"}
    client.prepare_workspace.side_effect = RuntimeError("Host schema setup failed.")
    start_server = Mock(return_value=server)
    monkeypatch.setattr(startup, "start_measurement_modules", Mock())
    monkeypatch.setattr(startup, "MasterShell", Mock())
    show_error = Mock()
    monkeypatch.setattr(startup.messagebox, "showerror", show_error)
    monkeypatch.setattr("erp_api.local.LocalApiServer", start_server)
    monkeypatch.setattr("erp_api.client.ApiClient", Mock(return_value=client))
    monkeypatch.setenv("OPEN_ERP_API", "1")

    startup.main()

    direct_prepare.assert_not_called()
    client.prepare_workspace.assert_called_once()
    client.workspace.assert_not_called()
    server.stop.assert_called_once()
    assert "Returning to the workspace chooser" in show_error.call_args.args[1]
    root.destroy.assert_called_once()


def test_server_setup_returns_to_picker_without_a_local_database_or_business_shell(monkeypatch):
    from unittest.mock import Mock

    root = Mock()
    monkeypatch.setattr(startup.tk, "Tk", lambda: root)
    for name in ("setup_logging", "install_error_handler", "_set_window_icon", "apply_saved_theme"):
        monkeypatch.setattr(startup, name, Mock())
    for name in ("DatabaseRegistry", "register_example_on_first_run", "_prepare_database", "MasterShell"):
        monkeypatch.setattr(startup, name, Mock())
    show = Mock()
    monkeypatch.setattr("master_front_end.server_workspace_dialog.show_server_workspaces", show)

    def choose(_parent, _registry, **options):
        options["open_server_workspaces"](root)
        return None

    monkeypatch.setattr(startup, "choose_database", choose)
    startup.main()

    show.assert_called_once_with(root)
    startup._prepare_database.assert_not_called()
    startup.MasterShell.assert_not_called()
    root.destroy.assert_called_once()
