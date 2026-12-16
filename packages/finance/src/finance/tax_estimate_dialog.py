"""Session-only, explicitly reviewed tax-estimate worksheet."""

import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from qms_common.folder_actions import finance_export_folder
from qms_common.report_widgets import ScrollableTab, cash, report_tree

from .tax import TaxReport
from .tax_estimate import (
    EXCLUDED_CATEGORIES, INPUT_FIELDS, OPTIONAL_FIELDS, SCOPE, WORKSHEET_WARNING,
    TaxInputs, amount, calculate, export_estimate, report_context,
)


class TaxEstimateDialog(tk.Toplevel):
    def __init__(self, parent: tk.Misc, report: TaxReport, *, export_folder=finance_export_folder):
        super().__init__(parent)
        self.export_folder = export_folder
        self.report = report
        self.title(f"{report.year} Tax Estimate - 2025 Rules Basis / Single / Chippewa Township")
        self.geometry("950x800")
        self.transient(parent.winfo_toplevel())
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.exported = False
        self.changed = False
        tab = ScrollableTab(self)
        tab.pack(fill="both", expand=True)
        body = tab.content
        for text in (report_context(report), SCOPE, WORKSHEET_WARNING):
            label = ttk.Label(body, text=text, wraplength=850, justify="left")
            label.pack(fill="x", pady=6)
            label.bind("<Configure>", lambda event, widget=label:
                       widget.configure(wraplength=max(1, event.width - 4)))
        approval_panel = ttk.LabelFrame(body, text="Explicit Schedule C deduction approvals", padding=6)
        approval_panel.pack(fill="x", pady=6)
        approval_panel.columnconfigure(0, weight=1)
        self.approvals: dict[str, tk.StringVar] = {}
        for index, (category, gross) in enumerate(sorted(report.totals.items())):
            label = ttk.Label(approval_panel, text=f"{category}\nGross recorded cost: {cash(gross)}",
                              wraplength=550)
            label.grid(row=index, column=0, sticky="w", pady=4)
            label.bind("<Configure>", lambda event, widget=label:
                       widget.configure(wraplength=max(1, event.width - 4)))
            if category in EXCLUDED_CATEGORIES:
                ttk.Label(approval_panel, text="Excluded; map/review source").grid(row=index, column=1)
            else:
                value = tk.StringVar(self, value="0")
                self.approvals[category] = value
                ttk.Entry(approval_panel, textvariable=value, width=18).grid(row=index, column=1, padx=8)
        inputs_panel = ttk.LabelFrame(body, text="Reviewed full-year inputs (dollars unless percent)", padding=6)
        inputs_panel.pack(fill="x", pady=6)
        inputs_panel.columnconfigure(0, weight=1)
        self.inputs: dict[str, tk.StringVar] = {}
        for index, (key, text, default) in enumerate(INPUT_FIELDS):
            value = tk.StringVar(self, value=default)
            self.inputs[key] = value
            label = ttk.Label(inputs_panel, text=text, wraplength=600)
            label.grid(row=index, column=0, sticky="w", pady=3)
            label.bind("<Configure>", lambda event, widget=label:
                       widget.configure(wraplength=max(1, event.width - 4)))
            ttk.Entry(inputs_panel, textvariable=value, width=18).grid(row=index, column=1, padx=8)
        self.confirmed = tk.BooleanVar(self, value=False)
        ttk.Checkbutton(body, variable=self.confirmed,
                        text="I confirm the filing scope, reviewed inputs and approved deductions above."
                        ).pack(anchor="w", pady=8)
        controls = ttk.Frame(body)
        controls.pack(fill="x")
        ttk.Button(controls, text="Calculate Estimate", command=self.preview).pack(side="left")
        ttk.Button(controls, text="Export Estimate CSV...", command=self.export).pack(side="left", padx=8)
        ttk.Button(controls, text="Close", command=self.close).pack(side="left")
        self.status = tk.StringVar(self, value="Not calculated. Local inputs left blank remain unconfirmed.")
        self.status_label = ttk.Label(body, textvariable=self.status, wraplength=850)
        self.status_label.pack(fill="x", pady=6)
        self.status_label.bind("<Configure>", lambda event:
                               self.status_label.configure(wraplength=max(1, event.width - 4)))
        panel = ttk.Frame(body)
        panel.pack(fill="both", expand=True)
        self.results = report_tree(panel, (("component", "Calculation component", 620),
                                          ("amount", "Estimated amount", 170)), height=12)
        for variable in (*self.inputs.values(), *self.approvals.values(), self.confirmed):
            variable.trace_add("write", self.invalidate)
        self.grab_set()

    def invalidate(self, *_args):
        self.changed = True
        self.exported = False
        self.results.delete(*self.results.get_children())
        self.status.set("Inputs changed. Recalculate; previous results are no longer current.")

    def values(self):
        values = {}
        for key, label, _default in INPUT_FIELDS:
            text = self.inputs[key].get().strip()
            if key in OPTIONAL_FIELDS:
                continue
            values[key] = amount(text, label)
        inputs = TaxInputs(
            **values,
            local_wages=self.optional("local_wages"),
            eit_percent=self.optional("eit_percent"),
            lst=self.optional("lst"),
        )
        approvals = {category: amount(value.get(), category) for category, value in self.approvals.items()}
        return inputs, approvals

    def optional(self, key: str):
        text = self.inputs[key].get().strip()
        return amount(text, key) if text else None

    def preview(self):
        try:
            inputs, approvals = self.values()
            result = calculate(self.report, inputs, approvals, confirmed=self.confirmed.get())
            self.results.delete(*self.results.get_children())
            for key, value in result.components.items():
                self.results.insert("", "end", values=(key, cash(value) if value is not None else "INCOMPLETE"))
            liability = result.components["Combined baseline liability"]
            balance = result.components["Combined balance before credits"]
            if liability is not None and balance is not None:
                self.status.set(f"Combined baseline liability BEFORE credits: {cash(liability)} | "
                                f"Remaining balance before credits: {cash(balance)}. "
                                "Not a return. Export to retain this worksheet.")
            else:
                subtotal = result.components[
                    "Known tax subtotal (NOT a complete total if local inputs missing)"
                ]
                assert subtotal is not None
                self.status.set(f"INCOMPLETE. Known subtotal: {cash(subtotal)} (NOT a combined total). "
                                "Confirm local taxable wages, EIT percent and applicable LST.")
            return True
        except ValueError as error:
            self.results.delete(*self.results.get_children())
            self.status.set("Estimate not calculated. Correct the reported inputs.")
            messagebox.showerror("Tax Estimate Not Calculated", str(error), parent=self)
            return False

    def export(self):
        if not self.preview():
            return
        try:
            inputs, approvals = self.values()
            path = filedialog.asksaveasfilename(
                parent=self, title=f"Export {self.report.year} Tax Estimate (2025 Rules Basis)",
                defaultextension=".csv", initialdir=str(self.export_folder()),
                initialfile=f"tax-estimate-{self.report.year}.csv",
                filetypes=[("CSV files", "*.csv")],
            )
            if path:
                export_estimate(Path(path), self.report, inputs, approvals, confirmed=self.confirmed.get())
                self.exported = True
                messagebox.showinfo("Tax Estimate Exported", f"Saved worksheet:\n{path}", parent=self)
        except (ValueError, OSError) as error:
            messagebox.showerror("Tax Estimate Export Failed", str(error), parent=self)

    def close(self):
        if self.changed and not self.exported:
            if not messagebox.askyesno("Discard Tax Worksheet?", "This worksheet is not stored in the database. "
                                      "Close without exporting the current inputs and approvals?", parent=self):
                return
        self.destroy()
