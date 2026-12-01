"""Supplier choices shared by Expense Entry and Finance's Create Expense."""

import tkinter as tk
from tkinter import messagebox, ttk

from qms_common.database import DatabaseError
from qms_common.search_field import RecordSearch, Suggestions

from .persistence import ExpenseStore


def supplier_combobox(parent: tk.Misc, variable: tk.StringVar, *, width: int = 20) -> ttk.Combobox:
    combo = ttk.Combobox(parent, textvariable=variable, width=width)

    def refresh() -> None:
        try:
            choices = ExpenseStore.supplier_choices()
            combo.configure(values=[row["name"] for row in choices])
        except DatabaseError as error:
            combo.configure(values=[])
            messagebox.showerror("Supplier List Failed", str(error), parent=combo)

    combo.configure(postcommand=refresh)
    combo.suggestions = Suggestions(
        combo, variable,
        RecordSearch(ExpenseStore.supplier_choices, value_key="name", label_keys=("name", "description")),
        lambda result: None,
    )
    refresh()
    return combo
