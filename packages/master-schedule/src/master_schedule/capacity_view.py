"""Machine capacity editor; no production-job or financial writes."""

import tkinter as tk
from tkinter import messagebox, ttk

from qms_common.gui_helpers import center_window
from qms_common.save_shortcut import SaveButton

from .board_model import FIXED_STAGES
from .capacity import CapacityStore, Machine, MachineCapacityActions, WEEKDAYS, daily_hours


class MachineCapacityDialog(tk.Toplevel):
    def __init__(
        self, parent, stages, refresh, *, store: MachineCapacityActions | None = None,
    ) -> None:
        super().__init__(parent)
        self.store: MachineCapacityActions | type[CapacityStore] = (
            store if store is not None else CapacityStore
        )
        self.title("Machine Capacity")
        self.transient(parent.winfo_toplevel())
        self.geometry("850x560")
        self.refresh_board = refresh
        self.machines = []
        self.current_id = None
        ttk.Label(self, text="Shared machine identities for scheduling and tooling; work-center types are separate.\n"
                  "Unclassified tooling machines have zero capacity until configured. Recurring hours are not measured usage.",
                  wraplength=800).pack(fill=tk.X, padx=12, pady=10)
        area = ttk.Frame(self)
        area.pack(fill=tk.BOTH, expand=True, padx=12)
        self.table = ttk.Treeview(area, columns=("name", "type", "hours", "days", "week"), show="headings")
        for key, label, width in (("name", "Machine", 200), ("type", "Work Center Type", 140),
                                  ("hours", "Hours/Day", 90), ("days", "Working Days", 220),
                                  ("week", "Hours/Week", 100)):
            self.table.heading(key, text=label)
            self.table.column(key, width=width, minwidth=60)
        scroll = ttk.Scrollbar(area, command=self.table.yview)
        self.table.configure(yscrollcommand=scroll.set)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.table.pack(fill=tk.BOTH, expand=True)
        self.table.bind("<<TreeviewSelect>>", self.select)
        form = ttk.Frame(self, padding=12)
        form.pack(fill=tk.X)
        self.name = tk.StringVar(self)
        self.station = tk.StringVar(self)
        self.hours = tk.StringVar(self, value="8")
        for col, (label, variable) in enumerate((("Machine name", self.name), ("Work Center Type", self.station),
                                                ("Available Hours/Day", self.hours))):
            ttk.Label(form, text=label).grid(row=0, column=col, sticky=tk.W)
            widget = ttk.Combobox(form, textvariable=variable, state="readonly", values=("", *(
                stage for stage in stages if stage not in FIXED_STAGES
            ))) if variable is self.station else ttk.Entry(form, textvariable=variable)
            widget.grid(row=1, column=col, sticky="ew", padx=(0, 8))
            form.columnconfigure(col, weight=1)
        days = ttk.Frame(form)
        days.grid(row=2, column=0, columnspan=3, sticky=tk.W, pady=10)
        self.days = [tk.BooleanVar(self, value=index < 5) for index in range(7)]
        for label, variable in zip(WEEKDAYS, self.days):
            ttk.Checkbutton(days, text=label, variable=variable).pack(side=tk.LEFT, padx=(0, 8))
        buttons = ttk.Frame(self, padding=(12, 0, 12, 12))
        buttons.pack(fill=tk.X)
        ttk.Button(buttons, text="New", command=self.new).pack(side=tk.LEFT)
        SaveButton(buttons, text="Save Machine", command=self.save).pack(side=tk.LEFT, padx=8)
        ttk.Button(buttons, text="Remove Machine...", command=self.remove).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Close", command=self.destroy).pack(side=tk.RIGHT)
        self.reload()
        center_window(self, parent)
        self.grab_set()

    def reload(self):
        self.machines = self.store.load()
        self.table.delete(*self.table.get_children())
        for machine in self.machines:
            self.table.insert("", tk.END, iid=machine.entity_id, values=(
                machine.name, machine.station or "(unclassified)", f"{machine.hours_per_day:g}",
                ", ".join(WEEKDAYS[day] for day in machine.weekdays), f"{machine.weekly_hours:g}",
            ))

    def select(self, _event=None):
        selection = self.table.selection()
        machine = next((item for item in self.machines if item.entity_id in selection), None)
        if machine is None:
            return
        self.current_id = machine.entity_id
        self.name.set(machine.name)
        self.station.set(machine.station)
        self.hours.set(f"{machine.hours_per_day:g}")
        for index, variable in enumerate(self.days):
            variable.set(index in machine.weekdays)

    def new(self):
        self.table.selection_remove(*self.table.selection())
        self.current_id = None
        self.name.set("")
        self.station.set("")
        self.hours.set("8")
        for index, variable in enumerate(self.days):
            variable.set(index < 5)

    def save(self):
        try:
            identity = {"entity_id": self.current_id} if self.current_id else {}
            machine = Machine(self.name.get().strip(), self.station.get(), daily_hours(self.hours.get()),
                              tuple(index for index, day in enumerate(self.days) if day.get()), **identity)
            self.store.save(machine)
            self.current_id = machine.entity_id
            self.reload()
            self.table.selection_set(machine.entity_id)
            self.refresh_board()
        except (RuntimeError, ValueError, OSError) as error:
            messagebox.showerror("Machine Capacity", str(error), parent=self)

    def remove(self):
        if not self.current_id:
            messagebox.showinfo("Machine Capacity", "Select a machine to remove.", parent=self)
            return
        try:
            assigned = self.store.assigned_operations(self.current_id)
        except (RuntimeError, OSError) as error:
            messagebox.showerror("Machine Capacity", str(error), parent=self)
            return
        unassign = (f"\n{assigned} unfinished operation(s) assigned to it will become unassigned "
                    "(any machine of that type)." if assigned else "")
        if not messagebox.askyesno("Remove Machine", "Remove this machine and its available capacity?\n"
                                 "Production routes and progress are not changed." + unassign, parent=self):
            return
        try:
            self.store.delete(self.current_id)
            self.new()
            self.reload()
            self.refresh_board()
        except (RuntimeError, ValueError, OSError) as error:
            messagebox.showerror("Machine Capacity", str(error), parent=self)
