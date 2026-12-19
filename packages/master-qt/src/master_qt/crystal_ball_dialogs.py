"""Crystal Ball editors and pickers for the Qt client."""

from collections.abc import Iterable
from datetime import date

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPlainTextEdit, QPushButton, QScrollArea, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from crystal_ball.projection_model import HistoryEntry, PartRecord
from erp_api.client import RemoteCrystalBallStore
from qms_common.database import DatabaseError

from .widgets import tree

HISTORY_COLUMNS = (("year", "Year", 70), ("qty", "History Qty", 100), ("revenue", "History Revenue", 120),
                   ("orders", "PO Qty", 90))
HISTORY_ERROR = "Enter a year, a whole-number quantity and an optional revenue."


def _money(value: float | None) -> str:
    return "" if value is None else f"{value:,.2f}"


class FormDialog(QDialog):
    """Labeled text fields; ``values()`` returns ``{label: text}``."""

    def __init__(self, parent: QWidget, title: str, prompt: str, fields: tuple[tuple[str, str], ...]) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.addWidget(QLabel(prompt))
        form = QFormLayout()
        self.fields: dict[str, QLineEdit] = {}
        for label, value in fields:
            field = QLineEdit(value)
            field.setAccessibleName(label)
            field.setMinimumWidth(300)
            form.addRow(label, field)
            self.fields[label] = field
        layout.addLayout(form)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        first = next(iter(self.fields.values()), None)
        if first is not None:
            first.setFocus()
            first.selectAll()

    def values(self) -> dict[str, str]:
        return {label: field.text() for label, field in self.fields.items()}


class HistoryDialog(QDialog):
    """Yearly totals stored for a part (years before PO Builder, or corrections), added to PO orders."""

    def __init__(self, parent: QWidget, part: PartRecord, store: RemoteCrystalBallStore) -> None:
        super().__init__(parent)
        self.part = part
        self.store = store
        self.setWindowTitle("Edit History")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.addWidget(QLabel(
            f"{part.customer} - {part.part_number}\n"
            "Stored yearly totals. These are ADDED to the PO Builder orders for the same year,\n"
            "so only enter quantities that aren't already on a PO."
        ))
        self.table = tree(HISTORY_COLUMNS)
        self.table.setSortingEnabled(False)
        self.table.setMinimumSize(400, 230)
        self.table.itemSelectionChanged.connect(self._load_selected)
        layout.addWidget(self.table, 1)
        editor = QHBoxLayout()
        self.year = QLineEdit(str(date.today().year - 1))
        self.quantity = QLineEdit()
        self.revenue = QLineEdit()
        for label, field, width in (("Year", self.year, 60), ("Qty", self.quantity, 80),
                                    ("Revenue $", self.revenue, 100)):
            field.setAccessibleName(label)
            field.setFixedWidth(width)
            editor.addWidget(QLabel(label))
            editor.addWidget(field)
        self.save_button = QPushButton("Save Year")
        self.save_button.setObjectName("primaryAction")
        self.save_button.clicked.connect(self.save_year)
        self.delete_button = QPushButton("Delete Year")
        self.delete_button.clicked.connect(self.delete_year)
        editor.addWidget(self.save_button)
        editor.addWidget(self.delete_button)
        editor.addStretch()
        layout.addLayout(editor)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._populate()

    def _populate(self) -> None:
        self.table.clear()
        part = self.part
        years = set(part.history) | {order.year for order in part.orders if order.year is not None}
        for year in sorted(years, reverse=True):
            entry = part.history.get(year)
            ordered = sum(order.quantity for order in part.orders_in(year))
            item = QTreeWidgetItem(self.table, [
                str(year),
                "" if entry is None else f"{entry.quantity:,}",
                "" if entry is None else _money(entry.revenue),
                f"{ordered:,}" if ordered else "",
            ])
            item.setData(0, Qt.ItemDataRole.UserRole, year)
            item.setTextAlignment(0, Qt.AlignmentFlag.AlignCenter)
            for column in (1, 2, 3):
                item.setTextAlignment(column, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

    def _load_selected(self) -> None:
        items = self.table.selectedItems()
        if not items:
            return
        year = items[0].data(0, Qt.ItemDataRole.UserRole)
        entry = self.part.history.get(year)
        self.year.setText(str(year))
        self.quantity.setText("" if entry is None else str(entry.quantity))
        self.revenue.setText("" if entry is None or entry.revenue is None else f"{entry.revenue:.2f}")

    def save_year(self) -> None:
        try:
            year = int(self.year.text().strip())
            quantity = int(self.quantity.text().replace(",", "").strip())
            revenue_text = self.revenue.text().replace(",", "").replace("$", "").strip()
            revenue = float(revenue_text) if revenue_text else None
        except ValueError:
            QMessageBox.warning(self, "Edit History", HISTORY_ERROR)
            return
        part = self.part
        try:
            self.store.set_history(part.customer, part.part_number, part.revision, year, quantity, revenue)
        except (DatabaseError, RuntimeError, OSError, ValueError) as error:
            QMessageBox.warning(self, "Edit History", str(error))
            return
        part.history[year] = HistoryEntry(year, quantity, revenue)
        self._populate()

    def delete_year(self) -> None:
        try:
            year = int(self.year.text().strip())
        except ValueError:
            return
        part = self.part
        if year not in part.history:
            return
        answer = QMessageBox.question(self, "Edit History", f"Delete the stored {year} history?")
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self.store.delete_history(part.customer, part.part_number, part.revision, year)
        except (DatabaseError, RuntimeError, OSError) as error:
            QMessageBox.warning(self, "Edit History", str(error))
            return
        del part.history[year]
        self._populate()


class YearsDialog(QDialog):
    """A checklist of years; the checked ones are excluded."""

    def __init__(self, parent: QWidget, title: str, prompt: str, years: Iterable[int], excluded: set[int]) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.addWidget(QLabel(prompt))
        content = QWidget()
        boxes = QVBoxLayout(content)
        self.boxes: dict[int, QCheckBox] = {}
        for year in years:
            box = QCheckBox(str(year))
            box.setChecked(year in excluded)
            boxes.addWidget(box)
            self.boxes[year] = box
        boxes.addStretch()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(content)
        scroll.setMinimumSize(300, 220)
        layout.addWidget(scroll, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        buttons.addButton("Apply", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def excluded(self) -> set[int]:
        return {year for year, box in self.boxes.items() if box.isChecked()}


def show_notes(parent: QWidget, title: str, text: str) -> None:
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    dialog.resize(700, 350)
    layout = QVBoxLayout(dialog)
    notes = QPlainTextEdit(text)
    notes.setReadOnly(True)
    layout.addWidget(notes)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    dialog.exec()


def notes_box(lines: int = 4) -> QPlainTextEdit:
    """A read-only, scrolling text area for long chart notes and warnings."""
    box = QPlainTextEdit()
    box.setReadOnly(True)
    box.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    box.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
    box.setFixedHeight(box.fontMetrics().lineSpacing() * lines + 14)
    box.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
    box.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return box
