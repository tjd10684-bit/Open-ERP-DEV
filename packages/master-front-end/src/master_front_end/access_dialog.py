"""Users & Permissions: turn sign-in on, set each role's modules and each employee's role."""

from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

from employee_registry.persistence import EmployeeStore
from erp_api.access import AccessConfig, AccessStore, Role, all_permissions
from qms_common.database import DatabaseError
from qms_common.gui_helpers import center_window
from qms_common.save_shortcut import SaveButton

ROLE_DEFAULT = "Role default"
ALLOW = "Allow"
DENY = "Deny"
_NO_ROLE = "(no role - can't sign in)"


class AccessDialog:
    def __init__(self, parent: tk.Misc) -> None:
        self.config: AccessConfig = AccessStore.load()
        self.employees = EmployeeStore.list_employees()
        self.permissions = all_permissions()
        self._dirty = False

        self.window = tk.Toplevel(parent)
        self.window.title("Users & Permissions")
        self.window.geometry("980x620")
        self.window.minsize(860, 520)
        self.window.transient(parent)
        self.window.protocol("WM_DELETE_WINDOW", self.cancel)
        self._build()
        self._load_roles()
        self._load_employees()
        center_window(self.window)
        self.window.grab_set()

    # ----- layout -----

    def _build(self) -> None:
        frame = ttk.Frame(self.window, padding=14)
        frame.pack(fill=tk.BOTH, expand=True)
        self.enabled_var = tk.BooleanVar(master=self.window, value=self.config.enabled)
        ttk.Checkbutton(
            frame, text="Require an employee number when opening this database",
            variable=self.enabled_var, command=self._mark_dirty,
        ).pack(anchor=tk.W)
        ttk.Label(
            frame, style="Hint.TLabel", wraplength=900, justify=tk.LEFT,
            text="Employees sign in with the Employee # set in Employee Registry. Changes apply the next "
                 "time someone opens Open ERP. This keeps each person's screens tidy; it is not security - "
                 "anyone with the database file can still read it.",
        ).pack(anchor=tk.W, pady=(2, 10))

        buttons = ttk.Frame(frame)
        buttons.pack(side=tk.BOTTOM, fill=tk.X, pady=(10, 0))
        ttk.Button(buttons, text="Cancel", command=self.cancel).pack(side=tk.RIGHT)
        SaveButton(buttons, text="Save", command=self.save).pack(side=tk.RIGHT, padx=8)

        self.notebook = ttk.Notebook(frame)
        self.notebook.pack(fill=tk.BOTH, expand=True)
        employees_tab = ttk.Frame(self.notebook, padding=8)
        roles_tab = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(employees_tab, text="Employees")
        self.notebook.add(roles_tab, text="Roles")
        self._build_employees(employees_tab)
        self._build_roles(roles_tab)

    def _permission_tree(self, parent: ttk.Frame, columns: tuple[tuple[str, str, int], ...]) -> ttk.Treeview:
        holder = ttk.Frame(parent)
        holder.rowconfigure(0, weight=1)
        holder.columnconfigure(0, weight=1)
        tree = ttk.Treeview(holder, columns=[column[0] for column in columns], show="headings",
                            selectmode="extended", height=12)
        for column_id, heading, width in columns:
            tree.heading(column_id, text=heading)
            tree.column(column_id, width=width, stretch=column_id == "permission")
        for key, label in self.permissions:
            tree.insert("", tk.END, iid=key, values=(label,) + ("",) * (len(columns) - 1))
        scroll = ttk.Scrollbar(holder, orient=tk.VERTICAL, command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        tree.holder = holder
        return tree

    def _build_employees(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(0, weight=1)
        parent.columnconfigure(1, weight=1)
        parent.rowconfigure(0, weight=1)
        self.employee_tree = ttk.Treeview(parent, columns=("name", "number", "role", "changes"),
                                          show="headings", selectmode="browse")
        for column_id, heading, width in (("name", "Employee", 140), ("number", "Employee #", 80),
                                          ("role", "Role", 100), ("changes", "Changes", 60)):
            self.employee_tree.heading(column_id, text=heading)
            self.employee_tree.column(column_id, width=width, stretch=column_id == "name")
        self.employee_tree.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        self.employee_tree.bind("<<TreeviewSelect>>", lambda _event: self._show_employee())

        side = ttk.Frame(parent)
        side.grid(row=0, column=1, sticky="nsew")
        side.rowconfigure(1, weight=1)
        side.columnconfigure(0, weight=1)
        role_row = ttk.Frame(side)
        role_row.grid(row=0, column=0, sticky="ew")
        ttk.Label(role_row, text="Role").pack(side=tk.LEFT)
        self.employee_role_var = tk.StringVar(master=self.window)
        self.employee_role_combo = ttk.Combobox(role_row, textvariable=self.employee_role_var,
                                                state="readonly", width=28)
        self.employee_role_combo.pack(side=tk.LEFT, padx=6)
        self.employee_role_combo.bind("<<ComboboxSelected>>", lambda _event: self._set_employee_role())
        self.override_tree = self._permission_tree(
            side, (("permission", "Permission", 300), ("setting", "Setting", 90), ("result", "Result", 70)),
        )
        self.override_tree.holder.grid(row=1, column=0, sticky="nsew", pady=6)
        actions = ttk.Frame(side)
        actions.grid(row=2, column=0, sticky="ew")
        for text in (ROLE_DEFAULT, ALLOW, DENY):
            ttk.Button(actions, text=text, command=lambda value=text: self._set_override(value)).pack(
                side=tk.LEFT, padx=(0, 6)
            )
        ttk.Label(actions, text="Allow/Deny affect only this person.",
                  style="Hint.TLabel").pack(side=tk.LEFT, padx=6)

    def _build_roles(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(1, weight=1)
        parent.rowconfigure(0, weight=1)
        left = ttk.Frame(parent)
        left.grid(row=0, column=0, sticky="ns", padx=(0, 10))
        self.role_list = tk.Listbox(left, exportselection=False, width=26, height=12)
        self.role_list.pack(fill=tk.Y, expand=True)
        self.role_list.bind("<<ListboxSelect>>", lambda _event: self._show_role())
        role_buttons = ttk.Frame(left)
        role_buttons.pack(fill=tk.X, pady=(6, 0))
        ttk.Button(role_buttons, text="Add...", command=self.add_role).pack(side=tk.LEFT)
        ttk.Button(role_buttons, text="Rename...", command=self.rename_role).pack(side=tk.LEFT, padx=4)
        ttk.Button(role_buttons, text="Delete", command=self.delete_role).pack(side=tk.LEFT)

        right = ttk.Frame(parent)
        right.grid(row=0, column=1, sticky="nsew")
        right.rowconfigure(0, weight=1)
        right.columnconfigure(0, weight=1)
        self.role_tree = self._permission_tree(right, (("permission", "Permission", 380), ("included", "Included", 80)))
        self.role_tree.holder.grid(row=0, column=0, sticky="nsew")
        self.role_tree.bind("<Double-1>", lambda _event: self._toggle_role_permissions())
        actions = ttk.Frame(right)
        actions.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        ttk.Button(actions, text="Include", command=lambda: self._set_role_permissions(True)).pack(side=tk.LEFT)
        ttk.Button(actions, text="Exclude", command=lambda: self._set_role_permissions(False)).pack(
            side=tk.LEFT, padx=6
        )
        ttk.Label(actions, text="Double-click a row to switch it.", style="Hint.TLabel").pack(side=tk.LEFT)

    # ----- roles -----

    def _mark_dirty(self) -> None:
        self._dirty = True

    def _selected_role(self) -> Role | None:
        selection = self.role_list.curselection()
        return self.config.roles[selection[0]] if selection else None

    def _load_roles(self, select: str | None = None) -> None:
        current = self._selected_role()
        select = select or (current.role_id if current else None)
        self.config.roles.sort(key=lambda role: role.name.casefold())
        self.role_list.delete(0, tk.END)
        for index, role in enumerate(self.config.roles):
            self.role_list.insert(tk.END, role.name)
            if role.role_id == select or (select is None and index == 0):
                self.role_list.selection_set(index)
        self.employee_role_combo.configure(values=[_NO_ROLE] + [role.name for role in self.config.roles])
        self._show_role()

    def _show_role(self) -> None:
        role = self._selected_role()
        for key, _label in self.permissions:
            self.role_tree.set(key, "included", "" if role is None else ("Yes" if key in role.permissions else "-"))

    def _set_role_permissions(self, included: bool, keys: tuple[str, ...] | None = None) -> None:
        role = self._selected_role()
        if role is None:
            return
        for key in keys if keys is not None else self.role_tree.selection():
            if included:
                role.permissions.add(key)
            else:
                role.permissions.discard(key)
        self._mark_dirty()
        self._show_role()
        self._load_employees()

    def _toggle_role_permissions(self) -> None:
        role = self._selected_role()
        selection = self.role_tree.selection()
        if role is None or not selection:
            return
        self._set_role_permissions(selection[0] not in role.permissions, selection)

    def _ask_role_name(self, title: str, initial: str = "") -> str | None:
        name = simpledialog.askstring(title, "Role name:", initialvalue=initial, parent=self.window)
        if name is None:
            return None
        name = name.strip()
        if not name:
            messagebox.showerror(title, "Enter a role name.", parent=self.window)
            return None
        if any(role.name.casefold() == name.casefold() and role.name != initial for role in self.config.roles):
            messagebox.showerror(title, f"There is already a role named {name}.", parent=self.window)
            return None
        return name

    def add_role(self) -> None:
        name = self._ask_role_name("Add Role")
        if name is None:
            return
        role = Role(name)
        self.config.roles.append(role)
        self._mark_dirty()
        self._load_roles(role.role_id)

    def rename_role(self) -> None:
        role = self._selected_role()
        if role is None:
            return
        name = self._ask_role_name("Rename Role", role.name)
        if name is None:
            return
        role.name = name
        self._mark_dirty()
        self._load_roles(role.role_id)
        self._load_employees()

    def delete_role(self) -> None:
        role = self._selected_role()
        if role is None:
            return
        users = [employee.name for employee in self.employees
                 if role.role_id in self.config.employee_roles.get(employee.entity_id, set())]
        if users:
            messagebox.showerror(
                "Delete Role", f"{role.name} is still assigned to: {', '.join(users)}.\n\n"
                "Give them another role first.", parent=self.window,
            )
            return
        if not messagebox.askyesno("Delete Role", f"Delete the {role.name} role?", parent=self.window):
            return
        self.config.roles.remove(role)
        self._mark_dirty()
        self._load_roles()

    # ----- employees -----

    def _selected_employee_id(self) -> str | None:
        selection = self.employee_tree.selection()
        return selection[0] if selection else None

    def _role_names(self, employee_id: str) -> str:
        held = self.config.employee_roles.get(employee_id, set())
        return ", ".join(sorted((role.name for role in self.config.roles if role.role_id in held), key=str.casefold))

    def _load_employees(self) -> None:
        selected = self._selected_employee_id()
        self.employee_tree.delete(*self.employee_tree.get_children())
        for employee in self.employees:
            changes = len(self.config.overrides.get(employee.entity_id, {}))
            self.employee_tree.insert("", tk.END, iid=employee.entity_id, values=(
                employee.name, employee.employee_number or "(none)", self._role_names(employee.entity_id) or "-",
                changes or "",
            ))
        if selected and self.employee_tree.exists(selected):
            self.employee_tree.selection_set(selected)
        elif self.employees:
            self.employee_tree.selection_set(self.employees[0].entity_id)
        self._show_employee()

    def _show_employee(self) -> None:
        employee_id = self._selected_employee_id()
        if employee_id is None:
            self.employee_role_var.set("")
            for key, _label in self.permissions:
                self.override_tree.item(key, values=(self.override_tree.set(key, "permission"), "", ""))
            return
        # Several roles show together; picking one here replaces them (the Qt screen gives several).
        self.employee_role_var.set(self._role_names(employee_id) or _NO_ROLE)
        overrides = self.config.overrides.get(employee_id, {})
        effective = self.config.permissions_for(employee_id) or set()
        for key, _label in self.permissions:
            setting = ROLE_DEFAULT if key not in overrides else (ALLOW if overrides[key] else DENY)
            self.override_tree.set(key, "setting", setting)
            self.override_tree.set(key, "result", "Yes" if key in effective else "-")

    def _set_employee_role(self) -> None:
        employee_id = self._selected_employee_id()
        if employee_id is None:
            return
        name = self.employee_role_var.get()
        role = next((role for role in self.config.roles if role.name == name), None)
        if role is None and name != _NO_ROLE:
            return
        if role is None:
            self.config.employee_roles.pop(employee_id, None)
        else:
            self.config.employee_roles[employee_id] = {role.role_id}
        self._mark_dirty()
        self._load_employees()

    def _set_override(self, setting: str) -> None:
        employee_id = self._selected_employee_id()
        keys = self.override_tree.selection()
        if employee_id is None or not keys:
            return
        overrides = self.config.overrides.setdefault(employee_id, {})
        for key in keys:
            if setting == ROLE_DEFAULT:
                overrides.pop(key, None)
            else:
                overrides[key] = setting == ALLOW
        if not overrides:
            self.config.overrides.pop(employee_id, None)
        self._mark_dirty()
        self._load_employees()

    # ----- save / close -----

    def save(self) -> bool:
        self.config.enabled = self.enabled_var.get()
        try:
            AccessStore.save(self.config)
        except (ValueError, DatabaseError) as error:
            messagebox.showerror("Users & Permissions", str(error), parent=self.window)
            return False
        messagebox.showinfo(
            "Users & Permissions", "Saved. Changes apply the next time someone opens Open ERP.", parent=self.window,
        )
        self.window.destroy()
        return True

    def cancel(self) -> None:
        if self._dirty and not messagebox.askyesno(
            "Users & Permissions", "Close without saving your changes?", parent=self.window,
        ):
            return
        self.window.destroy()
