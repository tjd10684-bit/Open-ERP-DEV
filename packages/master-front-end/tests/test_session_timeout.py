"""Idle session timeout in the shell: warning, unattended save, drafts, lock and recovery."""

import tkinter as tk

import pytest

from master_front_end import session_timeout as timeout_module
from master_front_end.shell import MasterShell
from qms_common import database
from qms_common.session import DraftStore, SessionSaveResult, get_timeout_minutes


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def shell(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "erp.sqlite3"))
    root = tk.Tk()
    root.withdraw()
    shell = MasterShell(root)
    clock = Clock()
    timer = shell.session_timeout
    timer.clock = clock
    timer.last_activity = clock()
    closed = []
    timer.on_timeout_closed = lambda: closed.append(True)
    yield shell, clock, closed
    root.destroy()


def fill_valid_purchase(frame):
    frame.supplier_var.set("McMaster-Carr")
    frame.date_var.set("2026-09-21")
    frame.reference_var.set("TIMEOUT-1")
    frame.description.insert("1.0", "Stock")
    frame.category_var.set("MATERIALS")
    frame.qty_var.set("1")
    frame.price_var.set("9")


def test_employee_dialog_draft_restores_in_employee_registry(shell):
    from employee_registry.gui import EmployeeRegistryFrame

    shell, _clock, _closed = shell
    shell.open_module("quote_builder")
    container = shell._containers["quote_builder"]
    dialog = tk.Toplevel(container)
    employee = EmployeeRegistryFrame(dialog)
    employee.pack()
    employee.cell_var.set("555-0100")
    report = timeout_module.save_open_work([("quote_builder", container)])
    assert len(report.drafts) == 1
    draft = DraftStore().list()[0]
    assert draft.module_id == "employee_registry"
    assert draft.session_key == "employee_registry.employee"
    dialog.destroy()
    assert shell.restore_draft(draft)
    recovered = shell._containers["employee_registry"].winfo_children()[0]
    assert recovered.cell_var.get() == "555-0100"
    assert recovered.has_unsaved_changes()


def test_time_tracker_unfinished_session_restores_in_tracker(shell):
    from employee_registry.persistence import Employee, EmployeeStore

    shell, _clock, _closed = shell
    EmployeeStore.save(Employee(name="Alex"))
    shell.open_module("time_tracker")
    container = shell._containers["time_tracker"]
    frame = container.winfo_children()[0]
    frame.start_picker.hour.set("unfinished")
    frame.notes.insert("1.0", "Unfinished work session")
    report = timeout_module.save_open_work([("time_tracker", container)])
    assert len(report.drafts) == 1
    draft = DraftStore().list()[0]
    assert draft.module_id == "time_tracker"
    frame._use()
    assert shell.restore_draft(draft)
    assert frame.start_picker.hour.get() == "unfinished"
    assert frame.notes.get("1.0", "end-1c") == "Unfinished work session"
    assert frame.has_unsaved_changes()


def test_warning_appears_two_minutes_before_and_activity_dismisses_it(shell):
    shell, clock, closed = shell
    timer = shell.session_timeout
    assert timer.minutes == 60
    clock.now += 57 * 60
    timer.check()
    assert timer.warning is None
    clock.now += 60
    timer.check()
    assert timer.warning is not None and timer.warning.attributes("-topmost")
    assert "2:00" in timer.countdown_var.get()
    timer.touch()
    assert timer.warning is None
    assert timer.idle_seconds() == 0
    clock.now += 59 * 60
    timer.check()
    assert not timer.timed_out and not closed


def test_pointer_motion_counts_only_when_it_moves(shell):
    shell, clock, _closed = shell
    timer = shell.session_timeout
    clock.now += 600
    timer._pointer = (5, 5)
    timer._on_activity(type("E", (), {"type": tk.EventType.Motion, "x_root": 5, "y_root": 5})())
    assert timer.idle_seconds() == 600
    timer._on_activity(type("E", (), {"type": tk.EventType.Motion, "x_root": 6, "y_root": 5})())
    assert timer.idle_seconds() == 0
    clock.now += 30
    timer._on_activity(type("E", (), {"type": tk.EventType.KeyPress})())
    assert timer.idle_seconds() == 0


def test_timeout_saves_valid_work_keeps_drafts_and_locks(shell):
    shell, clock, closed = shell
    timer = shell.session_timeout
    shell.open_module("expense_tracker")
    expense = shell._containers["expense_tracker"].winfo_children()[0]
    fill_valid_purchase(expense)
    shell.open_module("finance")
    finance = shell._containers["finance"].winfo_children()[0]
    finance.name_var.set("Half Done")
    finance.tax_var.set("lots")

    clock.now += 60 * 60
    timer.check()

    report = timer.report
    assert timer.timed_out and timer.warning is None
    assert [result.session_key for result in report.saved] == ["expense_tracker.purchase"]
    assert [result.session_key for result in report.drafts] == ["finance.scenario"]
    assert not expense.has_unsaved_changes()
    assert shell._backup_after_id is None
    message = report.message(60)
    assert "Kept as drafts" in message and "restart Open ERP before starting any new work" in message
    assert timer.lock is not None and timer.lock.attributes("-topmost")
    (record,) = DraftStore().list()
    assert record.module_id == "finance"
    snapshots = list((database.get_database_path().parent / "erp_backups").iterdir())
    assert snapshots
    timer.check()
    assert len(DraftStore().list()) == 1
    timer._finish()
    assert closed == [True] and timer.lock is None


def test_draft_reopens_in_its_module_from_the_drafts_dialog(shell):
    shell, clock, _closed = shell
    shell.open_module("finance")
    finance = shell._containers["finance"].winfo_children()[0]
    finance.name_var.set("Recover Me")
    finance.tax_var.set("lots")
    report = timeout_module.save_open_work(shell._built_modules())
    assert len(report.drafts) == 1
    finance.name_var.set("Default")
    finance.tax_var.set("0")
    finance._saved_snapshot = finance._snapshot()
    shell.open_module("part_builder")

    dialog = shell.show_drafts()
    assert len(dialog.tree.get_children()) == 1
    assert dialog.tree.item("0", "values")[0] == "Finance"
    dialog.open_selected()

    assert shell._active_module_id == "finance"
    assert finance.name_var.get() == "Recover Me" and finance.tax_var.get() == "lots"
    assert finance.has_unsaved_changes()
    assert DraftStore().list() == []
    assert not dialog.window.winfo_exists()


def test_tk_keeps_incompatible_qt_drafts_instead_of_discarding_extra_state(shell, monkeypatch):
    shell, _clock, _closed = shell
    errors = []
    monkeypatch.setattr("master_front_end.shell.messagebox.showerror", lambda _title, text, **_kwargs: errors.append(text))
    examples = (
        ("part_builder", "part_builder.part", "line_editor"),
        ("quote_builder", "quote_builder.quote", "saved_customer"),
        ("po_builder", "po_builder.purchase_order", "baseline"),
        ("invoicing", "invoicing.invoice", "data"),
        ("expense_tracker", "expense_tracker.purchase", "snapshot"),
        ("finance", "finance.scenario", "original_scenario"),
        ("material_planner", "material_planner.plan", "baseline"),
        ("material_certificates", "material_certificates.certificate", "original_certificate"),
        ("inspection_front_end", "inspection_front_end.plan", "original_signature"),
        ("inspection_front_end", "inspection_front_end.inspection", "source_signature"),
        ("inspection_front_end", "inspection_front_end.in_process", "source_signature"),
    )
    store = DraftStore()
    for module, key, marker in examples:
        path = store.save(module, SessionSaveResult(key, "Qt draft", "draft", "", {marker: None}))
        dialog = shell.show_drafts()
        dialog.open_selected()
        assert path.exists() and dialog.window.winfo_exists()
        assert "reopen it in the Qt client" in errors[-1]
        dialog.window.destroy()
        store.delete(store.list()[0])


def test_session_timeout_setting_applies_to_the_running_timer(shell, monkeypatch):
    shell, _clock, _closed = shell
    monkeypatch.setattr(timeout_module.simpledialog, "askinteger", lambda *a, **k: 15)
    monkeypatch.setattr(timeout_module.messagebox, "showinfo", lambda *a, **k: None)
    monkeypatch.setattr("master_front_end.shell.messagebox.showinfo", lambda *a, **k: None)
    shell._change_session_timeout()
    assert shell.session_timeout.minutes == 15
    assert get_timeout_minutes() == 15
    menu = shell._menu_model.nametowidget(shell._menu_model.entrycget("Database", "menu"))
    labels = [menu.entrycget(i, "label") for i in range(menu.index("end") + 1) if menu.type(i) == "command"]
    assert "Session Timeout..." in labels and "Unsaved Drafts..." in labels


def test_normal_close_stops_the_timer(shell, monkeypatch):
    shell, _clock, _closed = shell
    monkeypatch.setattr("master_front_end.shell.create_recovery_snapshot", lambda: None)
    destroyed = []
    monkeypatch.setattr(shell.root, "destroy", lambda: destroyed.append(True))
    shell._close()
    assert destroyed and shell.session_timeout._check_id is None
