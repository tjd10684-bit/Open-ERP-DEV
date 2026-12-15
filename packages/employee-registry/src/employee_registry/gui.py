"""Employee profiles and documents; inactive records retain historical references."""

from __future__ import annotations

import tkinter as tk
from dataclasses import asdict
from tkinter import messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from qms_common.database import DatabaseError, StaleRecordError
from qms_common.document_window import open_record_documents
from qms_common.gui_helpers import center_window
from qms_common.save_shortcut import SaveButton
from qms_common.record_picker import RecordList
from qms_common.session import write_variables
from qms_common.unsaved_changes import confirm_unsaved_changes
from qms_common.report_widgets import ScrollableTab

from .folders import ensure_employee_folder
from .persistence import EMPLOYMENT_TYPES, PAY_BASES, Employee, EmployeeStore


def show_registry(parent: tk.Misc, store=None) -> None:
    dialog = tk.Toplevel(parent)
    dialog.title("Employee Registry")
    dialog.transient(parent.winfo_toplevel())
    dialog.geometry("1000x760")
    dialog.minsize(760, 600)
    frame = EmployeeRegistryFrame(dialog, store=store)
    frame.pack(fill=tk.BOTH, expand=True)

    def close() -> None:
        if frame._confirm_discard():
            dialog.destroy()

    dialog.protocol("WM_DELETE_WINDOW", close)
    dialog.bind("<Escape>", lambda _event: close())
    center_window(dialog, parent)
    dialog.grab_set()
    dialog.wait_window()


class EmployeeRegistryFrame(ttk.Frame):
    session_key = "employee_registry.employee"
    session_module_id = "employee_registry"

    def __init__(self, parent: tk.Misc, store=None) -> None:
        super().__init__(parent, padding=16)
        # An injected store routes this screen through the API; the default stays local.
        self._store = store if store is not None else EmployeeStore
        self.employee = Employee()
        toolbar = ttk.Frame(self)
        toolbar.pack(fill=tk.X, pady=(0, 12))
        for text, command in (("New Employee", self._new), ("Save", self._save),
                              ("Documents...", self._documents), ("Refresh", self.refresh)):
            button = SaveButton if text == "Save" else ttk.Button
            button(toolbar, text=text, command=command).pack(side=tk.LEFT, padx=(0, 8))
        self.show_inactive = tk.BooleanVar(self)
        ttk.Checkbutton(toolbar, text="Show inactive", variable=self.show_inactive,
                        command=self.refresh).pack(side=tk.LEFT)
        panes = ttk.Panedwindow(self, orient=tk.VERTICAL)
        panes.pack(fill=tk.BOTH, expand=True)
        listing = ttk.Frame(panes)
        listing.rowconfigure(0, weight=1)
        listing.columnconfigure(0, weight=1)
        self.records = RecordList(listing, [], (
            ("employee_number", "Employee #", 110), ("name", "Employee", 180),
            ("job_title", "Job Title", 140), ("department", "Department", 120),
            ("work_email", "Work Email", 200), ("status", "Status", 90),
        ))
        self.records.grid(row=0, column=0, sticky=tk.NSEW)
        self.records.enable_typeahead("name")
        self.records.tree.bind("<Double-1>", lambda _event: self._open_selected())
        self.records.tree.configure(height=5)
        ttk.Button(listing, text="Open Selected", command=self._open_selected).grid(
            row=1, column=0, sticky=tk.W, pady=8,
        )
        panes.add(listing, weight=1)
        editor = ttk.Frame(panes)
        panes.add(editor, weight=2)
        ttk.Label(
            editor, text="Employee Profile - pay and documents are shared with anyone who can access this database/folder.",
            style="Hint.TLabel", wraplength=700,
        ).pack(anchor=tk.W, pady=(0, 8))
        notebook = ttk.Notebook(editor)
        notebook.pack(fill=tk.BOTH, expand=True)
        self.field_vars = {
            key: tk.StringVar(self, value=value)
            for key, value in asdict(self.employee).items() if key not in ("entity_id", "active", "updated_at")
        }
        self.name_var = self.field_vars["name"]
        self.cell_var = self.field_vars["cell_phone"]
        self.email_var = self.field_vars["email"]
        self.active_var = tk.BooleanVar(self, value=True)
        self.text_widgets = {}
        groups = (
            ("Employee", (("name", "Name *"), ("employee_number", "Employee #"),
                          ("job_title", "Job title"), ("department", "Department"),
                          ("employment_type", "Employment type"))),
            ("Contacts", (("cell_phone", "Personal cell"), ("email", "Personal email"),
                          ("mailing_address", "Mailing address"), ("work_phone", "Work phone"),
                          ("work_cell_phone", "Work cell (printed on quotes)"),
                          ("work_email", "Work email (printed on quotes)"))),
            ("Employment / Pay", (("hire_date", "Hire date (YYYY-MM-DD)"),
                                  ("end_date", "End date (YYYY-MM-DD)"),
                                  ("pay_rate", "Pay amount (optional)"), ("pay_basis", "Pay basis"))),
            ("Emergency / Notes", (("emergency_contact_name", "Emergency contact"),
                                   ("emergency_contact_relationship", "Relationship"),
                                   ("emergency_contact_phone", "Emergency phone"), ("notes", "General notes"))),
        )
        for title, fields in groups:
            scroll = ScrollableTab(notebook, preserve_requested_size=True)
            notebook.add(scroll, text=title)
            form = scroll.content
            form.configure(padding=12)
            form.columnconfigure(1, weight=1)
            for row, (key, label) in enumerate(fields):
                ttk.Label(form, text=label).grid(row=row, column=0, sticky=tk.NW, padx=(0, 12), pady=4)
                if key in ("mailing_address", "notes"):
                    widget = ScrolledText(form, height=4 if key == "mailing_address" else 6,
                                          width=24, wrap=tk.WORD, undo=True)
                    self.text_widgets[key] = widget
                elif key in ("employment_type", "pay_basis"):
                    widget = ttk.Combobox(
                        form, textvariable=self.field_vars[key], state="readonly",
                        values=EMPLOYMENT_TYPES if key == "employment_type" else PAY_BASES,
                    )
                else:
                    widget = ttk.Entry(form, textvariable=self.field_vars[key])
                widget.grid(row=row, column=1, sticky=tk.EW, pady=4)
            if title == "Employee":
                ttk.Checkbutton(form, text="Active", variable=self.active_var).grid(
                    row=len(fields), column=1, sticky=tk.W,
                )
                ttk.Label(form, text="Mark inactive instead of deleting to preserve historical references.",
                          style="Hint.TLabel", wraplength=500).grid(
                              row=len(fields) + 1, column=0, columnspan=2, sticky=tk.W, pady=4,
                          )
            if title == "Employment / Pay":
                ttk.Label(
                    form, text="Hourly amount or annual salary in your company's currency. "
                    "Blank means not recorded; zero is an explicit amount. No payroll calculations.",
                    style="Hint.TLabel", wraplength=500,
                ).grid(row=len(fields), column=0, columnspan=2, sticky=tk.W, pady=8)
            scroll.bind_wheel()

        def set_split(_event):
            panes.unbind("<Map>")
            panes.after_idle(lambda: panes.sashpos(0, int(panes.winfo_height() * .35)))

        panes.bind("<Map>", set_split)
        self._saved_snapshot = self._snapshot()
        self.refresh()

    def _snapshot(self) -> dict:
        values = {key: var.get() for key, var in self.field_vars.items()}
        values.update({key: widget.get("1.0", "end-1c") for key, widget in self.text_widgets.items()})
        return dict(values, active=self.active_var.get())

    def refresh(self) -> None:
        try:
            employees = self._store.list_employees(include_inactive=self.show_inactive.get())
        except (DatabaseError, OSError) as error:
            messagebox.showerror("Employee Registry", str(error), parent=self)
            return
        self.records.records = [
            dict(id=employee.entity_id, name=employee.name, employee_number=employee.employee_number,
                 job_title=employee.job_title, department=employee.department,
                 work_email=employee.work_email, status="Active" if employee.active else "Inactive")
            for employee in employees
        ]
        self.records.refresh()

    def _confirm_discard(self) -> bool:
        if not self.has_unsaved_changes():
            return True
        return confirm_unsaved_changes(
            self, "Employee Registry", "employee", self._save, lambda: not self.has_unsaved_changes()
        )

    def _new(self) -> None:
        if self._confirm_discard():
            self._use(Employee())

    def _use(self, employee: Employee) -> None:
        self.employee = employee
        write_variables(self._variables(), asdict(employee))
        self._write_text(asdict(employee))
        self._saved_snapshot = self._snapshot()

    def _open_selected(self) -> None:
        selected = self.records.tree.selection()
        if not selected:
            messagebox.showinfo("Employee Registry", "Select an employee first.", parent=self)
            return
        if not self._confirm_discard():
            return
        try:
            employee = self._store.load(selected[0])
            if employee is None:
                raise ValueError("This employee no longer exists. Refresh the list.")
        except (DatabaseError, OSError, ValueError) as error:
            messagebox.showerror("Employee Registry", str(error), parent=self)
            return
        self._use(employee)

    def _save(self) -> None:
        employee = Employee(
            entity_id=self.employee.entity_id, updated_at=self.employee.updated_at, **self._snapshot(),
        )
        try:
            try:
                self._store.save(employee)
            except StaleRecordError as error:
                choice = messagebox.askyesnocancel(
                    "Save Employee",
                    f"{error}\n\nYes - save yours and replace their changes.\n"
                    "No - discard your edits and load their version.\n"
                    "Cancel - keep editing.",
                    icon="warning",
                    parent=self,
                )
                if choice is None:
                    return
                if not choice:
                    latest = self._store.load(employee.entity_id)
                    if latest is None:
                        raise ValueError("This employee no longer exists. Refresh the list.")
                    self._use(latest)
                    return
                self._store.save(employee, overwrite=True)
        except (DatabaseError, OSError, ValueError) as error:
            messagebox.showerror("Save Employee", str(error), parent=self)
            return
        self._use(employee)
        self.refresh()

    def _variables(self) -> dict[str, tk.Variable]:
        return dict(self.field_vars, active=self.active_var)

    def _write_text(self, values: dict) -> None:
        for key, widget in self.text_widgets.items():
            widget.delete("1.0", tk.END)
            widget.insert("1.0", values.get(key, ""))
            widget.edit_reset()

    def _documents(self, files=()):
        title = "Employee Documents"
        try:
            saved = self._store.load(self.employee.entity_id)
            if saved is None:
                messagebox.showinfo(title, "Save the employee before adding documents.", parent=self)
                return
        except (DatabaseError, OSError) as error:
            messagebox.showerror(title, str(error), parent=self)
            return

        def resolve(root):
            employee = self._store.load(saved.entity_id)
            if employee is None:
                raise ValueError("This employee is no longer in the database.")
            return ensure_employee_folder(root, employee)

        return open_record_documents(self, title, resolve, files)

    def has_unsaved_changes(self) -> bool:
        return self._snapshot() != self._saved_snapshot

    def session_title(self) -> str:
        return f"Employee - {self.name_var.get().strip() or 'new employee'}"

    def session_save(self) -> None:
        self._save()

    def session_draft(self) -> dict:
        return dict(entity_id=self.employee.entity_id, updated_at=self.employee.updated_at, fields=self._snapshot())

    def session_restore(self, draft: dict) -> None:
        self._use(Employee(entity_id=draft["entity_id"], updated_at=str(draft.get("updated_at", ""))))
        fields = {**asdict(self.employee), **draft.get("fields", {})}
        write_variables(self._variables(), fields)
        self._write_text(fields)
        self._saved_snapshot = None
