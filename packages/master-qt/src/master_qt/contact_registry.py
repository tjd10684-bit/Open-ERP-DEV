"""Qt Contact Registry backed exclusively by the connected workspace API."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path, PurePosixPath

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QPushButton, QSplitter, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from customer_registry.customer_model import Contact, Customer
from erp_api.client import ApiClient, RemoteCustomerStore
from qms_common.document_store import customer_folder

from .editing import run_editor_request
from .requests import Request
from .widgets import hint, tree


_COMPANY_FIELDS = {
    "name": "Name *", "customer_code": "Contact Code", "street_address": "Street Address",
    "city": "City", "state": "State", "zip_code": "Zip", "phone": "Phone", "email": "Email",
    "default_terms": "Default Terms",
}


class ContactEditorDialog(QDialog):
    def __init__(self, parent: QWidget, contact: Contact) -> None:
        super().__init__(parent)
        self.setWindowTitle("Edit Contact Person" if contact.name else "Add Contact Person")
        self.contact = contact
        form = QFormLayout(self)
        self.fields: dict[str, QLineEdit] = {}
        for key, label in (
            ("name", "Name *"), ("title", "Title"), ("role", "Role"), ("phone", "Phone"), ("email", "Email"),
        ):
            field = QLineEdit(getattr(contact, key))
            self.fields[key] = field
            form.addRow(label, field)
        self.flags: dict[str, QCheckBox] = {}
        for key, label in (
            ("is_primary", "Primary contact"), ("invoice_attn", "Attn on invoices"),
            ("inactive", "Inactive (kept for the record)"),
        ):
            check = QCheckBox(label)
            check.setChecked(getattr(contact, key))
            self.flags[key] = check
            form.addRow("", check)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def _accept(self) -> None:
        if not self.fields["name"].text().strip():
            QMessageBox.warning(self, "Contact Person", "Enter the contact's Name.")
            return
        for key, field in self.fields.items():
            setattr(self.contact, key, field.text().strip())
        for key, check in self.flags.items():
            setattr(self.contact, key, check.isChecked())
        self.accept()


class ContactRegistryPage(QWidget):
    """Company, supplier, and people contacts with stale-edit and linked-delete safeguards."""

    session_key = "customer_registry.customer"

    def __init__(self, client: ApiClient | None, *, store=None) -> None:
        super().__init__()
        self.client = client
        self.store = store if store is not None else (RemoteCustomerStore(client) if client else None)
        self.customer = Customer()
        self._saved_id: str | None = None
        self._summaries: list[dict[str, str]] = []
        self.request: Request | None = None
        self._building = False
        layout = QVBoxLayout(self)
        actions = QHBoxLayout()
        self.new_button = QPushButton("New Contact")
        self.new_button.clicked.connect(self.new_contact)
        actions.addWidget(self.new_button)
        self.save_button = QPushButton("Save")
        self.save_button.clicked.connect(self.save)
        actions.addWidget(self.save_button)
        self.delete_button = QPushButton("Delete")
        self.delete_button.clicked.connect(self.delete_contact)
        actions.addWidget(self.delete_button)
        self.documents_button = QPushButton("Documents...")
        self.documents_button.clicked.connect(self.open_documents)
        actions.addWidget(self.documents_button)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        actions.addWidget(self.refresh_button)
        actions.addStretch(1)
        layout.addLayout(actions)
        self.notice = hint("Only active customers appear in new-work customer pickers.")
        layout.addWidget(self.notice)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        layout.addWidget(splitter, 1)
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search by name or contact code...")
        self.search.textChanged.connect(self._filter)
        left_layout.addWidget(self.search)
        self.records = tree((
            ("name", "Name", 170), ("customer_code", "Code", 80), ("relationship", "Relationship", 130),
            ("status", "Status", 75), ("city", "City", 110), ("state", "State", 55), ("phone", "Phone", 110),
        ))
        self.records.itemSelectionChanged.connect(self.open_selected)
        self.records.itemDoubleClicked.connect(lambda *_: self.open_selected())
        left_layout.addWidget(self.records)
        splitter.addWidget(left)

        editor = QWidget()
        editor_layout = QVBoxLayout(editor)
        form = QFormLayout()
        self.fields: dict[str, QLineEdit] = {}
        for key, label in _COMPANY_FIELDS.items():
            field = QLineEdit()
            field.textChanged.connect(self._mark_dirty)
            self.fields[key] = field
            form.addRow(label, field)
        self.customer_role = QCheckBox("Customer")
        self.customer_role.setChecked(True)
        self.supplier_role = QCheckBox("Supplier")
        self.inactive = QCheckBox("Inactive")
        for control in (self.customer_role, self.supplier_role, self.inactive):
            control.toggled.connect(self._mark_dirty)
        form.addRow("Relationship", self.customer_role)
        form.addRow("", self.supplier_role)
        form.addRow("", self.inactive)
        form.addRow(hint(
            "Select Customer, Supplier, or both. Default Terms (for example NET45) pre-fills new invoices; "
            "leave blank for the invoice builder default."
        ))
        editor_layout.addLayout(form)
        editor_layout.addWidget(QLabel("Contact People"))
        self.contacts = tree((
            ("name", "Name", 120), ("title", "Title", 100), ("role", "Role", 100),
            ("phone", "Phone", 100), ("email", "Email", 150), ("flags", "Flags", 150),
        ))
        editor_layout.addWidget(self.contacts, 1)
        contact_actions = QHBoxLayout()
        for label, callback in (
            ("Add...", self.add_person), ("Edit...", self.edit_person), ("Remove", self.remove_person),
            ("Set Primary", lambda: self.set_contact_flag("is_primary")),
            ("Attn on Invoices", lambda: self.set_contact_flag("invoice_attn")),
        ):
            button = QPushButton(label)
            button.clicked.connect(callback)
            contact_actions.addWidget(button)
        editor_layout.addLayout(contact_actions)
        editor_layout.addWidget(hint(
            "Contact changes save with the company. Invoices use the active Attn contact, then the active primary."
        ))
        splitter.addWidget(editor)
        splitter.setStretchFactor(1, 1)
        self._saved_snapshot = self._snapshot()
        self._update_controls()
        self.refresh()

    @property
    def busy(self) -> bool:
        return self.request is not None and self.request.running

    def _mark_dirty(self, *_args) -> None:
        if not self._building:
            self.notice.setText("Unsaved changes.")

    def _snapshot(self) -> dict:
        return {
            "company": {key: field.text() for key, field in self.fields.items()},
            "is_customer": self.customer_role.isChecked(), "is_supplier": self.supplier_role.isChecked(),
            "inactive": self.inactive.isChecked(),
            "contacts": [asdict(contact) for contact in self.customer.contacts],
        }

    def has_unsaved_changes(self) -> bool:
        return self._snapshot() != self._saved_snapshot

    def _update_controls(self) -> None:
        enabled = self.store is not None and not self.busy
        for control in (
            self.new_button, self.save_button, self.delete_button, self.documents_button, self.refresh_button,
        ):
            control.setEnabled(enabled)

    def _run(self, action, finished, *, editor=False) -> None:
        if self.store is None or self.busy:
            return
        if editor:
            self.request = run_editor_request(self, action, finished, self._failed)
        else:
            self.request = Request(self, action, finished, self._failed)
        self._update_controls()

    def _failed(self, error: Exception) -> None:
        self.notice.setText(str(error))
        self._update_controls()

    def refresh(self) -> None:
        if self.store is None or self.busy:
            return

        def loaded(rows) -> None:
            self._summaries = rows
            self._filter()
            self.notice.setText(f"{len(rows)} contact record(s).")
            self._update_controls()

        self._run(self.store.list_summaries, loaded)

    def _filter(self, *_args) -> None:
        search = self.search.text().strip().casefold()
        visible = [
            row for row in self._summaries
            if not search or search in row.get("name", "").casefold()
            or search in row.get("customer_code", "").casefold()
        ]
        visible.sort(key=lambda row: (row.get("status") == "Inactive", row.get("name", "").casefold()))
        self.records.clear()
        for record in visible:
            item = QTreeWidgetItem([
                record.get("name", ""), record.get("customer_code", ""), record.get("relationship", ""),
                record.get("status", ""), record.get("city", ""), record.get("state", ""), record.get("phone", ""),
            ])
            item.setData(0, Qt.ItemDataRole.UserRole, record["id"])
            self.records.addTopLevelItem(item)

    def _write_customer(self, customer: Customer, *, saved: bool = True) -> None:
        self.customer = customer
        self._saved_id = customer.entity_id if saved else None
        self._building = True
        for key, field in self.fields.items():
            field.setText(getattr(customer, key))
        self.customer_role.setChecked(customer.is_customer)
        self.supplier_role.setChecked(customer.is_supplier)
        self.inactive.setChecked(customer.inactive)
        self._show_contacts()
        self._building = False
        self._saved_snapshot = self._snapshot()
        self.notice.setText(customer.name or "New contact.")

    def _read_customer(self) -> Customer:
        values = {key: field.text().strip() for key, field in self.fields.items()}
        values["default_terms"] = values["default_terms"].upper()
        return Customer(
            **values,
            entity_id=self.customer.entity_id, contacts=self.customer.contacts,
            is_customer=self.customer_role.isChecked(), is_supplier=self.supplier_role.isChecked(),
            inactive=self.inactive.isChecked(), updated_at=self.customer.updated_at,
        )

    def _confirm_discard(self) -> bool:
        if not self.has_unsaved_changes():
            return True
        answer = QMessageBox.warning(
            self, "Unsaved Contact", "Discard unsaved changes?",
            QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        return answer == QMessageBox.StandardButton.Discard

    def new_contact(self) -> None:
        if not self._confirm_discard():
            return
        self._write_customer(Customer(), saved=False)
        self.records.clearSelection()

    def open_selected(self, *_args) -> None:
        row = self.records.currentItem()
        if row is None:
            return
        entity_id = row.data(0, Qt.ItemDataRole.UserRole)
        if entity_id == self.customer.entity_id:
            return
        if not self._confirm_discard():
            self.records.blockSignals(True)
            self.records.setCurrentItem(None)
            self.records.blockSignals(False)
            return

        def loaded(customer) -> None:
            if customer is None:
                self.notice.setText("This contact no longer exists. Refresh the list.")
            else:
                self._write_customer(customer)

        self._run(lambda: self.store.load(entity_id), loaded)

    def save(self) -> None:
        if self.store is None or self.busy:
            return
        customer = self._read_customer()
        if not customer.name:
            self.notice.setText("Enter a Name before saving.")
            return
        as_new = self._saved_id is None

        def save_action(overwrite=False):
            return self.store.save(customer, as_new=as_new, overwrite=overwrite)

        def saved(_result=None) -> None:
            self._write_customer(customer)
            self.refresh()

        def failed(error: Exception) -> None:
            self.setEnabled(True)
            from customer_registry.persistence import StaleCustomerError

            if isinstance(error, StaleCustomerError):
                box = QMessageBox(self)
                box.setWindowTitle("Save Contact")
                box.setText(
                    f"{error}\n\nYes - save yours and replace their changes.\n"
                    "No - discard your edits and load their version.\nCancel - keep editing."
                )
                replace = box.addButton("Replace", QMessageBox.ButtonRole.YesRole)
                reload_button = box.addButton("Load Their Version", QMessageBox.ButtonRole.NoRole)
                box.addButton(QMessageBox.StandardButton.Cancel)
                box.exec()
                if box.clickedButton() is replace:
                    self._run(lambda: save_action(True), saved, editor=True)
                elif box.clickedButton() is reload_button:
                    self._run(lambda: self.store.load(customer.entity_id), lambda latest: (
                        self._write_customer(latest) if latest is not None else self._failed(
                            ValueError("This contact no longer exists. Refresh the list.")
                        )
                    ))
                return
            self.notice.setText(str(error))
            self._update_controls()

        self.request = run_editor_request(self, lambda: save_action(False), saved, failed)
        self._update_controls()

    def _show_contacts(self, select_id: str = "") -> None:
        self.contacts.clear()
        for contact in self.customer.contacts:
            flags = ", ".join(label for label, active in (
                ("Primary", contact.is_primary), ("Attn", contact.invoice_attn), ("Inactive", contact.inactive),
            ) if active)
            row = QTreeWidgetItem([contact.name, contact.title, contact.role, contact.phone, contact.email, flags])
            row.setData(0, Qt.ItemDataRole.UserRole, contact.entity_id)
            self.contacts.addTopLevelItem(row)
            if contact.entity_id == select_id:
                self.contacts.setCurrentItem(row)

    def _selected_person(self) -> Contact | None:
        row = self.contacts.currentItem()
        return next((contact for contact in self.customer.contacts
                     if row is not None and contact.entity_id == row.data(0, Qt.ItemDataRole.UserRole)), None)

    def add_person(self) -> None:
        if not self.fields["name"].text().strip():
            self.notice.setText("Enter the company Name before adding contact people.")
            return
        contact = Contact(is_primary=not any(person.is_primary for person in self.customer.contacts))
        dialog = ContactEditorDialog(self, contact)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.customer.contacts.append(contact)
            self._make_flag_unique(contact)
            self.save()

    def edit_person(self) -> None:
        contact = self._selected_person()
        if contact is None:
            self.notice.setText("Select a contact person first.")
            return
        if ContactEditorDialog(self, contact).exec() == QDialog.DialogCode.Accepted:
            self._make_flag_unique(contact)
            self.save()

    def remove_person(self) -> None:
        contact = self._selected_person()
        if contact is None:
            self.notice.setText("Select a contact person first.")
            return
        if QMessageBox.question(
            self, "Remove Contact Person",
            f"Remove {contact.name}?\n\nTo keep them on record, edit the contact and mark them inactive.",
        ) != QMessageBox.StandardButton.Yes:
            return
        self.customer.contacts.remove(contact)
        self.save()

    def set_contact_flag(self, flag: str) -> None:
        contact = self._selected_person()
        if contact is None:
            self.notice.setText("Select a contact person first.")
            return
        setattr(contact, flag, True)
        self._make_flag_unique(contact)
        self.save()

    def _make_flag_unique(self, selected: Contact) -> None:
        for flag in ("is_primary", "invoice_attn"):
            if getattr(selected, flag):
                for contact in self.customer.contacts:
                    if contact is not selected:
                        setattr(contact, flag, False)

    def delete_contact(self) -> None:
        row = self.records.currentItem()
        if row is None:
            self.notice.setText("Select a contact first.")
            return
        identity = row.data(0, Qt.ItemDataRole.UserRole)
        if QMessageBox.question(
            self, "Delete Contact", f"Delete {self.customer.name or 'this contact'}?"
        ) != QMessageBox.StandardButton.Yes:
            return

        def deleted(_result=None) -> None:
            self._write_customer(Customer(), saved=False)
            self.refresh()

        self._run(lambda: self.store.delete(identity), deleted, editor=True)

    def open_documents(self) -> None:
        if self.client is None or self.store is None:
            self.notice.setText("Connect to a workspace to open contact documents.")
            return
        if not self._saved_id:
            self.notice.setText("Save the contact first.")
            return
        identity = self._saved_id

        def locate_folder():
            saved = self.store.load(identity)
            if saved is None:
                raise ValueError("This contact is no longer in the workspace.")
            if not saved.customer_code.strip():
                raise ValueError("Give this contact a Contact Code before opening its documents.")
            return saved, self.client.document_root()

        def open_folder(result) -> None:
            customer, root = result
            folder = Path(root).joinpath(*PurePosixPath(str(
                customer_folder(customer.customer_code, customer.name)
            )).parts)
            folder.mkdir(parents=True, exist_ok=True)
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
                self.notice.setText(f"Could not open {folder}.")
            else:
                self.notice.setText("Contact documents folder opened.")

        self._run(locate_folder, open_folder)

    def confirm_close(self) -> bool:
        return not self.busy and self._confirm_discard()

    def session_title(self) -> str:
        return f"Contact Registry - {self.fields['name'].text().strip() or 'new contact'}"

    def session_save(self) -> None:
        self.save()

    def session_draft(self) -> dict:
        return {"entity_id": self._saved_id, "customer": asdict(self._read_customer())}

    def session_restore(self, draft: dict) -> None:
        data = dict(draft.get("customer") or {})
        data["contacts"] = [Contact(**contact) for contact in data.get("contacts", [])]
        self._write_customer(Customer(**data), saved=bool(draft.get("entity_id")))
        self._saved_snapshot = {}
        self.notice.setText("Restored unsaved contact draft.")
