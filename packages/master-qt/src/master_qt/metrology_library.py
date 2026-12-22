"""Qt Metrology Library page backed exclusively by the connected workspace API."""

from __future__ import annotations

from datetime import date
from pathlib import Path
import re
from uuid import UUID

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QPushButton, QTableWidget, QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient, RemoteMetrologyStore
from inspection_tools.models import CalibrationEvent, InspectionTool
from master_front_end.access import ADMIN_PERMISSION, Access
from qms_common.document_store import current_document_root, to_absolute
from qms_common.documents import open_file
from qms_common.record_search import ranked_search

from .date_field import DateField
from .editing import ValidatedDialog, registry_combo, registry_search
from .flow_layout import flow_row, labelled
from .formatting import parse_number
from .requests import RequestOwner, api_context
from .widgets import hint


_TOOL_FIELDS = (
    ("name", "Name"), ("category", "Category"), ("manufacturer", "Manufacturer"),
    ("model", "Model"), ("serial_number", "Serial Number"), ("asset_tag", "Asset Tag"),
    ("calibration_interval_days", "Calibration Interval (days)"),
    ("last_calibrated_on", "Last Calibrated"),
    ("next_calibration_due_on", "Next Due"),
    ("range_min", "Range Min"), ("range_max", "Range Max"), ("range_unit", "Range Unit"),
)


def build_tool_values(fields: dict[str, str]) -> dict[str, object]:
    name = fields["name"].strip()
    category = fields["category"].strip()
    if not name or not category:
        raise ValueError("Name and category are required.")

    interval_text = fields["calibration_interval_days"].strip()
    interval = None
    if interval_text:
        try:
            interval = int(interval_text)
        except ValueError as error:
            raise ValueError("Calibration interval must be a whole number of days.") from error
        if interval <= 0:
            raise ValueError("Calibration interval must be greater than zero.")

    dates: dict[str, date | None] = {}
    for field in ("last_calibrated_on", "next_calibration_due_on"):
        value = fields[field].strip()
        try:
            dates[field] = date.fromisoformat(value) if value else None
        except ValueError as error:
            raise ValueError(f"{field.replace('_', ' ').title()} must use YYYY-MM-DD format.") from error

    def range_value(key: str, label: str) -> float | None:
        return parse_number(fields[key], label, blank=None)

    minimum = range_value("range_min", "Range Min")
    maximum = range_value("range_max", "Range Max")
    if (minimum is None) != (maximum is None):
        raise ValueError("Provide both a Range Min and Range Max, or leave both blank.")
    if minimum is not None and maximum is not None and minimum > maximum:
        raise ValueError("Range Min must be less than or equal to Range Max.")
    unit = fields["range_unit"].strip() or None
    if minimum is not None and unit not in ("mm", "in"):
        raise ValueError("Select a Range Unit (mm or in) when providing a size range.")
    if minimum is None:
        unit = None
    return {
        "name": name, "category": category,
        "manufacturer": fields["manufacturer"].strip() or None,
        "model": fields["model"].strip() or None,
        "serial_number": fields["serial_number"].strip() or None,
        "asset_tag": fields["asset_tag"].strip() or None,
        "description": fields["description"].strip() or None,
        "calibration_interval_days": interval,
        **dates, "status": fields["status"],
        "range_min": minimum, "range_max": maximum, "range_unit": unit,
    }


def format_range(range_min: float | None, range_max: float | None, range_unit: str | None) -> str:
    if range_min is None or range_max is None:
        return ""
    return f"{range_min:g}-{range_max:g} {range_unit or ''}".strip()


def _tool_columns(tool: InspectionTool) -> tuple[str, ...]:
    return (
        tool.name, tool.category, format_range(tool.range_min, tool.range_max, tool.range_unit),
        tool.serial_number or "", tool.asset_tag or "",
        tool.next_calibration_due_on.isoformat() if tool.next_calibration_due_on else "", tool.status,
    )


def _tool_fields(tool: InspectionTool | None = None) -> dict[str, str]:
    values = {}
    for key, _label in _TOOL_FIELDS:
        value = getattr(tool, key, "") if tool else ""
        values[key] = value.isoformat() if isinstance(value, date) else "" if value is None else str(value)
    values["description"] = tool.description or "" if tool else ""
    values["status"] = tool.status if tool else "serviceable"
    return values


class ToolDialog(ValidatedDialog):
    def __init__(
        self, parent: QWidget, *, tool: InspectionTool | None = None,
        categories: list[str] | None = None, preview_tag: str = "",
    ) -> None:
        super().__init__(parent, "Edit Inspection Tool" if tool else "Add Inspection Tool")
        self.setModal(True)
        self.fields: dict[str, QLineEdit] = {}
        self.status = QComboBox()
        self.status.addItems(("serviceable", "maintenance", "retired"))
        self.category = QComboBox()
        self.category.setEditable(True)
        self.category.addItems(categories or [])
        form = QFormLayout(self)
        initial = _tool_fields(tool)
        for key, label in _TOOL_FIELDS:
            if key == "category":
                self.category.setCurrentText(initial[key])
                form.addRow(label, self.category)
            elif key == "asset_tag" and tool is not None:
                field = (
                    DateField(initial[key], parent=self)
                    if key in ("last_calibrated_on", "next_calibration_due_on")
                    else QLineEdit(initial[key])
                )
                field.setReadOnly(True)
                self.fields[key] = field
                form.addRow(label, field)
            elif key == "range_unit":
                field = QComboBox()
                field.addItems(("", "mm", "in"))
                field.setCurrentText(initial[key])
                self.fields[key] = field  # type: ignore[assignment]
                form.addRow(label, field)
            else:
                field = QLineEdit(initial[key])
                if key == "asset_tag" and preview_tag:
                    field.setText(preview_tag)
                    field.setReadOnly(True)
                self.fields[key] = field
                form.addRow(label, field)
        description = QTextEdit(initial["description"])
        description.setFixedHeight(64)
        self.description = description
        self.status.setCurrentText(initial["status"])
        form.addRow("Status", self.status)
        form.addRow("Description", description)
        form.addRow(self.error)
        buttons = QHBoxLayout()
        save = QPushButton("Save Tool")
        save.clicked.connect(self.accept)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        buttons.addStretch(1)
        buttons.addWidget(save)
        buttons.addWidget(cancel)
        form.addRow(buttons)
        self.tool = tool

    def value(self) -> dict[str, object]:
        fields = {}
        for key, _label in _TOOL_FIELDS:
            if key == "category":
                fields[key] = self.category.currentText()
            elif key == "range_unit":
                fields[key] = self.fields[key].currentText()  # type: ignore[attr-defined]
            else:
                fields[key] = self.fields[key].text()
        fields["description"] = self.description.toPlainText()
        fields["status"] = self.status.currentText()
        return build_tool_values(fields)


class CalibrationDialog(ValidatedDialog):
    def __init__(self, parent: QWidget, tool: InspectionTool) -> None:
        super().__init__(parent, "Record Calibration")
        self.tool = tool
        due = ""
        if tool.calibration_interval_days:
            due = date.fromordinal(date.today().toordinal() + tool.calibration_interval_days).isoformat()
        self.fields = {
            "performed_on": DateField(date.today().isoformat(), clearable=False, parent=self),
            "next_due_on": DateField(due, parent=self),
            "performed_by": QLineEdit(),
            "certificate_number": QLineEdit(),
            "offset_notes": QLineEdit(),
        }
        self._due_edited = False
        self.fields["performed_on"].textChanged.connect(self._suggest_due)
        self.fields["next_due_on"].textEdited.connect(lambda _text: setattr(self, "_due_edited", True))
        self.notes = QTextEdit()
        self.notes.setFixedHeight(64)
        self.pdf_path = ""
        self.pdf = QLabel("No PDF selected")
        form = QFormLayout(self)
        for key, label in (
            ("performed_on", "Performed On"), ("next_due_on", "Next Due"),
            ("performed_by", "Performed By"), ("certificate_number", "Certificate #"),
            ("offset_notes", "Offset / Deviation"),
        ):
            form.addRow(label, self.fields[key])
        choose = QPushButton("Choose Calibration PDF...")
        choose.clicked.connect(self.choose_pdf)
        form.addRow(choose, self.pdf)
        form.addRow("Notes", self.notes)
        form.addRow(self.error)
        buttons = QHBoxLayout()
        save = QPushButton("Record Calibration")
        save.clicked.connect(self.accept)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        buttons.addStretch(1)
        buttons.addWidget(save)
        buttons.addWidget(cancel)
        form.addRow(buttons)

    def _suggest_due(self, value: str) -> None:
        if self._due_edited or not self.tool.calibration_interval_days:
            return
        try:
            performed = date.fromisoformat(value.strip())
        except ValueError:
            return
        self.fields["next_due_on"].setText(
            date.fromordinal(performed.toordinal() + self.tool.calibration_interval_days).isoformat()
        )

    def choose_pdf(self) -> None:
        chosen, _filter = QFileDialog.getOpenFileName(self, "Calibration Certificate", "", "PDF files (*.pdf)")
        if chosen:
            self.pdf_path = chosen
            self.pdf.setText(Path(chosen).name)

    def value(self) -> dict[str, object]:
        try:
            performed = date.fromisoformat(self.fields["performed_on"].text().strip())
            due_text = self.fields["next_due_on"].text().strip()
            due = date.fromisoformat(due_text) if due_text else None
        except ValueError as error:
            raise ValueError("Calibration dates must use YYYY-MM-DD format.") from error
        if due is not None and due < performed:
            raise ValueError("Next Due cannot be before Performed On.")
        return {
            "performed_on": performed, "next_due_on": due,
            "performed_by": self.fields["performed_by"].text().strip() or None,
            "certificate_number": self.fields["certificate_number"].text().strip() or None,
            "offset_notes": self.fields["offset_notes"].text().strip() or None,
            "notes": self.notes.toPlainText().strip() or None,
        }


class MetrologyLibraryPage(RequestOwner, QWidget):
    """Workspace-backed instrument inventory, calibration history and tag settings."""

    def __init__(self, client: ApiClient | None = None, *, access: Access | None = None) -> None:
        super().__init__()
        self.client = client
        self.access = access
        self.store = RemoteMetrologyStore(client) if client is not None else None
        self.tools: dict[str, InspectionTool] = {}
        self.categories: list[str] = []
        self.events: dict[str, CalibrationEvent] = {}
        self.selected_id = ""
        self.message = QLabel("Connect to a workspace to load Metrology inventory.")
        self.message.setWordWrap(True)
        layout = QVBoxLayout(self)
        title = QLabel("Metrology Library")
        title.setStyleSheet("font-size: 18px; font-weight: bold")
        layout.addWidget(title)
        self.search = registry_search("Search all tool fields")
        self.category_filter = registry_combo("Filter by category", 24)
        self._update_categories()
        layout.addWidget(flow_row(
            labelled(QLabel("Search"), self.search), labelled(QLabel("Category"), self.category_filter),
        ))
        self.search.textChanged.connect(self._populate)
        self.category_filter.currentIndexChanged.connect(self._populate)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        self.add_button = QPushButton("Add Tool")
        self.add_button.clicked.connect(self.add_tool)
        self.edit_button = QPushButton("Edit Tool")
        self.edit_button.clicked.connect(self.edit_selected)
        self.history_button = QPushButton("Calibration History")
        self.history_button.clicked.connect(self.show_history)
        self.calibration_button = QPushButton("Record Calibration...")
        self.calibration_button.clicked.connect(self.record_calibration)
        self.tag_settings_button = QPushButton("Asset Tag Settings...")
        self.tag_settings_button.clicked.connect(self.edit_tag_settings)
        self.tag_settings_button.setEnabled(
            client is not None and access is not None and access.allows(ADMIN_PERMISSION)
        )
        layout.addWidget(flow_row(
            self.refresh_button, self.add_button, self.edit_button, self.history_button,
            self.calibration_button, self.tag_settings_button,
        ))
        self.tag_find = QLineEdit()
        self.tag_find.setPlaceholderText("Find by Asset Tag")
        self.tag_find.returnPressed.connect(self.find_tag)
        actions2 = QHBoxLayout()
        actions2.addWidget(QLabel("Find by Asset Tag"))
        actions2.addWidget(self.tag_find)
        self.find_button = QPushButton("Find")
        self.find_button.clicked.connect(self.find_tag)
        actions2.addWidget(self.find_button)
        layout.addLayout(actions2)
        self.match_hint = hint()
        self.match_hint.hide()
        layout.addWidget(self.match_hint)
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(
            ["Name", "Category", "Range", "Serial Number", "Asset Tag", "Calibration Due", "Status"]
        )
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.table.cellDoubleClicked.connect(lambda _r, _c: self.edit_selected())
        layout.addWidget(self.table, 1)
        self.detail = QLabel("")
        self.detail.setWordWrap(True)
        layout.addWidget(self.detail)
        layout.addWidget(self.message)
        self._set_connected(client is not None)
        if client is not None:
            self.refresh()

    def _set_connected(self, connected: bool) -> None:
        for control in (
            self.search, self.category_filter, self.refresh_button, self.add_button,
            self.find_button, self.tag_find,
        ):
            control.setEnabled(connected)
        self._selection_changed()

    def _start(self, action, finished) -> None:
        if self.client is None or self.busy:
            return
        client = self.client
        def run():
            with api_context(client):
                return action()
        def done(result):
            finished(result)
        def failed(error):
            self.message.setText(str(error))
        self.launch(run, done, failed, freeze=True)
        self.message.setText("Working...")

    def refresh(self) -> None:
        if self.store is None:
            self.message.setText("Connect to a workspace to load Metrology inventory.")
            return
        store = self.store
        self._start(
            lambda: (store.list_tools(), store.load_lookup_lists()),
            self._loaded,
        )

    def _loaded(self, result) -> None:
        tools, lookups = result
        self.tools = {str(tool.id): tool for tool in tools}
        self.categories = lookups["categories"]
        self._update_categories()
        self._populate()
        self.message.setText(f"{len(tools)} tool{'s' if len(tools) != 1 else ''} loaded.")

    def _update_categories(self) -> None:
        selected = self.category_filter.currentData()
        names = {tool.category.casefold(): tool.category for tool in self.tools.values()}
        names.update((name.casefold(), name) for name in self.categories)
        with QSignalBlocker(self.category_filter):
            self.category_filter.clear()
            self.category_filter.addItem("All categories", "")
            for key, name in sorted(names.items()):
                self.category_filter.addItem(name, key)
            self.category_filter.setCurrentIndex(max(0, self.category_filter.findData(selected)))

    def _populate(self, *, reveal: str = "") -> None:
        category = self.category_filter.currentData()
        tools, suggested = ranked_search(
            (tool for tool in self.tools.values() if not category or tool.category.casefold() == category),
            self.search.text(),
            lambda tool: (*_tool_columns(tool), tool.manufacturer, tool.model, tool.description),
        )
        # An exact asset-tag lookup must never open a different, still-visible tool.
        if reveal and not any(str(tool.id) == reveal for tool in tools):
            with QSignalBlocker(self.search), QSignalBlocker(self.category_filter):
                self.search.clear()
                self.category_filter.setCurrentIndex(0)
            tools, suggested = list(self.tools.values()), False
        message = "No direct matches. Showing close suggestions only." if suggested else ""
        if not tools and self.tools:
            message = "No tools match these filters."
        self.match_hint.setText(message)
        self.match_hint.setVisible(bool(message))
        selected = reveal or self.selected_id
        with QSignalBlocker(self.table):
            self.table.setRowCount(0)
            self.table.setRowCount(len(tools))
            for row, tool in enumerate(tools):
                for column, value in enumerate(_tool_columns(tool)):
                    item = QTableWidgetItem(value)
                    if column == 0:
                        item.setData(Qt.ItemDataRole.UserRole, str(tool.id))
                    self.table.setItem(row, column, item)
                if str(tool.id) == selected:
                    self.table.selectRow(row)
        self._selection_changed()

    def _selection_changed(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        self.selected_id = rows[0].data(Qt.ItemDataRole.UserRole) if rows else ""
        tool = self.tools.get(self.selected_id)
        self.edit_button.setEnabled(tool is not None and not self.busy)
        self.history_button.setEnabled(tool is not None and not self.busy)
        self.calibration_button.setEnabled(tool is not None and not self.busy)
        self.detail.setText(
            f"{tool.name} — {tool.description or 'No description'}" if tool else "Select a tool."
        )

    def add_tool(self) -> None:
        if self.store is None or self.busy:
            return
        dialog = ToolDialog(self, categories=self.categories)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        values = dialog.result
        self._start(lambda: self.store.add_tool(values), lambda _tool: self.refresh())

    def edit_selected(self) -> None:
        tool = self.tools.get(self.selected_id)
        if self.store is None or tool is None or self.busy:
            return
        dialog = ToolDialog(self, tool=tool, categories=self.categories)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        values = dialog.result
        self._start(
            lambda: self.store.update_tool(tool.id, values, expected_updated_at=tool.updated_at),
            lambda _saved: self.refresh(),
        )

    def find_tag(self) -> None:
        if self.store is None or self.busy or not self.tag_find.text().strip():
            return
        store, tag = self.store, self.tag_find.text().strip()
        self._start(lambda: store.find_tool_by_asset_tag(tag), self._found_tag)

    def _found_tag(self, tool: InspectionTool | None) -> None:
        if tool is None:
            self.message.setText("No tool found with that Asset Tag.")
            return
        self.tools[str(tool.id)] = tool
        self._update_categories()
        self._populate(reveal=str(tool.id))
        self.table.scrollToItem(self.table.currentItem())
        self.tag_find.clear()
        self.message.setText(f"Found {tool.name}.")
        self.edit_selected()

    def show_history(self) -> None:
        if self.store is None or not self.selected_id or self.busy:
            return
        store, tool_id = self.store, UUID(self.selected_id)
        self._start(lambda: store.list_calibration_events(tool_id), self._show_history)

    def _show_history(self, events: list[CalibrationEvent]) -> None:
        self.events = {str(event.id): event for event in events}
        dialog = QDialog(self)
        dialog.setWindowTitle("Calibration / Qualification History")
        dialog.resize(780, 330)
        layout = QVBoxLayout(dialog)
        table = QTableWidget(len(events), 6)
        table.setHorizontalHeaderLabels(
            ["Performed", "Next Due", "Performed By", "Certificate #", "Offset / Deviation", "PDF"]
        )
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.horizontalHeader().setStretchLastSection(True)
        for row, event in enumerate(events):
            values = (
                event.performed_on.isoformat(), event.next_due_on.isoformat() if event.next_due_on else "",
                event.performed_by or "", event.certificate_number or "", event.offset_notes or "",
                "Attached" if event.certificate_path else "",
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                if column == 0:
                    item.setData(Qt.ItemDataRole.UserRole, str(event.id))
                table.setItem(row, column, item)
        layout.addWidget(table)
        controls = QHBoxLayout()
        attach = QPushButton("Attach PDF...")
        view = QPushButton("View PDF")
        close = QPushButton("Close")
        controls.addWidget(attach)
        controls.addWidget(view)
        controls.addStretch(1)
        controls.addWidget(close)
        layout.addLayout(controls)
        def chosen_event() -> CalibrationEvent | None:
            row = table.currentRow()
            return events[row] if 0 <= row < len(events) else None
        def attach_pdf() -> None:
            event = chosen_event()
            if event is None:
                QMessageBox.information(dialog, "Calibration Certificate", "Select a calibration event first.")
                return
            source, _filter = QFileDialog.getOpenFileName(dialog, "Attach Calibration Certificate", "", "PDF files (*.pdf)")
            if source:
                self._start(
                    lambda: self.store.attach_calibration_certificate(event.id, source),
                    lambda _updated: (dialog.accept(), self.show_history()),
                )
                dialog.accept()
        def view_pdf() -> None:
            event = chosen_event()
            if event is None or not event.certificate_path:
                QMessageBox.information(dialog, "Calibration Certificate", "Select an event with an attached PDF.")
                return
            try:
                with api_context(self.client):
                    path = to_absolute(current_document_root(), event.certificate_path)
                    if not path.is_file():
                        raise OSError(f"Calibration certificate is missing:\n{path}")
                    open_file(path)
            except (OSError, ValueError, RuntimeError) as error:
                QMessageBox.critical(dialog, "Unable to Open Calibration Certificate", str(error))
        attach.clicked.connect(attach_pdf)
        view.clicked.connect(view_pdf)
        close.clicked.connect(dialog.accept)
        dialog.exec()

    def record_calibration(self) -> None:
        if self.store is None or not self.selected_id or self.busy:
            return
        tool = self.tools.get(self.selected_id)
        if tool is None:
            return
        dialog = CalibrationDialog(self, tool)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        values = dialog.result
        store, tool_id, source = self.store, UUID(self.selected_id), dialog.pdf_path or None
        self._start(
            lambda: store.record_calibration_event(tool_id, values, source),
            lambda _event: self.refresh(),
        )

    def edit_tag_settings(self) -> None:
        if self.store is None or self.busy or self.access is None or not self.access.allows(ADMIN_PERMISSION):
            return
        store = self.store
        self._start(
            lambda: (
                store.get_tag_settings(), store.list_type_codes(),
                {category: store.preview_asset_tag(category) for category in self.categories},
            ),
            self._tag_settings_dialog,
        )

    def _tag_settings_dialog(self, result) -> None:
        settings, codes, previews = result
        dialog = QDialog(self)
        dialog.setWindowTitle("Asset Tag Settings")
        form = QFormLayout(dialog)
        prefix = QLineEdit(settings.prefix)
        form.addRow("Current prefix", QLabel(settings.prefix))
        form.addRow("New prefix", prefix)
        form.addRow("Next sequence", QLabel(str(settings.next_sequence)))
        for entry in codes:
            field = QLineEdit(entry.code)
            preview = QLabel(f"{previews.get(entry.category, '')}  (next {entry.category} tag)")
            code_row = QHBoxLayout()
            code_row.addWidget(field)
            code_row.addWidget(preview)
            save_code = QPushButton("Save Code")
            code_row.addWidget(save_code)
            form.addRow(f"{entry.category} type code", code_row)
            save_code.clicked.connect(
                lambda _checked=False, current=entry, editor=field: self._save_type_code(
                    dialog, current, editor,
                )
            )
        self.tag_dialog_status = QLabel("")
        self.tag_dialog_status.setWordWrap(True)
        form.addRow(self.tag_dialog_status)
        buttons = QHBoxLayout()
        save = QPushButton("Save Prefix")
        retag = QPushButton("Retag Legacy Tags...")
        cancel = QPushButton("Cancel")
        buttons.addStretch(1)
        buttons.addWidget(save)
        buttons.addWidget(retag)
        buttons.addWidget(cancel)
        form.addRow(buttons)
        def save_settings() -> None:
            if self.access is None or not self.access.allows(ADMIN_PERMISSION):
                self.tag_dialog_status.setText("Administrator access is required to change Asset Tag settings.")
                return
            new_prefix = prefix.text().strip()
            self._start(
                lambda: self.store.set_prefix(new_prefix, expected=settings.prefix),
                lambda _value: (dialog.accept(), self._done("Asset Tag prefix saved.")),
            )
        def retag_legacy() -> None:
            if self.access is None or not self.access.allows(ADMIN_PERMISSION):
                self.tag_dialog_status.setText("Administrator access is required to retag legacy tags.")
                return
            expected = {
                str(tool.id): tool.asset_tag for tool in self.tools.values()
                if tool.asset_tag and re.fullmatch(r"[A-Za-z0-9]+-\d+", tool.asset_tag)
            }
            if not expected:
                self.tag_dialog_status.setText("No numbered legacy Asset Tags need retagging.")
                return
            if QMessageBox.question(
                dialog, "Retag Legacy Asset Tags",
                f"Assign the current prefix and category codes to {len(expected)} legacy tags? "
                "The old tags will remain searchable aliases.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return
            self._start(
                lambda: self.store.retag_legacy_tools(expected),
                lambda _tags: (dialog.accept(), self.refresh()),
            )
        save.clicked.connect(save_settings)
        retag.clicked.connect(retag_legacy)
        cancel.clicked.connect(dialog.reject)
        dialog.exec()

    def _save_type_code(self, dialog: QDialog, entry, field: QLineEdit) -> None:
        if self.store is None or self.access is None or not self.access.allows(ADMIN_PERMISSION):
            self.tag_dialog_status.setText("Administrator access is required to change Asset Tag settings.")
            return
        store = self.store
        self._start(
            lambda: store.set_type_code(entry.category, field.text(), expected=entry.code),
            lambda _code: (dialog.accept(), self.refresh()),
        )

    def _done(self, text: str) -> None:
        self.message.setText(text)
