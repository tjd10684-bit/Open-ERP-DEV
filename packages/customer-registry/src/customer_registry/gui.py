"""Contact Registry's screen: a simple list-and-edit reference table (name, contact code,
address, phone, email), shared by every module that needs a canonical customer record instead
of keeping its own free-text copy (see ``customer_model`` module docstring).

Unlike the document-building modules (Quote Builder, PO Builder, Job Traveler), this is a plain
CRUD screen over one flat table, so it has no "preview, then save" staging step - selecting a
customer loads it directly into the edit form.
"""

from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

from qms_common.database import DatabaseError
from qms_common.document_store import DocumentStoreError
from qms_common.document_window import open_record_documents
from qms_common.file_field import register_file_drop
from qms_common.folder_actions import offer_folder_move
from qms_common.gui_helpers import center_window
from qms_common.save_shortcut import SaveButton
from qms_common.record_folders import CUSTOMER
from qms_common.record_picker import sort_value
from qms_common.session import jsonable, read_variables, write_variables
from qms_common.unsaved_changes import confirm_unsaved_changes
from qms_common.theme import add_theme_listener

from .customer_model import Contact, Customer
from .folders import customer_document_count, default_customer_folder, ensure_customer_folder
from .persistence import CustomerInUseError, CustomerStore, StaleCustomerError


class CustomerRegistryFrame(ttk.Frame):
    """The Contact Registry tab: customer/supplier companies and their contact people."""

    def __init__(self, parent: tk.Misc, store=CustomerStore) -> None:
        super().__init__(parent, padding=16)
        # CustomerStore, or an object with the same methods (e.g. the API-backed store).
        self._store = store
        self.customer = Customer()
        # Id of the customer as stored in the database (None while unsaved). The list can be
        # filtered, so whether a row is visible says nothing about whether the record exists.
        self._saved_id: str | None = None
        self._suppress_select = False
        self._build_ui()
        add_theme_listener(self, lambda colors: self.tree.tag_configure(
            "inactive", foreground=colors["disabled_fg"]))
        register_file_drop(self, self._documents, include_children=True)
        self._refresh_list()
        self._write_form_from_customer()
        self._saved_snapshot = self._session_snapshot()

    # ==================================================
    # UI
    # ==================================================

    def _build_ui(self) -> None:
        toolbar = ttk.Frame(self)
        toolbar.pack(fill=tk.X, pady=(0, 12))
        ttk.Button(toolbar, text="New Contact", command=self._new_customer).pack(side=tk.LEFT)
        SaveButton(toolbar, text="Save", command=self._save_customer).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(toolbar, text="Delete", command=self._delete_customer).pack(side=tk.LEFT, padx=(8, 0))

        body = ttk.Frame(self)
        body.pack(fill=tk.BOTH, expand=True)
        body.columnconfigure(0, weight=2)
        body.columnconfigure(1, weight=3)
        body.rowconfigure(0, weight=1)

        list_frame = ttk.LabelFrame(body, text="Contact Registry", padding=12)
        list_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        list_frame.columnconfigure(0, weight=1)
        list_frame.rowconfigure(1, weight=1)

        self.search_var = tk.StringVar()
        self._summaries: list[dict] = []
        search_row = ttk.Frame(list_frame)
        search_row.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        ttk.Label(search_row, text="Search:").pack(side=tk.LEFT)
        search_entry = ttk.Entry(search_row, textvariable=self.search_var)
        search_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 0))
        search_entry.bind("<FocusIn>", lambda _event: self._refresh_list(), add="+")
        self.search_var.trace_add("write", lambda *_args: self._filter_list())

        columns = ("name", "customer_code", "relationship", "status", "city", "state", "phone")
        self._sort_column = "name"
        self._sort_reverse = False
        self.tree = ttk.Treeview(list_frame, columns=columns, show="headings", selectmode="browse")
        headings = {
            "name": "Name",
            "customer_code": "Code",
            "relationship": "Relationship",
            "status": "Status",
            "city": "City",
            "state": "State",
            "phone": "Phone",
        }
        widths = {"name": 220, "customer_code": 70, "relationship": 130, "status": 70, "city": 120, "state": 60, "phone": 110}
        for column in columns:
            self.tree.heading(column, text=headings[column], command=lambda key=column: self._sort_list(key))
            self.tree.column(column, width=widths[column], minwidth=50, anchor=tk.W)
        scrollbar = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self.tree.yview)
        horizontal_scrollbar = ttk.Scrollbar(list_frame, orient=tk.HORIZONTAL, command=self.tree.xview)
        self.tree.configure(yscrollcommand=scrollbar.set, xscrollcommand=horizontal_scrollbar.set)
        self.tree.grid(row=1, column=0, sticky="nsew")
        scrollbar.grid(row=1, column=1, sticky="ns")
        horizontal_scrollbar.grid(row=2, column=0, sticky="ew")
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        form = ttk.LabelFrame(body, text="Contact Info", padding=12)
        form.grid(row=0, column=1, sticky="nsew")
        form.columnconfigure(1, weight=1)

        self.name_var = tk.StringVar()
        self.customer_code_var = tk.StringVar()
        self.street_address_var = tk.StringVar()
        self.city_var = tk.StringVar()
        self.state_var = tk.StringVar()
        self.zip_code_var = tk.StringVar()
        self.phone_var = tk.StringVar()
        self.email_var = tk.StringVar()
        self.default_terms_var = tk.StringVar()
        self.is_customer_var = tk.BooleanVar(value=True)
        self.is_supplier_var = tk.BooleanVar(value=False)
        self.inactive_var = tk.BooleanVar(self, value=False)

        fields = (
            ("Name", self.name_var),
            ("Contact Code", self.customer_code_var),
            ("Street Address", self.street_address_var),
            ("City", self.city_var),
            ("State", self.state_var),
            ("Zip", self.zip_code_var),
            ("Phone", self.phone_var),
            ("Email", self.email_var),
            ("Default Terms", self.default_terms_var),
        )
        for row, (label, variable) in enumerate(fields):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky=tk.W, padx=(0, 8), pady=2)
            ttk.Entry(form, textvariable=variable).grid(row=row, column=1, sticky=tk.EW, pady=2)

        roles = ttk.Frame(form)
        roles.grid(row=len(fields), column=0, columnspan=2, sticky=tk.W, pady=(6, 0))
        ttk.Label(roles, text="Relationship:").pack(side=tk.LEFT, padx=(0, 8))
        ttk.Checkbutton(roles, text="Customer", variable=self.is_customer_var).pack(side=tk.LEFT)
        ttk.Checkbutton(roles, text="Supplier", variable=self.is_supplier_var).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Checkbutton(roles, text="Inactive", variable=self.inactive_var).pack(side=tk.LEFT, padx=(16, 0))

        ttk.Label(
            form,
            text=(
                "Select Customer, Supplier, or both. Only active customers appear in Customer dropdowns.\n"
                "Contact Code is a short identifier (e.g. \"SMT\") used in folders and customer invoice numbers.\n"
                "Default Terms (e.g. \"NET45\") pre-fills new invoices; leave blank for NET30."
            ),
            style="Hint.TLabel",
            wraplength=640,
            justify=tk.LEFT,
        ).grid(row=len(fields) + 1, column=0, columnspan=2, sticky=tk.W, pady=(6, 0))

        documents_frame = ttk.LabelFrame(form, text="Agreements and Documents", padding=8)
        documents_frame.grid(row=len(fields) + 2, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        documents_frame.columnconfigure(1, weight=1)
        ttk.Button(documents_frame, text="Documents...", command=self._documents).grid(row=0, column=0, sticky=tk.W)
        self.documents_var = tk.StringVar()
        ttk.Label(
            documents_frame, textvariable=self.documents_var, style="Hint.TLabel", wraplength=480, justify=tk.LEFT
        ).grid(row=0, column=1, sticky=tk.W, padx=(10, 0))

        contacts_frame = ttk.LabelFrame(form, text="Contact People", padding=8)
        contacts_frame.grid(row=len(fields) + 3, column=0, columnspan=2, sticky="nsew", pady=(8, 0))
        form.rowconfigure(len(fields) + 3, weight=1)
        contacts_frame.columnconfigure(0, weight=1)
        contacts_frame.rowconfigure(0, weight=1)
        contact_columns = ("name", "title", "role", "phone", "email", "flags")
        self.contacts_tree = ttk.Treeview(
            contacts_frame, columns=contact_columns, show="headings", selectmode="browse", height=5
        )
        for column, heading, width in (
            ("name", "Name", 130),
            ("title", "Title", 120),
            ("role", "Role", 100),
            ("phone", "Phone", 100),
            ("email", "Email", 150),
            ("flags", "Flags", 110),
        ):
            self.contacts_tree.heading(column, text=heading)
            self.contacts_tree.column(column, width=width, minwidth=40, anchor=tk.W)
        contacts_scrollbar = ttk.Scrollbar(contacts_frame, orient=tk.VERTICAL, command=self.contacts_tree.yview)
        self.contacts_tree.configure(yscrollcommand=contacts_scrollbar.set)
        self.contacts_tree.grid(row=0, column=0, sticky="nsew")
        contacts_scrollbar.grid(row=0, column=1, sticky="ns")
        self.contacts_tree.bind("<Double-1>", lambda _event: self._edit_contact())

        contact_buttons = ttk.Frame(contacts_frame)
        contact_buttons.grid(row=1, column=0, columnspan=2, sticky=tk.W, pady=(8, 0))
        for text, command in (
            ("Add...", self._add_contact),
            ("Edit...", self._edit_contact),
            ("Remove", self._remove_contact),
            ("Set Primary", lambda: self._set_contact_flag("is_primary")),
            ("Attn on Invoices", lambda: self._set_contact_flag("invoice_attn")),
        ):
            ttk.Button(contact_buttons, text=text, command=command).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Label(
            contacts_frame,
            text=(
                "Contact changes are saved right away. Invoices are addressed \"Attn:\" to the "
                "Attn on Invoices contact, or else the primary contact."
            ),
            style="Hint.TLabel",
            wraplength=640,
            justify=tk.LEFT,
        ).grid(row=2, column=0, columnspan=2, sticky=tk.W, pady=(6, 0))

    # ==================================================
    # Form <-> model sync
    # ==================================================

    def _read_form_into_customer(self) -> None:
        self.customer.name = self.name_var.get().strip()
        self.customer.customer_code = self.customer_code_var.get().strip()
        self.customer.street_address = self.street_address_var.get().strip()
        self.customer.city = self.city_var.get().strip()
        self.customer.state = self.state_var.get().strip()
        self.customer.zip_code = self.zip_code_var.get().strip()
        self.customer.phone = self.phone_var.get().strip()
        self.customer.email = self.email_var.get().strip()
        self.customer.default_terms = self.default_terms_var.get().strip().upper()
        self.customer.is_customer = self.is_customer_var.get()
        self.customer.is_supplier = self.is_supplier_var.get()
        self.customer.inactive = self.inactive_var.get()

    def _write_form_from_customer(self) -> None:
        self.name_var.set(self.customer.name)
        self.customer_code_var.set(self.customer.customer_code)
        self.street_address_var.set(self.customer.street_address)
        self.city_var.set(self.customer.city)
        self.state_var.set(self.customer.state)
        self.zip_code_var.set(self.customer.zip_code)
        self.phone_var.set(self.customer.phone)
        self.email_var.set(self.customer.email)
        self.default_terms_var.set(self.customer.default_terms)
        self.is_customer_var.set(self.customer.is_customer)
        self.is_supplier_var.set(self.customer.is_supplier)
        self.inactive_var.set(self.customer.inactive)
        self._refresh_contacts()
        self._refresh_documents_summary()

    def _refresh_documents_summary(self) -> None:
        """Say what the company's folder holds, without creating or searching for it."""
        if self._saved_id is None:
            text = "Save the contact first, then keep agreements, NDAs and other papers here."
        else:
            try:
                count = customer_document_count(self._saved_id)
            except (DocumentStoreError, DatabaseError, ValueError, OSError):
                text = "The document folder is not available on this computer."
            else:
                if not count:
                    text = "No documents yet. Add agreements, NDAs and other papers for this company."
                else:
                    text = (f"{count} document{'s' if count != 1 else ''} in this company's folder. "
                            "Part, quote and invoice files are kept in their own folders.")
        self.documents_var.set(text)

    def _form_variables(self) -> dict[str, tk.Variable]:
        return {
            "name": self.name_var,
            "customer_code": self.customer_code_var,
            "street_address": self.street_address_var,
            "city": self.city_var,
            "state": self.state_var,
            "zip_code": self.zip_code_var,
            "phone": self.phone_var,
            "email": self.email_var,
            "default_terms": self.default_terms_var,
            "is_customer": self.is_customer_var,
            "is_supplier": self.is_supplier_var,
            "inactive": self.inactive_var,
        }

    def _current_header_snapshot(self) -> tuple[str | bool, ...]:
        self._read_form_into_customer()
        return self._session_snapshot()

    def _session_snapshot(self) -> tuple:
        return (
            self.customer.entity_id,
            jsonable(self.customer),
            read_variables(self._form_variables()),
        )

    def _confirm_discard_changes(self, title: str) -> bool:
        if self._current_header_snapshot() == self._saved_snapshot:
            return True
        return confirm_unsaved_changes(
            self, title, "contact", self._save_customer,
            lambda: self._current_header_snapshot() == self._saved_snapshot,
        )

    # ==================================================
    # Contacts
    # ==================================================

    def _refresh_contacts(self, select_id: str = "") -> None:
        self.contacts_tree.delete(*self.contacts_tree.get_children())
        for contact in self.customer.contacts:
            flags = [
                label
                for label, flag in (
                    ("Primary", contact.is_primary),
                    ("Attn", contact.invoice_attn),
                    ("Inactive", contact.inactive),
                )
                if flag
            ]
            self.contacts_tree.insert(
                "",
                tk.END,
                iid=contact.entity_id,
                values=(contact.name, contact.title, contact.role, contact.phone, contact.email, ", ".join(flags)),
            )
        if select_id and self.contacts_tree.exists(select_id):
            self.contacts_tree.selection_set(select_id)

    def _selected_contact(self, action: str) -> Contact | None:
        selection = self.contacts_tree.selection()
        contact = next((c for c in self.customer.contacts if selection and c.entity_id == selection[0]), None)
        if contact is None:
            messagebox.showinfo(action, "Select a contact first.", parent=self)
        return contact

    def _save_contacts(self, select_id: str = "") -> bool:
        """Contacts save with the whole customer, so the customer needs a Name first."""
        if not self._save_customer(title="Save Contact"):
            return False
        self._refresh_contacts(select_id)
        return True

    def _add_contact(self) -> None:
        if not self.name_var.get().strip():
            messagebox.showerror("Add Contact", "Enter the company Name before adding contact people.", parent=self)
            return
        contact = Contact(is_primary=not any(c.is_primary for c in self.customer.contacts))
        if not _ContactDialog(self, "Add Contact", contact).accepted:
            return
        self.customer.contacts.append(contact)
        self._make_flag_unique(contact)
        self._save_contacts(contact.entity_id)

    def _edit_contact(self) -> None:
        contact = self._selected_contact("Edit Contact")
        if contact is None or not _ContactDialog(self, "Edit Contact", contact).accepted:
            return
        self._make_flag_unique(contact)
        self._save_contacts(contact.entity_id)

    def _remove_contact(self) -> None:
        contact = self._selected_contact("Remove Contact")
        if contact is None:
            return
        if not messagebox.askyesno(
            "Remove Contact",
            f"Remove {contact.name or 'this contact'}?\n\nTo keep them on record, Edit and tick Inactive instead.",
            parent=self,
        ):
            return
        self.customer.contacts.remove(contact)
        self._save_contacts()

    def _set_contact_flag(self, flag: str) -> None:
        contact = self._selected_contact("Contacts")
        if contact is None:
            return
        setattr(contact, flag, True)
        self._make_flag_unique(contact)
        self._save_contacts(contact.entity_id)

    def _make_flag_unique(self, chosen: Contact) -> None:
        """Only one contact per customer can be primary, and only one can be the invoice Attn."""
        for flag in ("is_primary", "invoice_attn"):
            if getattr(chosen, flag):
                for contact in self.customer.contacts:
                    if contact is not chosen:
                        setattr(contact, flag, False)

    # ==================================================
    # List
    # ==================================================

    def _refresh_list(self) -> None:
        try:
            self._summaries = self._store.list_summaries()
        except (RuntimeError, OSError) as error:
            messagebox.showerror("Contact Registry", f"Could not list contacts:\n{error}", parent=self)
            return
        self._filter_list()

    def _filter_list(self) -> None:
        """Show the loaded summaries that match the search; typing doesn't re-read the database."""
        records = self._summaries
        search = self.search_var.get().strip().lower()
        if search:
            records = [
                record
                for record in records
                if search in record.get("name", "").lower() or search in record.get("customer_code", "").lower()
            ]
        records = sorted(records, key=lambda record: sort_value(record.get(self._sort_column, "")),
                         reverse=self._sort_reverse)
        records.sort(key=lambda record: record["status"] == "Inactive")
        selected = self.customer.entity_id
        self.tree.delete(*self.tree.get_children())
        for record in records:
            self.tree.insert(
                "",
                tk.END,
                iid=record["id"],
                tags=("inactive",) if record["status"] == "Inactive" else (),
                values=(
                    record["name"],
                    record["customer_code"],
                    record["relationship"],
                    record["status"],
                    record["city"],
                    record["state"],
                    record["phone"],
                ),
            )
        if selected and self.tree.exists(selected):
            self.tree.selection_set(selected)

    def _sort_list(self, column: str) -> None:
        self._sort_reverse = not self._sort_reverse if self._sort_column == column else False
        self._sort_column = column
        self._filter_list()

    def _on_select(self, _event=None) -> None:
        if self._suppress_select:
            return
        selection = self.tree.selection()
        if not selection:
            return
        if not self._confirm_discard_changes("Contact Registry"):
            self._suppress_select = True
            try:
                self.tree.selection_remove(*selection)
                if self.customer.entity_id and self.tree.exists(self.customer.entity_id):
                    self.tree.selection_set(self.customer.entity_id)
            finally:
                self._suppress_select = False
            return
        try:
            customer = self._store.load(selection[0])
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Contact Registry", f"Could not load contact:\n{error}", parent=self)
            return
        if customer is None:
            return
        self._show_customer(customer)

    def _show_customer(self, customer: Customer) -> None:
        self.customer = customer
        self._saved_id = customer.entity_id
        self._write_form_from_customer()
        self._saved_snapshot = self._current_header_snapshot()

    def _reload_saved_customer(self) -> None:
        try:
            customer = self._store.load(self.customer.entity_id)
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Contact Registry", f"Could not load contact:\n{error}", parent=self)
            return
        if customer is not None:
            self._show_customer(customer)
            self._refresh_list()

    # Session timeout (qms_common.session.SessionParticipant)
    session_key = "customer_registry.customer"

    def has_unsaved_changes(self) -> bool:
        return self._session_snapshot() != self._saved_snapshot

    def session_title(self) -> str:
        return f"Contact Registry - {self.name_var.get().strip() or 'new contact'}"

    def session_save(self) -> None:
        self._save_customer()

    def session_draft(self) -> dict:
        self._read_form_into_customer()
        return {
            "entity_id": self._saved_id,
            "customer": jsonable(self.customer),
            "fields": read_variables(self._form_variables()),
        }

    def session_restore(self, draft: dict) -> None:
        data = dict(draft.get("customer") or {})
        contacts = [Contact(**contact) for contact in data.pop("contacts", [])]
        self.customer = Customer(**data, contacts=contacts)
        entity_id = draft.get("entity_id")
        if entity_id:
            self.customer.entity_id = str(entity_id)
        self._saved_id = str(entity_id) if entity_id else None
        self._write_form_from_customer()
        write_variables(self._form_variables(), draft.get("fields", {}))
        self._saved_snapshot = None

    # ==================================================
    # Actions
    # ==================================================

    def _new_customer(self) -> None:
        if not self._confirm_discard_changes("New Contact"):
            return
        self.customer = Customer()
        self._saved_id = None
        self._write_form_from_customer()
        self.tree.selection_remove(*self.tree.selection())
        self._saved_snapshot = self._current_header_snapshot()

    def _save_customer(self, title: str = "Save Contact") -> bool:
        self._read_form_into_customer()
        if not self.customer.name:
            messagebox.showerror(title, "Enter a Name before saving.", parent=self)
            return False
        as_new = self._saved_id is None
        try:
            try:
                self._store.save(self.customer, as_new=as_new)
            except StaleCustomerError as error:
                choice = messagebox.askyesnocancel(
                    title,
                    f"{error}\n\nYes - save yours and replace their changes.\n"
                    "No - discard your edits and load their version.\n"
                    "Cancel - keep editing.",
                    icon="warning",
                    parent=self,
                )
                if choice is None:
                    return False
                if not choice:
                    self._reload_saved_customer()
                    return False
                self._store.save(self.customer, as_new=as_new, overwrite=True)
        except (DatabaseError, OSError, ValueError) as error:
            messagebox.showerror(title, f"Could not save contact:\n{error}", parent=self)
            return False
        self._saved_id = self.customer.entity_id
        self._refresh_list()
        self._refresh_documents_summary()
        self._saved_snapshot = self._current_header_snapshot()
        if self.customer.customer_code.strip():
            customer = self.customer
            offer_folder_move(self, title, CUSTOMER, customer.entity_id,
                              lambda _root: default_customer_folder(customer))
        return True

    def _documents(self, files=()):
        title = "Contact Documents"
        if self._saved_id is None:
            messagebox.showinfo(title, "Save the contact first.", parent=self)
            return
        entity_id = self.customer.entity_id

        def resolve(root):
            saved = self._store.load(entity_id)
            if saved is None:
                raise ValueError("This contact is no longer in the database.")
            return ensure_customer_folder(root, saved)

        window = open_record_documents(self, title, resolve, files)
        if window is not None:
            def closed(event):
                if event.widget is window.window:
                    self.after_idle(self._refresh_documents_after_close)
            window.window.bind("<Destroy>", closed, add="+")
        return window

    def _refresh_documents_after_close(self) -> None:
        if self.winfo_exists():
            self._refresh_documents_summary()

    def _delete_customer(self) -> None:
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo("Delete Contact", "Select a contact first.", parent=self)
            return
        if not messagebox.askyesno(
            "Delete Contact", f"Delete {self.customer.name or 'this contact'}?", parent=self
        ):
            return
        try:
            self._store.delete(selection[0])
        except CustomerInUseError as error:
            messagebox.showinfo("Delete Contact", str(error), parent=self)
            return
        except (DatabaseError, OSError) as error:
            messagebox.showerror("Delete Contact", f"Could not delete contact:\n{error}", parent=self)
            return
        self._new_customer()
        self._refresh_list()


class _ContactDialog:
    """Add/edit one contact in place; ``accepted`` is True if OK was pressed."""

    ROLES = ("Purchasing", "Accounts Payable", "Quality", "Engineering", "Shipping/Receiving")

    def __init__(self, parent: tk.Misc, title: str, contact: Contact) -> None:
        self.accepted = False
        self._contact = contact
        self._dialog = tk.Toplevel(parent)
        self._dialog.title(title)
        self._dialog.transient(parent.winfo_toplevel())
        self._dialog.resizable(False, False)
        frame = ttk.Frame(self._dialog, padding=16)
        frame.pack(fill=tk.BOTH, expand=True)
        frame.columnconfigure(1, weight=1)

        self._vars = {
            "name": tk.StringVar(value=contact.name),
            "title": tk.StringVar(value=contact.title),
            "role": tk.StringVar(value=contact.role),
            "phone": tk.StringVar(value=contact.phone),
            "email": tk.StringVar(value=contact.email),
        }
        first_entry = None
        for row, (key, label) in enumerate(
            (("name", "Name"), ("title", "Title"), ("role", "Role"), ("phone", "Phone"), ("email", "Email"))
        ):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky=tk.W, padx=(0, 8), pady=4)
            if key == "role":
                widget = ttk.Combobox(frame, textvariable=self._vars[key], values=self.ROLES, width=32)
            else:
                widget = ttk.Entry(frame, textvariable=self._vars[key], width=34)
            widget.grid(row=row, column=1, sticky=tk.EW, pady=4)
            first_entry = first_entry or widget

        self._flags = {
            "is_primary": tk.BooleanVar(value=contact.is_primary),
            "invoice_attn": tk.BooleanVar(value=contact.invoice_attn),
            "inactive": tk.BooleanVar(value=contact.inactive),
        }
        for offset, (key, label) in enumerate(
            (
                ("is_primary", "Primary contact"),
                ("invoice_attn", "Attn on invoices"),
                ("inactive", "Inactive (no longer there; kept for the record)"),
            )
        ):
            ttk.Checkbutton(frame, text=label, variable=self._flags[key]).grid(
                row=5 + offset, column=0, columnspan=2, sticky=tk.W, pady=2
            )

        buttons = ttk.Frame(frame)
        buttons.grid(row=8, column=0, columnspan=2, sticky=tk.E, pady=(12, 0))
        ttk.Button(buttons, text="OK", command=self._accept).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Cancel", command=self._dialog.destroy).pack(side=tk.LEFT, padx=(8, 0))
        self._dialog.bind("<Return>", lambda _event: self._accept())
        self._dialog.bind("<Escape>", lambda _event: self._dialog.destroy())
        center_window(self._dialog, parent)
        if first_entry is not None:
            first_entry.focus_set()
        self._dialog.grab_set()
        self._dialog.wait_window()

    def _accept(self) -> None:
        if not self._vars["name"].get().strip():
            messagebox.showerror("Contact", "Enter the contact's Name.", parent=self._dialog)
            return
        for key, variable in self._vars.items():
            setattr(self._contact, key, variable.get().strip())
        for key, variable in self._flags.items():
            setattr(self._contact, key, variable.get())
        self.accepted = True
        self._dialog.destroy()
