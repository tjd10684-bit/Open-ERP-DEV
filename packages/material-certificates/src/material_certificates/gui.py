"""Searchable certificate registry and picker; selecting never copies the PDF."""

from __future__ import annotations

import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

from customer_registry.persistence import CustomerStore
from customer_registry.picker import CustomerPickerStore, supplier_combobox
from qms_common.database import DatabaseError
from qms_common.document_store import DocumentStoreError
from qms_common.documents import open_file, show_in_file_manager
from qms_common.file_field import FileField
from qms_common.generated_files import show_generated_files
from qms_common.gui_helpers import center_window
from qms_common.save_shortcut import SaveButton
from qms_common.record_picker import RecordList
from qms_common.session import read_variables, write_variables
from qms_common.unsaved_changes import confirm_unsaved_changes

from .persistence import Certificate, CertificateStore, CertificateStoreLike
from .labels import copy_label_to_downloads, material_tag_fit, material_tag_lines, save_material_label

_ERRORS = (DatabaseError, DocumentStoreError, OSError, ValueError)


class CertificateList(ttk.Frame):
    def __init__(
        self, parent: tk.Misc, *, available_only: bool = False, store: CertificateStoreLike = CertificateStore,
    ) -> None:
        super().__init__(parent)
        self.available_only = available_only
        self.store = store
        detail = ttk.Frame(self)
        detail.pack(side=tk.BOTTOM, fill=tk.X, pady=(6, 0))
        ttk.Label(detail, text="Selected Material / Spec:").pack(anchor=tk.W)
        text_frame = ttk.Frame(detail)
        text_frame.pack(fill=tk.X)
        self.material_detail = tk.Text(
            text_frame, height=2, width=20, wrap=tk.WORD, state=tk.DISABLED, font="TkDefaultFont",
        )
        self.material_detail.pack(side=tk.LEFT, fill=tk.X, expand=True)
        scrollbar = ttk.Scrollbar(text_frame, orient=tk.VERTICAL, command=self.material_detail.yview)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.material_detail.configure(yscrollcommand=scrollbar.set)
        self.listing = RecordList(self, [], (
            ("cert_number", "Cert Number", 160), ("supplier", "Supplier", 160),
            ("material", "Material / Spec", 160), ("heat_number", "Heat / Lot", 160),
            ("id", "Internal ID", 160), ("status", "Status", 100),
        ), search_keys=("notes",))
        self.listing.pack(fill=tk.BOTH, expand=True)
        self.search = self.listing.search_var
        self.tree = self.listing.tree
        self.tree.bind("<<TreeviewSelect>>", self._show_material, add="+")
        self.suggestions = self.listing.enable_typeahead("cert_number")
        self.records: list[Certificate] = []
        self.refresh()

    def refresh(self) -> None:
        try:
            self.records = self.store.list_records(available_only=self.available_only)
        except _ERRORS as error:
            messagebox.showerror("Material Certificates", str(error), parent=self)
            return
        self.filter()

    def filter(self) -> None:
        self.listing.records = [
            dict(id=record.entity_id, cert_number=record.cert_number, supplier=record.supplier,
                 material=" ".join(record.material.splitlines()), heat_number=record.heat_number, status=record.status,
                 notes=record.notes)
            for record in self.records
        ]
        self.listing.refresh()
        self._show_material()

    def _show_material(self, _event: object = None) -> None:
        selected = self.tree.selection()
        record = next((record for record in self.records if selected and record.entity_id == selected[0]), None)
        self.material_detail.configure(state=tk.NORMAL)
        self.material_detail.delete("1.0", tk.END)
        if record:
            self.material_detail.insert("1.0", record.material)
        self.material_detail.configure(state=tk.DISABLED)

    def selected(self) -> Certificate | None:
        selected = self.tree.selection()
        if not selected:
            messagebox.showinfo("Material Certificates", "Select a certificate first.", parent=self)
            return None
        try:
            return self.store.load(selected[0])
        except _ERRORS as error:
            messagebox.showerror("Material Certificates", str(error), parent=self)
            return None

    def open_pdf(self) -> None:
        record = self.selected()
        if record is not None:
            try:
                open_file(self.store.pdf(record))
            except _ERRORS as error:
                messagebox.showerror("Material Certificates", str(error), parent=self)


class CertificateRegistryFrame(ttk.Frame):
    def __init__(
        self, parent: tk.Misc, *, store: CertificateStoreLike = CertificateStore,
        supplier_store: CustomerPickerStore = CustomerStore,
    ) -> None:
        super().__init__(parent, padding=12)
        self.store = store
        self.current: Certificate | None = None
        self.separate_material = False
        toolbar = ttk.Frame(self)
        toolbar.pack(fill=tk.X)
        for text, command in (
            ("New Certificate", self.new), ("New Material Line...", self.new_material_line), ("Save", self.save),
            ("Open PDF", lambda: self.list.open_pdf()),
            ("Show in Explorer", self.show), ("Refresh", self.refresh),
            ("Material Label...", self.material_label),
        ):
            button = SaveButton if text == "Save" else ttk.Button
            button(toolbar, text=text, command=command).pack(side=tk.LEFT, padx=(0, 8))
        self.list = CertificateList(self, store=store)
        self.list.pack(fill=tk.BOTH, expand=True, pady=12)
        self.list.tree.bind("<<TreeviewSelect>>", self.select, add="+")
        form = ttk.Frame(self)
        form.pack(fill=tk.X)
        form.columnconfigure(1, weight=1)
        self.variables = {name: tk.StringVar() for name in (
            "cert_number", "supplier", "material", "material_tag", "heat_number", "notes",
        )}
        self.material_tag_hint = tk.StringVar()
        labels = ("Cert Number", "Supplier", "Material / Spec", "Material Tag Line", "Heat / Lot", "Notes")
        for row, (name, label) in enumerate(zip(self.variables, labels)):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky=tk.W, padx=(0, 8), pady=3)
            if name == "supplier":
                self.supplier = supplier_combobox(form, self.variables[name], store=supplier_store)
                self.supplier.grid(row=row, column=1, sticky=tk.EW)
            else:
                ttk.Entry(form, textvariable=self.variables[name]).grid(row=row, column=1, sticky=tk.EW)
            if name == "material_tag":
                ttk.Label(
                    form, textvariable=self.material_tag_hint, style="Hint.TLabel", wraplength=380,
                ).grid(row=row, column=2, sticky=tk.W, padx=(8, 0))
        self.variables["material_tag"].trace_add("write", self.update_material_tag_hint)
        self.update_material_tag_hint()
        self.path = tk.StringVar()
        self.file = FileField(
            form, variable=self.path, title="Register Material Certificate",
            filetypes=[("PDF files", "*.pdf")], readonly=True, kind="certificate",
        )
        self.file.grid(row=6, column=1, sticky=tk.EW, pady=5)
        ttk.Label(form, text="PDF").grid(row=6, column=0, sticky=tk.W)
        self.is_finished = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            form, text="Used / Finished - material is no longer available for inspection",
            variable=self.is_finished,
        ).grid(row=7, column=1, sticky=tk.W, pady=5)
        self.status = tk.StringVar(value="Register materials; jobs link the stored PDF. "
                                   "Use New Material Line for another spec/heat in the same packet.")
        ttk.Label(self, textvariable=self.status, wraplength=900, style="Hint.TLabel").pack(anchor=tk.W)
        self.saved = self.snapshot()

    def snapshot(self) -> tuple[str, ...]:
        return (*[variable.get() for variable in self.variables.values()], self.path.get(), str(self.is_finished.get()))

    def confirm_discard(self) -> bool:
        if self.snapshot() == self.saved:
            return True
        return confirm_unsaved_changes(
            self, "Material Certificates", "certificate", self.save, lambda: self.snapshot() == self.saved
        )

    # Session timeout (qms_common.session.SessionParticipant)
    session_key = "material_certificates.certificate"

    def has_unsaved_changes(self) -> bool:
        return self.snapshot() != self.saved

    def session_title(self) -> str:
        number = self.variables["cert_number"].get().strip()
        return f"Material certificate - {number or 'new certificate'}"

    def session_save(self) -> None:
        self.save()

    def session_draft(self) -> dict:
        return {
            "entity_id": self.current.entity_id if self.current else None,
            "separate_material": self.separate_material,
            "fields": read_variables({**self.variables, "path": self.path, "is_finished": self.is_finished}),
        }

    def session_restore(self, draft: dict) -> None:
        record = self.store.load(draft["entity_id"]) if draft.get("entity_id") else None
        self.display(record)
        self.separate_material = bool(draft.get("separate_material", False)) and record is None
        fields = dict(draft.get("fields", {}))
        if record is not None:
            fields.pop("path", None)
        write_variables({**self.variables, "path": self.path, "is_finished": self.is_finished}, fields)
        self.saved = ()
        self.status.set("Recovered draft - check it, then Save")

    def display(self, record: Certificate | None) -> None:
        path = self.store.pdf(record) if record else None
        self.current = record
        self.separate_material = False
        self.is_finished.set(record.is_finished if record else False)
        for name, variable in self.variables.items():
            variable.set(getattr(record, name) if record else "")
        self.path.set(str(path) if path else "")
        self.file.button.configure(state=tk.DISABLED if record else tk.NORMAL)
        self.status.set(
            f"Internal ID: {record.entity_id} | {record.status}" if record
            else "Select a PDF and enter its cert number."
        )
        self.saved = self.snapshot()

    def new(self) -> None:
        if self.confirm_discard():
            self.list.tree.selection_remove(*self.list.tree.selection())
            self.display(None)

    def new_material_line(self) -> None:
        if not self.confirm_discard():
            return
        record = self.list.selected()
        if record is None:
            return
        try:
            path = self.store.pdf(record)
        except _ERRORS as error:
            messagebox.showerror("Material Certificates", str(error), parent=self)
            return
        self.list.tree.selection_remove(*self.list.tree.selection())
        self.display(None)
        self.separate_material = True
        self.variables["cert_number"].set(record.cert_number)
        self.variables["supplier"].set(record.supplier)
        self.path.set(str(path))
        self.status.set("New material line sharing the selected PDF. Enter its Material / Spec, "
                        "Heat / Lot and tag line, then Save. Existing lines stay unchanged.")
        self.saved = ()

    def select(self, _event: object = None) -> None:
        selected = self.list.tree.selection()
        if not selected or (self.current and selected[0] == self.current.entity_id):
            return
        if not self.confirm_discard():
            if self.current and self.list.tree.exists(self.current.entity_id):
                self.list.tree.selection_set(self.current.entity_id)
            else:
                self.list.tree.selection_remove(*selected)
            return
        try:
            self.display(self.store.load(selected[0]))
        except _ERRORS as error:
            messagebox.showerror("Material Certificates", str(error), parent=self)

    def update_material_tag_hint(self, *_args: object) -> None:
        self.material_tag_hint.set(material_tag_fit(self.variables["material_tag"].get()))

    def save(self) -> None:
        record = Certificate(
            **{name: var.get().strip() for name, var in self.variables.items()},
            is_finished=self.is_finished.get(),
        )
        try:
            if record.material_tag:
                material_tag_lines(record.material_tag)
            if self.current:
                if self.path.get() != str(self.store.pdf(self.current)):
                    raise ValueError("Existing certificate PDFs cannot be replaced. Use New Certificate instead.")
                record.entity_id = self.current.entity_id
                record.updated_at = self.current.updated_at
                record.material_class = self.current.material_class
                record.material_subclass = self.current.material_subclass
                self.store.save_metadata(record)
                record = self.store.load(record.entity_id)
            else:
                if not self.path.get():
                    raise ValueError("Select a PDF certificate.")
                record, reused = self.store.register(
                    record, Path(self.path.get()), separate_material=self.separate_material,
                )
                if reused:
                    messagebox.showinfo(
                        "Material Certificates",
                        "This PDF/material is already registered. Its existing record was reused; "
                        "metadata was not overwritten. To add another bar/spec from this packet, "
                        "select the record and use New Material Line...\n\n"
                        + record.label(), parent=self,
                    )
            self.display(record)
            self.list.refresh()
            self.list.search.set("")
            self.list.tree.selection_set(record.entity_id)
        except _ERRORS as error:
            messagebox.showerror("Material Certificates", str(error), parent=self)

    def show(self) -> None:
        record = self.list.selected()
        if record:
            try:
                show_in_file_manager(self.store.pdf(record))
            except _ERRORS as error:
                messagebox.showerror("Material Certificates", str(error), parent=self)

    def refresh(self) -> None:
        self.list.refresh()

    def material_label(self) -> None:
        if self.snapshot() != self.saved:
            messagebox.showwarning(
                "Material Label", "Save your changes before generating a label from the selected record.",
                parent=self,
            )
            return
        record = self.list.selected()
        if record is None:
            return
        try:
            path = save_material_label(record)
        except (*_ERRORS, RuntimeError) as error:
            messagebox.showerror("Material Label", str(error), parent=self)
            return
        try:
            download_path = copy_label_to_downloads(path)
        except _ERRORS as error:
            messagebox.showerror(
                "Material Label - Downloads Copy Failed",
                f"Your managed label was saved to:\n{path}\n\n"
                f"The additional Downloads copy failed:\n{error}\n\n"
                "The managed label is still available; do not assume the Downloads copy is current.",
                parent=self,
            )
            return
        show_generated_files(
            self, "Material Label Generated", download_path, folder=download_path.parent,
            erp_message="ERP copy saved beside the material certificate.",
            details="Import the 300-DPI PNG into P-touch Editor and size it to 62 x 88 mm.\n"
            "Header, Mat: (12 pt, 2 lines), Supplier and Cert (10 pt), Heat / Lot (6 pt), "
            "then a full-width high-damage-tolerance QR.\n"
            "Brother QL-800 / DK-2251: select 62 mm continuous roll, 88 mm label length, "
            "and Actual Size / 100% (not Fit).\n"
            "The header prints in the company colour when packing labels use Color; "
            "everything else is black. Test one label and scan it before making a batch.",
        )


def choose_certificate(parent: tk.Misc, *, store: CertificateStoreLike = CertificateStore) -> Certificate | None:
    window = tk.Toplevel(parent)
    window.title("Choose Material Certificate")
    window.geometry("950x450")
    window.transient(parent.winfo_toplevel())
    listing = CertificateList(window, available_only=True, store=store)
    listing.pack(fill=tk.BOTH, expand=True, padx=12, pady=12)
    selected: list[Certificate] = []

    def accept() -> None:
        record = listing.selected()
        if record:
            try:
                store.require_available(record)
                store.pdf(record)
            except _ERRORS as error:
                messagebox.showerror("Material Certificates", str(error), parent=window)
                return
            selected.append(record)
            window.destroy()

    buttons = ttk.Frame(window)
    buttons.pack(fill=tk.X, padx=12, pady=(0, 12))
    ttk.Button(buttons, text="Open PDF", command=listing.open_pdf).pack(side=tk.LEFT)
    ttk.Button(buttons, text="Cancel", command=window.destroy).pack(side=tk.RIGHT)
    ttk.Button(buttons, text="Use Selected", command=accept).pack(side=tk.RIGHT, padx=(0, 8))
    listing.tree.bind("<Double-1>", lambda event: accept()
                      if listing.tree.identify_region(event.x, event.y) in ("cell", "tree") else None)
    window.bind("<Return>", lambda _event: accept())
    window.bind("<Escape>", lambda _event: window.destroy())
    center_window(window, parent)
    previous_grab = window.grab_current()
    window.grab_set()
    listing.listing.search_entry.focus_set()
    parent.wait_window(window)
    if previous_grab is not None and previous_grab.winfo_exists():
        previous_grab.grab_set()
    return selected[0] if selected else None
