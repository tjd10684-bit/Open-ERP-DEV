"""Active, role-filtered Contact Registry choices shared by entry screens.

Typed and saved names outside the choices remain intact. Historical lookups and
registration checks still include inactive contacts.
"""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from tkinter import messagebox, ttk
from typing import Protocol, TypeGuard

from qms_common.database import DatabaseError
from qms_common.search_field import RecordSearch, SearchResult, Suggestions

from .customer_model import Customer
from .persistence import CustomerStore


class CustomerPickerStore(Protocol):
    def list_summaries(
        self, *, customers_only: bool = False, suppliers_only: bool = False, active_only: bool = False,
    ) -> list[dict[str, str]]: ...

    def load(self, entity_id: str) -> Customer | None: ...

    def find_by_name(self, name: str) -> Customer | None: ...


def _registry_summaries(
    suppliers_only: bool = False, store: CustomerPickerStore = CustomerStore,
) -> list[dict[str, str]]:
    return store.list_summaries(
        customers_only=not suppliers_only, suppliers_only=suppliers_only, active_only=True,
    )


def registry_names(store: CustomerPickerStore = CustomerStore) -> list[str]:
    return [summary["name"] for summary in _registry_summaries(store=store)]


def is_registered(name: str, store: CustomerPickerStore = CustomerStore) -> bool:
    try:
        customer = store.find_by_name(name.strip()) if name.strip() else None
        return customer is not None and customer.is_customer
    except DatabaseError:
        return True  # Can't check; don't nag the user.


def customer_combobox(
    parent: tk.Misc,
    textvariable: tk.StringVar,
    width: int = 28,
    on_selected: Callable[[Customer], None] | None = None,
    *,
    store: CustomerPickerStore = CustomerStore,
) -> ttk.Combobox:
    """Active customer choices, preserving typed and saved names outside the list."""
    return _registry_combobox(parent, textvariable, width, on_selected, store=store)


def supplier_combobox(
    parent: tk.Misc, textvariable: tk.StringVar, width: int = 28, *,
    store: CustomerPickerStore = CustomerStore,
) -> ttk.Combobox:
    """Active supplier choices, preserving typed and saved names outside the list."""
    return _registry_combobox(parent, textvariable, width, suppliers_only=True, store=store)


def _registry_combobox(
    parent: tk.Misc, textvariable: tk.StringVar, width: int,
    on_selected: Callable[[Customer], None] | None = None, *, suppliers_only: bool = False,
    store: CustomerPickerStore = CustomerStore,
) -> ttk.Combobox:
    combo = ttk.Combobox(parent, textvariable=textvariable, width=width)
    role = "supplier" if suppliers_only else "customer"
    search = RecordSearch(
        lambda: _registry_summaries(suppliers_only, store),
        value_key="name", label_keys=("name", "customer_code"),
    )

    def refresh_values(report: bool = True) -> None:
        search.reset()
        try:
            combo.configure(values=[row["name"] for row in _registry_summaries(suppliers_only, store)])
        except DatabaseError as error:
            combo.configure(values=[])
            if report:
                messagebox.showerror(f"{role.title()} List Failed", str(error), parent=combo)

    def eligible(customer: Customer | None) -> TypeGuard[Customer]:
        if customer is not None and not customer.inactive and (
            customer.is_supplier if suppliers_only else customer.is_customer
        ):
            return True
        messagebox.showerror(
            f"{role.title()} Search", f"This contact is no longer an active {role}.", parent=combo,
        )
        return False

    def handle_selected(_event: tk.Event) -> None:
        try:
            row = next((row for row in _registry_summaries(suppliers_only, store)
                        if row["name"].casefold() == textvariable.get().strip().casefold()), None)
            customer = store.load(row["id"]) if row else None
            if eligible(customer) and on_selected is not None:
                on_selected(customer)
        except DatabaseError as error:
            messagebox.showerror(f"{role.title()} Search", str(error), parent=combo)

    combo.configure(postcommand=refresh_values)
    combo.bind("<<ComboboxSelected>>", handle_selected)

    def pick(result: SearchResult) -> bool:
        customer = store.load(result.id)
        if not eligible(customer):
            return False
        textvariable.set(customer.name)
        if on_selected is not None:
            on_selected(customer)
        return True

    combo.suggestions = Suggestions(combo, textvariable, search, pick)
    if not suppliers_only:
        # Building a screen stays quiet when the registry is briefly unreadable; opening the list reports it.
        refresh_values(report=False)
    return combo
