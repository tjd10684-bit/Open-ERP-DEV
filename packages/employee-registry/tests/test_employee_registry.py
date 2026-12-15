import json
import tkinter as tk
from dataclasses import asdict

import pytest

from employee_registry.gui import EmployeeRegistryFrame, show_registry
from employee_registry.persistence import Employee, EmployeeStore
from qms_common import database
from qms_common.session import autosave, is_participant


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = database.create_database_file(tmp_path / "erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return path


@pytest.fixture
def frame(selected_database):
    root = tk.Tk()
    root.withdraw()
    screen = EmployeeRegistryFrame(root)
    screen.pack()
    root.update()
    yield screen
    root.destroy()


def test_employee_roundtrip_and_inactive_filter(selected_database):
    employee = Employee(name="Alex", cell_phone="555-0100", email="alex@example.com")
    EmployeeStore.save(employee)
    assert EmployeeStore.load(employee.entity_id) == employee
    EmployeeStore.save(Employee(name="Alex"))
    assert len(EmployeeStore.list_employees()) == 2
    employee.active = False
    EmployeeStore.save(employee)
    assert employee not in EmployeeStore.list_employees()
    assert employee in EmployeeStore.list_employees(include_inactive=True)
    with pytest.raises(ValueError, match="name is required"):
        EmployeeStore.save(Employee())


def detailed_employee():
    return Employee(
        name="Alex", employee_number="EMP-100", job_title="Machinist", department="Production",
        employment_type="Full-time", hire_date="2025-01-02", end_date="2026-10-17",
        mailing_address="100 Example St\nExample City, PA 15001",
        cell_phone="personal-cell", email="personal@example.com", work_phone="work-main",
        work_cell_phone="work-cell", work_email="work@example.com", emergency_contact_name="Taylor",
        emergency_contact_relationship="Sibling", emergency_contact_phone="emergency-phone",
        pay_rate="25.50", pay_basis="Hourly", notes="Line one\nLine two",
    )


def test_detailed_employee_roundtrip_and_unique_optional_number(selected_database):
    employee = detailed_employee()
    EmployeeStore.save(employee)
    assert EmployeeStore.load(employee.entity_id) == employee
    assert EmployeeStore.list_employees() == [employee]
    with pytest.raises(ValueError, match="already assigned"):
        EmployeeStore.save(Employee(name="Another", employee_number="emp-100"))
    EmployeeStore.save(employee)
    EmployeeStore.save(Employee(name="No number"))
    EmployeeStore.save(Employee(name="Also no number"))
    employee.pay_basis = "Annual salary"
    employee.pay_rate = "55000"
    EmployeeStore.save(employee)
    assert EmployeeStore.load(employee.entity_id).pay_rate == "55000"


@pytest.mark.parametrize("field,value,match", [
    ("hire_date", "2025-02-29", "Hire date"),
    ("hire_date", "20250102", "YYYY-MM-DD"),
    ("end_date", "2020-01-01", "before hire date"),
    ("pay_rate", "-1", "between"),
    ("pay_rate", "NaN", "between"),
    ("pay_rate", "Infinity", "between"),
    ("pay_rate", "1000000000", "between"),
    ("pay_rate", "12.345", "two decimal"),
    ("pay_rate", "abc", "amount"),
    ("pay_basis", "Weekly", "Hourly"),
    ("employment_type", "Unknown", "employment type"),
])
def test_employee_validation(selected_database, field, value, match):
    employee = detailed_employee()
    setattr(employee, field, value)
    with pytest.raises(ValueError, match=match):
        EmployeeStore.save(employee)
    assert EmployeeStore.list_employees() == []


def test_legacy_schema_keeps_personal_contacts_without_copying_to_work(selected_database):
    with database.open_connection() as connection:
        connection.execute(
            "CREATE TABLE employees (id TEXT PRIMARY KEY, name TEXT NOT NULL, "
            "cell_phone TEXT NOT NULL, email TEXT NOT NULL, active INTEGER NOT NULL)"
        )
        connection.execute("INSERT INTO employees VALUES ('old','Legacy','personal','old@example.com',1)")
    employee = EmployeeStore.load("old")
    assert employee == Employee(entity_id="old", name="Legacy", cell_phone="personal", email="old@example.com")
    assert employee.work_email == employee.work_cell_phone == employee.pay_rate == ""
    assert employee.pay_basis == "Hourly"


@pytest.mark.parametrize("pay_rate", ["", "0", "0.00", "25.50", "999999999.99"])
def test_optional_and_boundary_pay_amounts(selected_database, pay_rate):
    employee = Employee(name="Alex", pay_rate=pay_rate)
    EmployeeStore.save(employee)
    assert EmployeeStore.load(employee.entity_id).pay_rate == pay_rate


def test_detailed_ui_save_draft_and_legacy_reset(frame):
    employee = detailed_employee()
    frame._use(employee)
    assert frame._snapshot() == {
        key: value for key, value in asdict(employee).items() if key not in ("entity_id", "updated_at")
    }
    frame._save()
    assert EmployeeStore.load(employee.entity_id) == employee
    frame.field_vars["pay_rate"].set("not valid")
    frame.text_widgets["notes"].insert(tk.END, "\nUnfinished note")
    result = autosave(frame)
    assert result.status == "draft"
    draft = json.loads(json.dumps(result.draft))
    frame._use(Employee())
    frame.session_restore(draft)
    assert frame.field_vars["pay_rate"].get() == "not valid"
    assert frame.text_widgets["notes"].get("1.0", "end-1c").endswith("Unfinished note")
    assert frame.has_unsaved_changes()
    frame.session_restore({"entity_id": "legacy", "fields": {"name": "Old draft", "email": "personal"}})
    assert frame.field_vars["work_email"].get() == ""
    assert frame.field_vars["pay_basis"].get() == "Hourly"
    assert frame.text_widgets["notes"].get("1.0", "end-1c") == ""


def test_documents_require_saved_employee_and_use_saved_identity(frame, monkeypatch, tmp_path):
    infos = []
    monkeypatch.setattr("employee_registry.gui.messagebox.showinfo", lambda *a, **k: infos.append(a))
    frame._documents()
    assert "Save the employee" in infos[0][1]
    employee = detailed_employee()
    frame._use(employee)
    frame._save()
    frame.name_var.set("Unsaved name")
    roots = []

    received = []

    def opened(parent, title, resolver, files):
        roots.append(resolver(tmp_path))
        received.append(files)

    monkeypatch.setattr("employee_registry.gui.open_record_documents", opened)
    frame._documents(("contract.pdf",))
    assert received == [("contract.pdf",)]
    folder = roots[0]
    assert folder.parent.name == "500 EMPLOYEES"
    assert folder.name.startswith("Alex - ")
    assert employee.entity_id in folder.name
    assert "Unsaved name" not in folder.name
    employee.name = "Renamed"
    EmployeeStore.save(employee)
    frame._documents()
    assert roots[-1] == folder


def test_employee_folders_distinguish_duplicate_names_and_preserve_files(selected_database, tmp_path):
    from employee_registry.folders import ensure_employee_folder
    from qms_common.record_folders import EMPLOYEE, get_record_folder

    first, second = Employee(name="Same Name"), Employee(name="Same Name")
    EmployeeStore.save(first)
    EmployeeStore.save(second)
    folder = ensure_employee_folder(tmp_path, first)
    contract = folder / "contract.txt"
    contract.write_text("synthetic contract")
    assert ensure_employee_folder(tmp_path, second) != folder
    first.active = False
    first.name = "New Name"
    EmployeeStore.save(first)
    assert ensure_employee_folder(tmp_path, first) == folder
    assert contract.read_text() == "synthetic contract"
    assert get_record_folder(EMPLOYEE, first.entity_id)
    moved = folder.rename(folder.with_name("Renamed in Explorer"))
    assert ensure_employee_folder(tmp_path, first) == moved
    assert (moved / "contract.txt").read_text() == "synthetic contract"


@pytest.mark.parametrize("geometry", ["760x600", "1000x760"])
def test_profile_tabs_remain_reachable_at_small_sizes(frame, geometry):
    from tkinter import ttk
    from qms_common.report_widgets import ScrollableTab

    root = frame.winfo_toplevel()
    root.geometry(geometry)
    root.deiconify()
    root.update()
    panes = next(child for child in frame.winfo_children() if isinstance(child, ttk.Panedwindow))
    listing = frame.nametowidget(panes.panes()[0])
    open_button = next(child for child in listing.winfo_children() if isinstance(child, ttk.Button))
    assert open_button.winfo_ismapped()
    assert open_button.winfo_y() + open_button.winfo_height() <= listing.winfo_height()
    editor = frame.nametowidget(panes.panes()[1])
    notebook = next(child for child in editor.winfo_children() if isinstance(child, ttk.Notebook))
    assert len(notebook.tabs()) == 4
    for identity in notebook.tabs():
        notebook.select(identity)
        root.update()
        tab = frame.nametowidget(identity)
        assert isinstance(tab, ScrollableTab)
        assert tab.canvas.winfo_height() > 100
        assert tab._wheel_enabled
        tab.canvas.yview_moveto(1)
        root.update()
        assert tab.canvas.yview()[1] == 1


def test_new_open_save_and_discard_guards(frame, monkeypatch):
    frame.name_var.set("Alex")
    frame.cell_var.set("555-0100")
    frame._save()
    first_id = frame.employee.entity_id
    assert not frame.has_unsaved_changes()
    frame._new()
    assert not frame.name_var.get()
    frame.records.tree.selection_set(first_id)
    frame._open_selected()
    assert frame.name_var.get() == "Alex"
    frame.name_var.set("Unsaved")
    monkeypatch.setattr("employee_registry.gui.messagebox.askyesnocancel", lambda *a, **k: None)
    frame._new()
    assert frame.name_var.get() == "Unsaved"
    monkeypatch.setattr("employee_registry.gui.messagebox.askyesnocancel", lambda *a, **k: False)
    frame._new()
    assert frame.name_var.get() == ""


def test_new_employee_yes_saves_first_and_a_refused_save_keeps_the_screen(frame, monkeypatch):
    frame.name_var.set("Saved First")
    monkeypatch.setattr("employee_registry.gui.messagebox.askyesnocancel", lambda *a, **k: True)
    frame._new()
    assert frame.name_var.get() == ""
    assert [e.name for e in EmployeeStore.list_employees()] == ["Saved First"]
    errors = []
    monkeypatch.setattr("employee_registry.gui.messagebox.showerror", lambda *a, **k: errors.append(a))
    frame.cell_var.set("555-0100")
    frame._new()
    assert errors and frame.cell_var.get() == "555-0100"
    assert len(EmployeeStore.list_employees()) == 1


def test_session_autosave_and_invalid_draft(frame):
    assert is_participant(frame)
    assert autosave(frame) is None
    frame.name_var.set("Alex")
    assert autosave(frame).status == "saved"
    frame.name_var.set("")
    frame.cell_var.set("555-0100")
    result = autosave(frame)
    assert result.status == "draft"
    draft = json.loads(json.dumps(result.draft))
    frame._use(Employee())
    frame.session_restore(draft)
    assert frame.cell_var.get() == "555-0100"
    assert frame.has_unsaved_changes()


def test_registry_modal_close_keeps_unsaved_edit_on_decline(selected_database, monkeypatch):
    root = tk.Tk()
    root.withdraw()
    monkeypatch.setattr("employee_registry.gui.messagebox.askyesnocancel", lambda *a, **k: None)
    checked = []

    def interact():
        dialog = next(child for child in root.winfo_children() if isinstance(child, tk.Toplevel))
        screen = dialog.winfo_children()[0]
        screen.name_var.set("Unsaved")
        dialog.tk.call("eval", dialog.protocol("WM_DELETE_WINDOW"))
        checked.append(dialog.winfo_exists())
        dialog.destroy()

    try:
        root.after(50, interact)
        show_registry(root)
        assert checked == [1]
        assert EmployeeStore.list_employees() == []
    finally:
        root.destroy()


def test_save_after_someone_else_changed_the_employee_asks_before_replacing(frame, monkeypatch):
    from employee_registry import gui
    from qms_common.database import StaleRecordError

    employee = detailed_employee()
    EmployeeStore.save(employee)
    frame._use(EmployeeStore.load(employee.entity_id))

    def edit_elsewhere(**changes):
        other = EmployeeStore.load(employee.entity_id)
        for name, value in changes.items():
            setattr(other, name, value)
        EmployeeStore.save(other)

    edit_elsewhere(job_title="Lead machinist")
    with pytest.raises(StaleRecordError, match="changed by someone else"):
        EmployeeStore.save(employee)
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *args, **kwargs: pytest.fail(args[1]))
    answers = iter([None, False, True])
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *args, **kwargs: next(answers))

    frame.field_vars["department"].set("Quality")
    frame._save()  # Cancel: keep editing, nothing saved.
    assert frame.field_vars["department"].get() == "Quality"
    assert EmployeeStore.load(employee.entity_id).department == "Production"

    frame._save()  # No: discard edits and load their version.
    assert (frame.field_vars["job_title"].get(), frame.field_vars["department"].get()) == (
        "Lead machinist", "Production")
    assert not frame.has_unsaved_changes()

    frame.field_vars["department"].set("Quality")
    edit_elsewhere(notes="Changed elsewhere")
    frame._save()  # Yes: replace their changes with this screen's.
    saved = EmployeeStore.load(employee.entity_id)
    assert (saved.department, saved.notes) == ("Quality", "Line one\nLine two")
    assert not frame.has_unsaved_changes()
