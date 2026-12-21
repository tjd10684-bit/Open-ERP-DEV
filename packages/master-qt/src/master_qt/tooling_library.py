"""Qt Tooling Library page backed by the connected workspace API."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
import re

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QMenu, QMessageBox, QScrollArea, QSizePolicy,
    QTabWidget, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient, RemoteCustomerStore, RemoteToolingStore
from qms_common.document_store import PRODUCTION_FOLDER, ensure_folder
from qms_common.machines import Machine
from tooling_library.catalog import matches_assembly
from tooling_library.churn import ChurnProfile
from tooling_library.fusion import FusionTool, machine_from_filename, read_library
from tooling_library.model import ToolAssembly, ToolItem, format_money
from tooling_library.report import write_build_sheets

from .editing import button, confirm_discard
from .flow_layout import flow_row
from .generated_files import complete_generated_files, confirm_generated_replacement, generated_destination
from .requests import RequestOwner, api_context
from .toggle_switch import ToggleSwitch
from .tooling_assemblies import AssemblyDialog, FusionImportDialog, MachineCombo, stick_text
from .tooling_catalog import CatalogBrowser, ToolItemDialog, open_product
from .tooling_churn import ChurnProfileDialog
from .tooling_types import ManageTypesDialog
from .tooling_widgets import ID, ToolDialog, ToolEditor, confirm, fill_table, selected_id, selected_ids, tool_table
from .widgets import PageLayout, hint


class WhereUsedDialog(QDialog):
    """Workspace assemblies containing a catalog item, with navigation to the selected assembly."""

    def __init__(self, parent: QWidget, message: str, assemblies: list[ToolAssembly], item_id: str) -> None:
        super().__init__(parent)
        self.setWindowTitle("Where Used")
        self.selected_id = ""
        layout = QVBoxLayout(self)
        notice = hint(message)
        notice.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(notice)
        self.table = tool_table(("Tool #", 80), ("Assembly", 250), ("Machine", 175), ("Qty", 60))
        rows = []
        for assembly in assemblies:
            quantity = sum(c.quantity for c in assembly.components if c.item_id == item_id)
            rows.append((assembly.entity_id, (
                f"T{assembly.tool_number}" if assembly.tool_number else "", assembly.name, assembly.machine, quantity,
            )))
        fill_table(self.table, rows)
        if assemblies:
            self.table.selectRow(0)
        self.table.cellDoubleClicked.connect(lambda *_: self.go_to_assembly())
        layout.addWidget(self.table, 1)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.go_button = button("Go to Assembly", self.go_to_assembly)
        self.go_button.setEnabled(bool(assemblies))
        buttons.addWidget(self.go_button)
        buttons.addWidget(button("Close", self.reject))
        layout.addLayout(buttons)
        self.resize(620, min(420, 190 + len(assemblies) * 28))

    def go_to_assembly(self) -> None:
        self.selected_id = selected_id(self.table)
        if self.selected_id:
            self.accept()


class ToolingLibraryPage(RequestOwner, QScrollArea):
    """Catalog, assemblies, Fusion reconciliation and tooling churn through RemoteToolingStore."""

    session_key = "tooling_library"

    def __init__(self, client: ApiClient | None = None) -> None:
        super().__init__()
        self.client = client
        self.store = RemoteToolingStore(client) if client else None
        self.supplier_store = RemoteCustomerStore(client) if client else None
        self.items: dict[str, ToolItem] = {}
        self.assemblies: list[ToolAssembly] = []
        self.profiles: list[ChurnProfile] = []
        self.usage: dict[str, int] = {}
        self.machine_records: list[Machine] = []
        self.custom_types: dict[str, bool] = {}
        self.series: dict[str, list[str]] = {}
        self.dialog: ToolDialog | None = None
        self.drafts: dict[str, dict] = {}
        self.loaded = False
        self.setWidgetResizable(True)
        self.setFrameShape(QScrollArea.Shape.NoFrame)
        body = QWidget()
        layout = PageLayout(body)
        title = QLabel("Tooling Library")
        title.setObjectName("pageTitle")
        self.refresh_button = button("Refresh", self.refresh)
        self.import_button = button("Import Fusion Library...", self.import_fusion)
        self.manage_types_button = button("Types && Series...", self.manage_types_and_series)
        layout.addWidget(flow_row(title, self.refresh_button, self.import_button, self.manage_types_button))
        self.status = hint("Connect to a workspace to load Tooling Library.")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)
        layout.addWidget(self.status)
        self._catalog_tab()
        self._assembly_tab()
        self._churn_tab()
        self.setWidget(body)
        self._controls()
        if self.store:
            self.refresh()

    def _catalog_tab(self) -> None:
        self.resume_item = button("Resume Draft", lambda: self._item_editor(resume=True))
        self.catalog_actions = (
            button("Add Item", self.add_item), button("Edit Item", self.edit_item),
            button("Duplicate", self.duplicate_item), button("Delete Item", self.delete_item),
            button("Where Used...", self.where_used),
        )
        self.catalog_tab = CatalogBrowser([self.resume_item, *self.catalog_actions])
        self.catalog = self.catalog_tab.view
        self.catalog.itemDoubleClicked.connect(lambda row, _: self.edit_item() if row.data(0, ID) else None)
        self.catalog.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.catalog.customContextMenuRequested.connect(self._catalog_menu)
        self.catalog.itemSelectionChanged.connect(self._controls)
        self.tabs.addTab(self.catalog_tab, "Catalog")

    def _assembly_tab(self) -> None:
        page = QWidget()
        layout = PageLayout(page)
        self.machine_filter = MachineCombo(self.store, [], self.status.setText, refreshed=self._machine_names)
        self.assembly_search = QLineEdit()
        self.assembly_search.setPlaceholderText("Search assemblies, machines, components, suppliers or part #")
        self.assembly_search.setAccessibleName("Search assemblies")
        self.assembly_search.setClearButtonEnabled(True)
        filters = QHBoxLayout()
        filters.addWidget(self.assembly_search, 1)
        filters.addWidget(self.machine_filter)
        layout.addLayout(filters)
        self.include_cost = ToggleSwitch("Include cost")
        self.resume_assembly = button("Resume Draft", lambda: self._assembly_editor(resume=True))
        self.assembly_actions = (
            button("Add Assembly", self.add_assembly), button("Edit Assembly", self.edit_assembly),
            button("Duplicate", self.duplicate_assembly), button("Delete Assembly", self.delete_assembly),
            button("Build Sheet PDF...", self.build_sheets),
        )
        layout.addWidget(flow_row(self.resume_assembly, *self.assembly_actions, self.include_cost))
        self.assemblies_table = tool_table(
            ("Tool #", 72), ("Assembly", 196), ("Machine", 123), ("Stick-out", 87), ("Cutter", 140),
            ("Holder", 128), ("Cost", 88), ("Check", 265), multiple=True,
        )
        self.assemblies_table.itemSelectionChanged.connect(self._controls)
        self.assemblies_table.cellDoubleClicked.connect(lambda *_: self.edit_assembly())
        self.assembly_search.textChanged.connect(lambda: self._render_assemblies())
        self.machine_filter.currentIndexChanged.connect(lambda: self._render_assemblies())
        layout.addWidget(self.assemblies_table, 1)
        layout.addWidget(hint(
            "* Stick-out override.  +? Some prices are missing.  Select multiple assemblies to print them together."
        ))
        self.tabs.addTab(page, "Assemblies")

    def _churn_tab(self) -> None:
        page = QWidget()
        layout = PageLayout(page)
        self.resume_profile = button("Resume Draft", lambda: self._profile_editor(resume=True))
        self.profile_actions = (
            button("New Profile", self.add_profile), button("Edit Profile", self.edit_profile),
            button("Duplicate", self.duplicate_profile), button("Delete Profile", self.delete_profile),
        )
        layout.addWidget(flow_row(self.resume_profile, *self.profile_actions))
        layout.addWidget(hint("Reusable wear estimates by operation type. Changes do not reprice saved Part Builder copies."))
        self.churn_table = tool_table(
            ("Profile", 241), ("Operation", 120), ("Consumables", 115), ("Fusion total (min)", 144),
            ("Assigned", 101), ("Unassigned", 107),
        )
        self.churn_table.itemSelectionChanged.connect(self._controls)
        self.churn_table.cellDoubleClicked.connect(lambda *_: self.edit_profile())
        layout.addWidget(self.churn_table, 1)
        self.tabs.addTab(page, "Tooling Churn")

    @property
    def busy(self) -> bool:
        return super().busy or (self.dialog is not None and self.dialog.busy)

    def _controls(self) -> None:
        ready = self.store is not None and not self.busy
        self.refresh_button.setEnabled(ready)
        self.tabs.setEnabled(ready and self.loaded)
        locked = ToolItemDialog.session_key in self.drafts
        self.manage_types_button.setEnabled(ready and self.loaded and not locked)
        self.import_button.setEnabled(
            ready and self.loaded and not locked and AssemblyDialog.session_key not in self.drafts,
        )
        selected = bool(self.catalog_tab.selected_id)
        assemblies = len(selected_ids(self.assemblies_table))
        profile = bool(selected_id(self.churn_table))
        for key, resume, actions, one in (
            (ToolItemDialog.session_key, self.resume_item, self.catalog_actions[:4], selected),
            (AssemblyDialog.session_key, self.resume_assembly, self.assembly_actions[:4], assemblies == 1),
            (ChurnProfileDialog.session_key, self.resume_profile, self.profile_actions, profile),
        ):
            resume.setVisible(key in self.drafts)
            for index, action in enumerate(actions):
                action.setEnabled(key not in self.drafts and (index == 0 or one))
        self.catalog_actions[-1].setEnabled(selected)
        self.assembly_actions[-1].setEnabled(assemblies > 0)

    def _start(self, action: Callable, finished: Callable, *, failure_prefix: str = "") -> None:
        if self.client is None or self.busy:
            return
        client = self.client

        def run():
            with api_context(client):
                return action()

        def release() -> None:
            self._controls()

        def done(result) -> None:
            release()
            finished(result)

        def failed(error: Exception) -> None:
            release()
            self.status.setText(f"{failure_prefix}{error}")

        self.launch(run, done, failed)
        self.status.setText("Working...")
        self._controls()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self.loaded and not self.busy:
            self.machine_filter.refresh()

    def refresh(self, message: str = "", *, select: str = "") -> None:
        store = self.store
        if not store:
            self.status.setText("Connect to a workspace to load Tooling Library.")
            return
        if self.busy:
            return
        # A write may already have succeeded. Don't edit stale data if the reload fails.
        self.loaded = False

        def loaded(result) -> None:
            (self.items, self.assemblies, self.usage, machines, self.custom_types, self.series, self.profiles) = result
            self.loaded = True
            self.catalog_tab.load(self.items, self.usage, self.custom_types)
            self.machine_filter.set_records(machines)
            self._render_profiles()
            if select in self.items:
                self.catalog_tab.select(select)
            elif select and any(a.entity_id == select for a in self.assemblies):
                self.show_assembly(select)
            elif select:
                self._render_profiles(select)
            self.status.setText(message or (
                f"Catalog: {len(self.items)}    Assemblies: {len(self.assemblies)}    "
                f"Churn profiles: {len(self.profiles)}"
            ))
            self._controls()

        self._start(
            lambda: (
                store.items(), store.assemblies(), store.usage(), store.machine_records(),
                store.custom_types(), store.stored_series(), store.profiles(),
            ), loaded, failure_prefix=f"{message} Reload failed. Select Refresh to retry: ".lstrip(),
        )

    def _machine_names(self, records: list[Machine]) -> None:
        self.machine_records = records
        names = {machine.entity_id: machine.name for machine in records}
        for assembly in self.assemblies:
            if assembly.machine_id in names:
                assembly.machine = names[assembly.machine_id]
        self._render_assemblies()

    def _render_assemblies(self) -> None:
        machine = self.machine_filter.currentData()
        query = self.assembly_search.text()
        rows = []
        for assembly in self.assemblies:
            if machine and machine != assembly.machine_id:
                continue
            if not matches_assembly(assembly, self.items, query):
                continue
            cost, complete = assembly.cost(self.items)
            roles = [
                ", ".join(self.items[c.item_id].label() for c in assembly.components
                          if c.role == role and c.item_id in self.items)
                for role in ("Cutter", "Holder")
            ]
            rows.append((assembly.entity_id, (
                f"T{assembly.tool_number}" if assembly.tool_number else "", assembly.name, assembly.machine,
                stick_text(assembly), *roles, format_money(cost) + ("" if complete else " +?"),
                "; ".join(assembly.problems(self.items)) or "OK",
            )))
        fill_table(self.assemblies_table, rows)
        self._controls()

    def _render_profiles(self, select: str = "") -> None:
        rows = []
        for profile in self.profiles:
            percent = profile.assigned_percent()
            rows.append((profile.entity_id, (
                profile.name, profile.op_type, len(profile.lines), profile.fusion_total_minutes, f"{percent:.2f}%",
                f"{max(0, 100 - percent):.2f}%",
            )))
        fill_table(self.churn_table, rows, [select] if select else None)
        self._controls()

    def _open(self, dialog: ToolDialog, finished: Callable[[int], None]) -> None:
        self.dialog = dialog

        def closed(result: int) -> None:
            self.dialog = None
            finished(result)
            dialog.deleteLater()

        dialog.finished.connect(closed)
        dialog.open()

    def _edit(self, editor: ToolEditor, save: Callable, *, resume: bool, duplicate: bool) -> None:
        key = editor.session_key
        editor.save_action = save
        if resume:
            editor.session_restore(self.drafts.pop(key))
            editor.setWindowTitle("Resume Draft - " + editor.windowTitle())
        elif duplicate:
            editor.initial = {}
            editor.setWindowTitle("Duplicate - " + editor.windowTitle())

        def closed(result: int) -> None:
            if result == QDialog.DialogCode.Accepted:
                self.refresh("Saved.", select=editor.saved_id)
            elif result == ToolEditor.KEEP:
                self.drafts[key] = editor.session_draft()
                self.status.setText("Draft kept for this session. Use Resume Draft on its tab to continue.")
            elif resume:
                self.status.setText("Draft discarded.")
            if editor.target_item:
                self.show_item(editor.target_item)
            self._controls()

        self._open(editor, closed)

    def session_draft(self) -> dict:
        drafts = deepcopy(self.drafts)
        if isinstance(self.dialog, ToolEditor) and self.dialog.has_unsaved_changes():
            drafts[self.dialog.session_key] = self.dialog.session_draft()
        return drafts

    def has_unsaved_changes(self) -> bool:
        return bool(self.session_draft())

    def session_title(self) -> str:
        return "Tooling Library drafts"

    def session_restore(self, drafts: dict) -> None:
        if self.busy or self.dialog:
            raise RuntimeError("Close the current Tooling Library dialog before restoring drafts.")
        self.drafts = deepcopy(drafts)
        self._controls()
        self.status.setText("Restored Tooling drafts. Use Resume Draft on each tab to review them.")

    def confirm_close(self) -> bool:
        return not self.busy and (not self.session_draft() or confirm_discard(self, "Tooling Library"))

    def _item_editor(self, item: ToolItem | None = None, *, resume: bool = False, duplicate: bool = False) -> None:
        if not self.store or self.busy or self.dialog or (not resume and ToolItemDialog.session_key in self.drafts):
            return
        editor = ToolItemDialog(
            self, item=item, items=self.items, custom_types=self.custom_types, series=self.series,
            supplier_store=self.supplier_store,
        )
        self._edit(editor, self.store.save_item, resume=resume, duplicate=duplicate)

    def add_item(self) -> None:
        self._item_editor()

    def edit_item(self) -> None:
        item = self.items.get(self.catalog_tab.selected_id)
        if item:
            self._item_editor(item)

    def duplicate_item(self) -> None:
        item = self.items.get(self.catalog_tab.selected_id)
        if item:
            self._item_editor(item.duplicate(), duplicate=True)

    def delete_item(self) -> None:
        store = self.store
        item = self.items.get(self.catalog_tab.selected_id)
        if not store or self.busy or not item:
            return
        if self.assemblies_using(item.entity_id):
            self.where_used(item.entity_id, blocked=True)
        elif confirm(self, "Delete Tool Catalog Item", f"Delete {item.label()}?"):
            self._start(lambda: store.delete_item(item.entity_id), lambda _: self.refresh("Catalog item deleted."))

    def show_item(self, key: str) -> None:
        if key not in self.items:
            self.status.setText("That component is no longer in the catalog. Refresh and retry.")
            return
        self.tabs.setCurrentWidget(self.catalog_tab)
        self.catalog_tab.select(key)

    def assemblies_using(self, item_id: str) -> list[ToolAssembly]:
        return [assembly for assembly in self.assemblies if any(c.item_id == item_id for c in assembly.components)]

    def _catalog_menu(self, position) -> None:
        row = self.catalog.itemAt(position)
        if not row or not row.data(0, ID):
            return
        self.catalog.setCurrentItem(row)
        item = self.items[row.data(0, ID)]
        menu = QMenu(self)
        assemblies = self.assemblies_using(item.entity_id)
        if assemblies:
            used = menu.addMenu(f"Used In ({len(assemblies)})")
            for assembly in assemblies:
                label = assembly.label() + (f"  ({assembly.machine})" if assembly.machine else "")
                used.addAction(label).triggered.connect(lambda _, key=assembly.entity_id: self.show_assembly(key))
            menu.addAction("Where Used...").triggered.connect(lambda: self.where_used(item.entity_id))
        else:
            menu.addAction("Not used in any assembly").setEnabled(False)
        if item.product_link:
            menu.addAction("Open Product Link").triggered.connect(lambda: open_product(item.product_link, self.status))
        menu.exec(self.catalog.viewport().mapToGlobal(position))
        menu.deleteLater()

    def where_used(self, item_id: str | None = None, *, blocked: bool = False) -> None:
        item_id = item_id or self.catalog_tab.selected_id
        item = self.items.get(item_id)
        if item is None:
            self.status.setText("Select a catalog item to see where it is used.")
            return
        assemblies = self.assemblies_using(item_id)
        if not assemblies:
            self.status.setText(f"{item.label()} is not used in any tool assembly.")
            return
        count = len(assemblies)
        usage = f"{count} tool assembl{'y' if count == 1 else 'ies'}"
        message = (
            f"{item.label()} can't be deleted because it is used in {usage}. Remove it from the assemblies, "
            "or mark it Discontinued instead."
            if blocked else f"{item.label()} is used in {usage}."
        )
        dialog = WhereUsedDialog(self, message, assemblies, item_id)
        if dialog.exec() and dialog.selected_id:
            self.show_assembly(dialog.selected_id)
        dialog.deleteLater()

    def show_assembly(self, entity_id: str) -> None:
        table = self.assemblies_table
        for attempt in range(2):
            for index in range(table.rowCount()):
                if table.item(index, 0).data(ID) == entity_id:
                    self.tabs.setCurrentWidget(table.parentWidget())
                    table.selectRow(index)
                    table.scrollToItem(table.item(index, 0))
                    return
            if not attempt:
                self.assembly_search.clear()
                self.machine_filter.setCurrentIndex(0)
        self.status.setText("That assembly is no longer in the workspace list. Refresh and retry.")

    def _assembly_editor(
        self, assembly: ToolAssembly | None = None, *, resume: bool = False, duplicate: bool = False,
    ) -> None:
        if not self.store or self.busy or self.dialog or (not resume and AssemblyDialog.session_key in self.drafts):
            return
        editor = AssemblyDialog(
            self, items=self.items, machines=self.machine_records, store=self.store, custom_types=self.custom_types,
            assembly=assembly, include_cost=self.include_cost.isChecked(), print_sheet=self._print_assembly,
            initial_machine=self.machine_filter.currentText() if self.machine_filter.currentData() else "",
        )
        self._edit(editor, self.store.save_assembly, resume=resume, duplicate=duplicate)

    def add_assembly(self) -> None:
        self._assembly_editor()

    def _selected_assembly(self) -> ToolAssembly | None:
        key = selected_id(self.assemblies_table)
        return next((a for a in self.assemblies if a.entity_id == key), None)

    def edit_assembly(self) -> None:
        assembly = self._selected_assembly()
        if assembly:
            self._assembly_editor(assembly)

    def duplicate_assembly(self) -> None:
        assembly = self._selected_assembly()
        if assembly:
            self._assembly_editor(assembly.duplicate(), duplicate=True)

    def delete_assembly(self) -> None:
        store = self.store
        assembly = self._selected_assembly()
        if store and not self.busy and assembly and confirm(self, "Delete Tool Assembly", f"Delete {assembly.label()}?"):
            self._start(lambda: store.delete_assembly(assembly.entity_id), lambda _: self.refresh("Assembly deleted."))

    def assemblies_to_print(self, current: ToolAssembly | None = None) -> list[ToolAssembly]:
        keys = selected_ids(self.assemblies_table)
        by_id = {assembly.entity_id: assembly for assembly in self.assemblies}
        if current:
            if current.entity_id not in keys:
                return [current]
            by_id[current.entity_id] = current
        return [by_id[key] for key in keys if key in by_id]

    def build_sheets(self) -> None:
        self._print_assembly(None, self.include_cost.isChecked())

    def _print_assembly(self, current: ToolAssembly | None, include_cost: bool) -> None:
        if self.client is None or self.busy:
            return
        parent = self.dialog or self
        assemblies = self.assemblies_to_print(current)
        if not assemblies:
            QMessageBox.information(parent, "Tool Build Sheet", "Select one or more tool assemblies to print.")
            return
        display_name = assemblies[0].label() if len(assemblies) == 1 else f"{len(assemblies)} assemblies"
        safe_name = re.sub(r'[<>:"/\\|?*]+', "-", display_name).strip()
        try:
            with api_context(self.client):
                destination = generated_destination(
                    parent, "Tool Build Sheet",
                    lambda root: ensure_folder(root, f"{PRODUCTION_FOLDER}/TOOL BUILD SHEETS"),
                    f"Tool Build Sheet {safe_name}.pdf", extension=".pdf", filter="PDF files (*.pdf)",
                )
        except (OSError, RuntimeError, ValueError) as error:
            (self.dialog.error if self.dialog else self.status).setText(str(error))
            return
        if destination is None:
            return
        target, managed = destination
        if not confirm_generated_replacement(parent, "Replace Tool Build Sheet", [target]):
            return
        selected_items = dict(self.items)
        start = self.dialog.run if self.dialog else self._start
        start(
            lambda: write_build_sheets(assemblies, selected_items, target, include_cost=include_cost),
            lambda path: self._build_sheets_done(path, managed),
        )

    def _build_sheets_done(self, path: Path, managed: bool) -> None:
        erp_message = (
            "ERP copy saved under Production / Tool Build Sheets." if managed
            else f"Saved at the chosen location (not an ERP copy):\n{path}"
        )
        copies = complete_generated_files(
            self.dialog or self, "Tool Build Sheet Generated", [path], downloads_subfolder="Open ERP - Tool Build Sheets",
            erp_message=erp_message, open_output=True,
        )
        scope = "ERP-managed workspace" if managed else "local-only; not an ERP copy"
        self.status.setText(f"Tool build sheet generated ({scope}): {path}" if copies else
                            f"Saved {path}, but the Downloads copy failed.")

    def _profile_editor(
        self, profile: ChurnProfile | None = None, *, resume: bool = False, duplicate: bool = False,
    ) -> None:
        if not self.store or self.busy or self.dialog or (not resume and ChurnProfileDialog.session_key in self.drafts):
            return
        editor = ChurnProfileDialog(
            self, profile=profile, items=self.items, custom_types=self.custom_types, store=self.store,
        )
        self._edit(editor, self.store.save_profile, resume=resume, duplicate=duplicate)

    def add_profile(self) -> None:
        self._profile_editor()

    def _selected_profile(self) -> ChurnProfile | None:
        key = selected_id(self.churn_table)
        return next((p for p in self.profiles if p.entity_id == key), None)

    def edit_profile(self) -> None:
        profile = self._selected_profile()
        if profile:
            self._profile_editor(profile)

    def duplicate_profile(self) -> None:
        profile = self._selected_profile()
        if profile:
            self._profile_editor(profile.duplicate(), duplicate=True)

    def delete_profile(self) -> None:
        store = self.store
        profile = self._selected_profile()
        if store and not self.busy and profile and confirm(
            self, "Delete Tooling Churn Profile", f"Delete {profile.name}? Saved Part Builder copies will be kept.",
        ):
            self._start(lambda: store.delete_profile(profile.entity_id), lambda _: self.refresh("Profile deleted."))

    def manage_types_and_series(self) -> None:
        if self.store and not self.busy and self.manage_types_button.isEnabled():
            dialog = ManageTypesDialog(self, self.store)
            self._open(dialog, lambda _: self.refresh("Types and series updated.") if dialog.changed else None)

    def import_fusion(self) -> None:
        store = self.store
        if not store or self.busy or not self.import_button.isEnabled():
            return
        path, _filter = QFileDialog.getOpenFileName(
            self, "Fusion Tool Library", "", "Fusion libraries (*.tools *.json);;All files (*.*)",
        )
        if not path:
            return
        source = Path(path)

        def preview(tools: list[FusionTool]) -> None:
            self.status.setText("Review the Fusion import preview before applying changes.")
            dialog = FusionImportDialog(self, store, tools, machine_from_filename(source), self.machine_records)
            dialog.setWindowTitle(f"Fusion Import Preview - {source.name}")

            def finished(_result: int) -> None:
                if dialog.imported is not None:
                    self.refresh(f"Imported for {dialog.previewed}. {dialog.imported.summary()}")
                else:
                    self.status.setText("Import cancelled. No changes made.")

            self._open(dialog, finished)

        self._start(lambda: read_library(source), preview)
