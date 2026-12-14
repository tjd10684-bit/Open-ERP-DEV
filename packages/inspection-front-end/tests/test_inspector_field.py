"""Inspector is a pull-down of active employees, defaulting to whoever signed in."""

import tkinter as tk
from tkinter import messagebox

import pytest

from employee_registry.persistence import Employee, EmployeeStore
from inspection_front_end.app import build_content
from inspection_front_end.gui.job_info import JobInfoFrame
from inspection_front_end.modules import inspectors
from inspection_front_end.modules.excel_storage import (
    Batch, Characteristic, InspectionPlan, InspectionWorkbook, create_workbook, load_workbook_data,
)
from qms_common import database
from qms_common.administrator import set_administrator, set_signed_in_employee
from qms_common.database import DatabaseError
from qms_common.session import autosave


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setenv("OPEN_ERP_DISABLE_DRAG_AND_DROP", "1")
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "erp.sqlite3"))
    people = {}
    for name, number, active in (("Sam Shop", "200", True), ("Ann Admin", "100", True),
                                 ("Bob Builder", "300", True), ("Ida Inactive", "500", False)):
        people[name] = EmployeeStore.save(Employee(name=name, employee_number=number, active=active))
    shown = []
    for name in ("showinfo", "showerror"):
        monkeypatch.setattr(messagebox, name, lambda *a, _name=name, **k: shown.append((_name, a[0], a[1])))
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: True)
    root = tk.Tk()
    root.withdraw()
    yield root, people, shown
    root.destroy()


def job_tab(root, *, signed_in=None, administrator=True):
    """Build the module as the shell does: the sign-in is recorded on the root first."""
    if signed_in:
        set_signed_in_employee(root, *signed_in)
    set_administrator(root, administrator)
    notebook = build_content(root)
    return next(widget for widget in (notebook.nametowidget(tab) for tab in notebook.tabs())
                if isinstance(widget, JobInfoFrame))


def open_list(job):
    job.inspector_box.tk.call(job.inspector_box.cget("postcommand"))
    return list(job.inspector_box.cget("values"))


def workbook(tmp_path, name, inspector):
    path = tmp_path / name
    plan = InspectionPlan(part_number="P-1", revision="A", customer="Acme",
                          characteristics=[Characteristic(balloon=1, nominal=1, plus_tolerance=0.1)])
    batch = Batch(batch_id="PO-1", part_number="P-1", revision="A", po_number="1", expected_quantity=1,
                  inspector=inspector)
    create_workbook(path, InspectionWorkbook(plan=plan, batch=batch))
    return path


def test_without_sign_in_the_field_is_a_pulldown_of_active_employees(shop):
    root, _people, shown = shop
    job = job_tab(root)
    assert str(job.inspector_box.cget("state")) == "readonly"
    assert job.inspector_var.get() == ""
    assert open_list(job) == ["Ann Admin", "Bob Builder", "Sam Shop"]
    EmployeeStore.save(Employee(name="Cy Newhire", employee_number="400"))
    assert open_list(job) == ["Ann Admin", "Bob Builder", "Cy Newhire", "Sam Shop"]
    job.inspector_var.set("Bob Builder")
    assert job.inspector_var.get() == "Bob Builder" and not shown


def test_a_signed_in_administrator_defaults_to_themselves_and_may_pick_anyone(shop):
    root, people, _shown = shop
    job = job_tab(root, signed_in=(people["Ann Admin"], "Ann Admin"), administrator=True)
    assert job.inspector_var.get() == "Ann Admin"
    assert open_list(job) == ["Ann Admin", "Bob Builder", "Sam Shop"]


def test_a_signed_in_employee_defaults_to_themselves_and_can_only_choose_themselves(shop, monkeypatch):
    root, people, shown = shop
    job = job_tab(root, signed_in=(people["Sam Shop"], "Sam Shop"), administrator=False)
    assert job.inspector_var.get() == "Sam Shop"
    monkeypatch.setattr(inspectors.EmployeeStore, "list_employees",
                        lambda **_k: (_ for _ in ()).throw(AssertionError("registry must not be needed")))
    assert open_list(job) == ["Sam Shop"] and not shown


def test_the_signed_in_default_is_not_unsaved_work_and_new_job_restores_it(shop):
    root, people, _shown = shop
    job = job_tab(root, signed_in=(people["Sam Shop"], "Sam Shop"), administrator=False)
    assert not job._job_form_has_content()
    assert autosave(job) is None
    job.inspector_var.set("Bob Builder")
    assert job._job_form_has_content()
    job.new_job()
    assert job.inspector_var.get() == "Sam Shop" and not job._job_form_has_content()
    job.inspector_var.set("")
    assert job._job_form_has_content()
    job.clear_job_fields()
    assert job.inspector_var.get() == "Sam Shop"


def test_without_sign_in_a_blank_inspector_is_still_untouched(shop):
    root, _people, _shown = shop
    job = job_tab(root)
    assert not job._job_form_has_content() and autosave(job) is None
    job.inspector_var.set("Ann Admin")
    assert job._job_form_has_content()
    job.clear_job_fields()
    assert job.inspector_var.get() == ""


def test_a_saved_inspector_loads_as_recorded_even_when_it_is_not_the_signed_in_employee(shop, tmp_path):
    root, people, _shown = shop
    job = job_tab(root, signed_in=(people["Sam Shop"], "Sam Shop"), administrator=False)
    path = workbook(tmp_path, "bob.xlsx", "Bob Builder")
    assert job.load_job(path, notify=False)
    assert job.inspector_var.get() == "Bob Builder"
    assert job.inspection_frame.batch.inspector == "Bob Builder"
    assert open_list(job) == ["Sam Shop"]
    assert job.inspector_var.get() == "Bob Builder"
    assert load_workbook_data(path).batch.inspector == "Bob Builder"


def test_a_job_with_no_inspector_gets_the_signed_in_employee_without_touching_the_file(shop, tmp_path):
    root, people, _shown = shop
    job = job_tab(root, signed_in=(people["Sam Shop"], "Sam Shop"), administrator=False)
    path = workbook(tmp_path, "blank.xlsx", "")
    before = path.read_bytes()
    assert job.load_job(path, notify=False)
    assert job.inspector_var.get() == "Sam Shop"
    assert job.inspection_frame.batch.inspector == "Sam Shop"
    assert path.read_bytes() == before and load_workbook_data(path).batch.inspector == ""


def test_a_job_with_no_inspector_stays_blank_when_nobody_is_signed_in(shop, tmp_path):
    root, _people, _shown = shop
    job = job_tab(root)
    assert job.load_job(workbook(tmp_path, "blank.xlsx", ""), notify=False)
    assert job.inspector_var.get() == "" and job.inspection_frame.batch.inspector == ""


def test_a_saved_name_that_is_not_in_the_registry_stays_displayed(shop, tmp_path):
    root, _people, shown = shop
    job = job_tab(root)
    assert job.load_job(workbook(tmp_path, "old.xlsx", "Retired Rita"), notify=False)
    assert job.inspector_var.get() == "Retired Rita"
    assert open_list(job) == ["Ann Admin", "Bob Builder", "Sam Shop"]
    assert job.inspector_var.get() == "Retired Rita" and not shown
    job.inspector_var.set("Ida Inactive")
    assert "Ida Inactive" not in open_list(job) and job.inspector_var.get() == "Ida Inactive"


def test_registry_failures_are_reported_when_the_list_opens_not_when_the_screen_builds(shop, monkeypatch):
    root, people, shown = shop

    def unavailable(**_kwargs):
        raise DatabaseError("Registry unavailable")

    monkeypatch.setattr(inspectors.EmployeeStore, "list_employees", unavailable)
    job = job_tab(root)
    assert not shown
    job.inspector_var.set("Bob Builder")
    assert open_list(job) in ([], ())
    assert len(shown) == 1 and shown[0][0] == "showerror"
    assert shown[0][1:] == ("Inspector List Failed", "Registry unavailable")
    assert job.inspector_var.get() == "Bob Builder"


def test_an_empty_registry_tells_the_user_where_to_add_employees(shop, monkeypatch):
    root, _people, shown = shop
    monkeypatch.setattr(inspectors.EmployeeStore, "list_employees", lambda **_k: [])
    job = job_tab(root)
    assert open_list(job) in ([], ())
    assert shown and shown[0][0] == "showinfo" and "Employee Registry" in shown[0][2]


def test_inspection_date_choose_button_uses_the_shared_date_picker(shop, monkeypatch):
    from inspection_front_end.gui import job_info

    root, _people, _shown = shop
    job = job_tab(root)
    opened = []

    def picker(parent, initial, on_select, title):
        opened.append((parent, initial, title))
        on_select("2026-12-18")

    monkeypatch.setattr(job_info, "DatePicker", picker)
    job.inspection_date_var.set("2026-12-14")
    entry = next(w for w in _walk(job) if isinstance(w, tk.ttk.Entry)
                 and str(w.cget("textvariable")) == str(job.inspection_date_var))
    button = next(w for w in entry.master.winfo_children()
                  if isinstance(w, tk.ttk.Button) and w.cget("text") == "Choose...")
    button.invoke()
    assert opened == [(job, "2026-12-14", "Inspection Date")]
    assert job.inspection_date_var.get() == "2026-12-18"


def _walk(widget):
    for child in widget.winfo_children():
        yield child
        yield from _walk(child)


def test_duplicate_names_are_offered_once_and_blank_names_never():
    class Stub:
        calls = [Employee(name="Pat Lee"), Employee(name=" pat lee "), Employee(name="  "), Employee(name="Al Roe")]

        @classmethod
        def list_employees(cls, **_kwargs):
            return cls.calls

    original = inspectors.EmployeeStore
    inspectors.EmployeeStore = Stub
    try:
        assert inspectors.inspector_choices("", restricted=False) == ["Pat Lee", "Al Roe"]
        assert inspectors.inspector_choices("Pat Lee", restricted=True) == ["Pat Lee"]
        assert inspectors.inspector_choices("", restricted=True) == []
    finally:
        inspectors.EmployeeStore = original
