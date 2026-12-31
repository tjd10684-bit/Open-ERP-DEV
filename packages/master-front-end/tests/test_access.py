"""Employee-number sign-in, module permissions and the Shop Floor view."""

import sqlite3
import tkinter as tk
from tkinter import messagebox

import pytest

from employee_registry.persistence import Employee, EmployeeStore
from erp_api import access as access_module
from erp_api.access import (
    ADMIN_PERMISSION,
    ADMIN_ROLE,
    FULL_ACCESS,
    OFFICE_ROLE,
    SCHEDULE_FULL_PERMISSION,
    SHOP_FLOOR_ROLE,
    AccessDenied,
    AccessStore,
    sign_in,
)
from master_front_end.shell import MasterShell
from qms_common import database
from qms_common.database_picker import DatabasePicker


@pytest.fixture(autouse=True)
def isolated_database(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    path = database.create_database_file(tmp_path / "access.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return path


@pytest.fixture
def messages(monkeypatch):
    shown = []
    for name in ("showinfo", "showerror", "showwarning"):
        monkeypatch.setattr(messagebox, name, lambda title, text, **_kw: shown.append((title, text)))
    return shown


def _employee(name, number, active=True):
    return EmployeeStore.save(Employee(name=name, employee_number=number, active=active))


def _setup(enabled=True):
    """Admin Ann (100), Shop Sam (200), Office Olive (300), no-role Nick (400), inactive Ida (500)."""
    ids = {
        "ann": _employee("Ann Admin", "100"),
        "sam": _employee("Sam Shop", "200"),
        "olive": _employee("Olive Office", "300"),
        "nick": _employee("Nick Norole", "400"),
        "ida": _employee("Ida Inactive", "500", active=False),
    }
    config = AccessStore.load()
    config.enabled = enabled
    config.employee_roles = {ids["ann"]: {ADMIN_ROLE}, ids["sam"]: {SHOP_FLOOR_ROLE}, ids["olive"]: {OFFICE_ROLE},
                             ids["ida"]: {ADMIN_ROLE}}
    AccessStore.save(config)
    return ids


def _database_menu_labels(shell):
    model = shell._menu_model
    index = next(i for i in range(model.index("end") + 1)
                 if model.type(i) == "cascade" and model.entrycget(i, "label") == "Database")
    menu = model.nametowidget(model.entrycget(index, "menu"))
    return [menu.entrycget(i, "label") for i in range(menu.index("end") + 1) if menu.type(i) == "command"]


@pytest.fixture
def root():
    window = tk.Tk()
    window.withdraw()
    yield window
    window.destroy()


def test_database_without_sign_in_opens_fully(isolated_database):
    assert sign_in(isolated_database, "") is FULL_ACCESS  # tables not created yet
    _setup(enabled=False)
    assert sign_in(isolated_database, "anything") is FULL_ACCESS


def test_default_roles_are_seeded_once():
    config = AccessStore.load()
    names = {role.role_id: role.name for role in config.roles}
    assert names == {template.role_id: template.name for template in access_module.ROLE_TEMPLATES}
    assert (names[ADMIN_ROLE], names[OFFICE_ROLE], names[SHOP_FLOOR_ROLE]) == ("Admin", "Office", "Shop Floor")
    office = config.role(OFFICE_ROLE)
    assert SCHEDULE_FULL_PERMISSION in office.permissions and ADMIN_PERMISSION not in office.permissions
    assert config.role(SHOP_FLOOR_ROLE).permissions == {
        "master_schedule", "inspection_front_end", "job_traveler", "time_tracker", "make_changes",
    }
    config.roles = [role for role in config.roles if role.role_id != OFFICE_ROLE]
    AccessStore.save(config)
    assert OFFICE_ROLE not in {role.role_id for role in AccessStore.load().roles}


def test_version_1_roles_upgrade_to_several_roles_and_keep_what_they_allowed(isolated_database):
    ann, sam, quinn = _employee("Ann Admin", "100"), _employee("Sam Shop", "200"), _employee("Quinn Check", "300")
    screens = sorted(entry.module_id for entry in access_module.MODULES)
    old_roles = {
        ADMIN_ROLE: ("Admin", [*screens, SCHEDULE_FULL_PERMISSION, ADMIN_PERMISSION]),
        OFFICE_ROLE: ("Office", [*screens, SCHEDULE_FULL_PERMISSION]),
        SHOP_FLOOR_ROLE: ("Shop Floor", ["master_schedule", "inspection_front_end", "job_traveler", "time_tracker"]),
        "qc": ("Quality", ["inspection_front_end"]),  # the shop's own role, named like a new template
    }
    with sqlite3.connect(isolated_database) as connection:
        connection.executescript("""
            CREATE TABLE access_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE access_roles (id TEXT PRIMARY KEY, name TEXT NOT NULL CHECK (length(trim(name)) > 0));
            CREATE UNIQUE INDEX access_roles_name_idx ON access_roles (name COLLATE NOCASE);
            CREATE TABLE access_role_permissions
                (role_id TEXT NOT NULL, permission TEXT NOT NULL, PRIMARY KEY (role_id, permission));
            CREATE TABLE access_employee_roles (employee_id TEXT PRIMARY KEY, role_id TEXT NOT NULL);
            INSERT INTO access_settings VALUES ('roles_seeded', '1'), ('sign_in_enabled', '1');
            INSERT INTO schema_migrations VALUES ('access', 1, '2026-01-01');
        """)
        for role_id, (name, permissions) in old_roles.items():
            connection.execute("INSERT INTO access_roles VALUES (?, ?)", (role_id, name))
            connection.executemany("INSERT INTO access_role_permissions VALUES (?, ?)",
                                   [(role_id, permission) for permission in permissions])
        connection.executemany("INSERT INTO access_employee_roles VALUES (?, ?)",
                               [(ann, ADMIN_ROLE), (sam, SHOP_FLOOR_ROLE), (quinn, "qc")])

    config = AccessStore.load()
    assert config.enabled and config.employee_roles == {ann: {ADMIN_ROLE}, sam: {SHOP_FLOOR_ROLE}, quinn: {"qc"}}
    # Everyone keeps what they had; the new permissions follow what each role already allowed.
    added = {role.role_id: role.permissions - set(old_roles[role.role_id][1])
             for role in config.roles if role.role_id in old_roles}
    assert added == {
        ADMIN_ROLE: {"make_changes", "see_prices", "all_employees"}, OFFICE_ROLE: {"make_changes", "see_prices"},
        SHOP_FLOOR_ROLE: {"make_changes"}, "qc": {"make_changes"},
    }
    # The new templates arrive once, except one whose name the shop already uses.
    templates = {template.role_id for template in access_module.ROLE_TEMPLATES}
    assert {role.role_id for role in config.roles} == templates - {"quality"} | {"qc"}
    config.roles = [role for role in config.roles if role.role_id != "auditor"]
    config.employee_roles[sam] = {SHOP_FLOOR_ROLE, "hr"}
    AccessStore.save(config)
    again = AccessStore.load()
    assert "auditor" not in {role.role_id for role in again.roles}
    assert again.employee_roles[sam] == {SHOP_FLOOR_ROLE, "hr"}
    assert sign_in(isolated_database, "200").module_allowed("employee_registry")


def test_sign_in_checks_number_role_and_active(isolated_database):
    _setup()
    sam = sign_in(isolated_database, " 200 ")
    assert sam.employee_name == "Sam Shop"
    assert sam.module_allowed("master_schedule") and sam.schedule_limited
    assert not sam.module_allowed("invoicing") and not sam.allows(ADMIN_PERMISSION)
    assert sign_in(isolated_database, "100").allows(ADMIN_PERMISSION)
    for number, text in (("", "Enter your employee number"), ("999", "not found"),
                         ("500", "not found"), ("400", "no Open ERP role")):
        with pytest.raises(AccessDenied, match=text):
            sign_in(isolated_database, number)


def test_employee_overrides_add_and_remove_modules(isolated_database):
    ids = _setup()
    config = AccessStore.load()
    config.overrides[ids["sam"]] = {"invoicing": True, "time_tracker": False}
    AccessStore.save(config)
    sam = sign_in(isolated_database, "200")
    assert sam.module_allowed("invoicing") and not sam.module_allowed("time_tracker")


def test_lockout_guard_and_missing_admin_fallback(isolated_database):
    ids = _setup()
    config = AccessStore.load()
    config.employee_roles[ids["ann"]] = {OFFICE_ROLE}
    with pytest.raises(ValueError, match="Users & Permissions access"):
        AccessStore.save(config)
    config.enabled = False
    AccessStore.save(config)  # allowed while sign-in is off

    config.enabled = True
    config.employee_roles[ids["ann"]] = {ADMIN_ROLE}
    AccessStore.save(config)
    # The only admin later leaves; opening fully beats locking everyone out.
    EmployeeStore.save(Employee(name="Ann Admin", employee_number="100", active=False, entity_id=ids["ann"]))
    assert sign_in(isolated_database, "") is FULL_ACCESS


def test_shop_floor_shell_shows_only_permitted_modules(isolated_database, root, messages):
    _setup()
    sam = sign_in(isolated_database, "200")
    shell = MasterShell(root, access=sam)
    rows = [module for module in shell._row_module_ids if module]
    assert rows == ["job_traveler", "inspection_front_end", "master_schedule", "time_tracker"]
    assert shell._active_module_id == "job_traveler"
    assert root.title().endswith("Sam Shop")
    assert shell.open_module("invoicing") is False
    assert shell._active_module_id == "job_traveler"
    assert messages and "don't have access to Invoice Builder" in messages[-1][1]
    assert "Users & Permissions..." not in _database_menu_labels(shell)
    assert "Backup Settings..." not in _database_menu_labels(shell)


def test_shop_floor_master_schedule_hides_schedule_and_blankets(isolated_database, root, messages):
    _setup()
    shell = MasterShell(root, access=sign_in(isolated_database, "200"))
    assert shell.open_module("master_schedule")
    frame = shell._containers["master_schedule"].winfo_children()[0]
    notebook = frame.notebook
    states = {notebook.tab(tab, "text"): notebook.tab(tab, "state") for tab in notebook.tabs()}
    assert states == {"Schedule": "hidden", "Blankets": "hidden", "Quotes": "hidden",
                      "Calendar": "normal", "Board": "normal"}
    assert notebook.select() == str(frame.calendar_view)
    assert "$" not in frame.summary_label.cget("text")
    assert frame._on_open_po is None and frame._on_open_invoice is None and frame._on_deliver is None
    assert frame._on_show_crystal_ball is None
    assert frame._on_open_job is not None


def test_admin_sees_full_schedule_and_permissions_menu(isolated_database, root):
    _setup()
    shell = MasterShell(root, access=sign_in(isolated_database, "100"))
    assert shell._active_module_id == "part_builder"
    shell.open_module("master_schedule")
    frame = shell._containers["master_schedule"].winfo_children()[0]
    assert all(frame.notebook.tab(tab, "state") == "normal" for tab in frame.notebook.tabs())
    assert "Users & Permissions..." in _database_menu_labels(shell)
    assert "Backup Settings..." in _database_menu_labels(shell)


@pytest.mark.parametrize("number,allowed,name", [("200", False, "Sam Shop"), ("100", True, "Ann Admin")])
def test_cpi_updates_are_administrator_only(isolated_database, root, number, allowed, name):
    from qms_common.administrator import is_administrator

    _setup()
    shell = MasterShell(root, access=sign_in(isolated_database, number))
    assert shell.cpi_updater.allowed is allowed
    assert is_administrator(root) is allowed
    assert shell.cpi_updater.updated_by == name


def test_unrestricted_shell_may_update_cpi(isolated_database, root):
    from qms_common.administrator import is_administrator

    shell = MasterShell(root)
    assert shell.cpi_updater.allowed is True and is_administrator(root) is True


def _inspection_job_tab(shell):
    from inspection_front_end.gui.job_info import JobInfoFrame

    assert shell.open_module("inspection_front_end")
    notebook = shell._containers["inspection_front_end"].winfo_children()[0]
    return next(widget for widget in (notebook.nametowidget(tab) for tab in notebook.tabs())
                if isinstance(widget, JobInfoFrame))


@pytest.mark.parametrize("number,name,offered", [
    ("200", "Sam Shop", ["Sam Shop"]),
    ("100", "Ann Admin", ["Ann Admin", "Nick Norole", "Olive Office", "Sam Shop"]),
])
def test_inspector_defaults_to_the_signed_in_employee_and_non_admins_are_limited_to_themselves(
        isolated_database, root, number, name, offered):
    _setup()
    shell = MasterShell(root, access=sign_in(isolated_database, number))
    job = _inspection_job_tab(shell)
    assert job.inspector_var.get() == name
    job.inspector_box.tk.call(job.inspector_box.cget("postcommand"))
    assert list(job.inspector_box.cget("values")) == offered
    assert not job._job_form_has_content()


def test_inspector_is_an_open_pulldown_of_active_employees_when_sign_in_is_off(isolated_database, root):
    _setup(enabled=False)
    job = _inspection_job_tab(MasterShell(root))
    assert job.inspector_var.get() == ""
    job.inspector_box.tk.call(job.inspector_box.cget("postcommand"))
    assert list(job.inspector_box.cget("values")) == [
        "Ann Admin", "Nick Norole", "Olive Office", "Sam Shop"]


@pytest.mark.parametrize("number,who", [("200", "sam"), ("300", "olive"), ("100", None)])
def test_time_tracker_is_locked_to_the_signed_in_employee_unless_admin(isolated_database, root, number, who):
    ids = _setup()
    shell = MasterShell(root, access=sign_in(isolated_database, number))
    assert shell.open_module("time_tracker")
    frame = shell._containers["time_tracker"].winfo_children()[0]
    if who:
        assert frame.locked_employee_id == frame.employee_id == ids[who]
        assert list(frame.employees.values()) == [ids[who]]
    else:
        assert frame.locked_employee_id == ""
        assert set(ids.values()) <= set(frame.employees.values())
    assert FULL_ACCESS.own_time_only == ""

def test_picker_keeps_window_open_when_sign_in_fails(isolated_database, root, messages):
    _setup()
    registry = database.DatabaseRegistry()
    registry.remember(isolated_database)
    calls = []

    def authorize(path, number):
        calls.append(number)
        sign_in(path, number)

    picker = DatabasePicker(root, registry, authorize=authorize)
    picker.employee_number.set("999")
    picker._attach(isolated_database)
    assert picker.window.winfo_exists() and picker.selected_path is None
    assert messages[-1][0] == "Sign In" and "not found" in messages[-1][1]
    picker.employee_number.set("200")
    picker._attach(isolated_database)
    assert picker.selected_path == isolated_database.resolve()
    assert calls == ["999", "200"]


def test_picker_without_authorize_has_no_employee_field(root):
    picker = DatabasePicker(root, database.DatabaseRegistry())
    assert not hasattr(picker, "employee_entry")
    picker.cancel()


def test_recovery_restores_permissions(isolated_database, tmp_path):
    from erp_api.recovery import restore_database_from_exports

    ids = _setup()
    snapshot = database.create_recovery_snapshot()
    target = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    assert sign_in(target, "200").employee_name == "Sam Shop"
    database.configure_database(target)
    restored = AccessStore.load()
    assert restored.enabled and restored.employee_roles[ids["sam"]] == {SHOP_FLOOR_ROLE}
    assert {role.role_id for role in restored.roles} == {template.role_id for template in access_module.ROLE_TEMPLATES}


def test_users_and_permissions_dialog_saves_role_and_override(isolated_database, root, messages, monkeypatch):
    from master_front_end.access_dialog import ALLOW, AccessDialog

    ids = _setup()
    dialog = AccessDialog(root)
    dialog.employee_tree.selection_set(ids["nick"])
    dialog._show_employee()
    dialog.employee_role_var.set("Shop Floor")
    dialog._set_employee_role()
    dialog.override_tree.selection_set("invoicing")
    dialog._set_override(ALLOW)
    assert dialog.override_tree.set("invoicing", "result") == "Yes"
    assert dialog.save()
    nick = sign_in(isolated_database, "400")
    assert nick.module_allowed("invoicing") and nick.module_allowed("time_tracker")


def test_dialog_refuses_to_save_a_lockout(isolated_database, root, messages):
    from master_front_end.access_dialog import AccessDialog

    ids = _setup()
    dialog = AccessDialog(root)
    for employee_id in (ids["ann"],):
        dialog.employee_tree.selection_set(employee_id)
        dialog._show_employee()
        dialog.employee_role_var.set("Office")
        dialog._set_employee_role()
    assert dialog.save() is False
    assert dialog.window.winfo_exists()
    assert "Users & Permissions access" in messages[-1][1]
    dialog._dirty = False
    dialog.cancel()


def test_module_registry_jump_stops_when_denied(monkeypatch):
    from master_front_end import module_registry

    opened = []
    monkeypatch.setattr(module_registry, "_open_module", lambda module: opened.append(module) or False)
    module_registry._open_in_po_builder("po-1")  # would raise if it went on to the missing frame
    assert opened == ["po_builder"]


def test_permission_list_covers_every_module():
    from master_front_end.module_registry import MODULES

    keys = [key for key, _label in access_module.all_permissions()]
    assert set(entry.module_id for entry in MODULES) <= set(keys)
    assert keys[-1] == ADMIN_PERMISSION and keys.index(SCHEDULE_FULL_PERMISSION) == keys.index("master_schedule") + 1
