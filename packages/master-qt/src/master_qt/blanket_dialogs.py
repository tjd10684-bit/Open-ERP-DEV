"""Review temporary blanket travelers and closeout invoices."""

from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from master_schedule.blanket_closeout import BlanketCloseoutPlan
from master_schedule.blanket_traveler import BlanketSnapshot, validate_run_quantity


class BlanketTravelerDialog(QDialog):
    def __init__(self, parent, snapshot: BlanketSnapshot) -> None:
        super().__init__(parent)
        self.snapshot = snapshot
        self.quantity: int | None = None
        self.setWindowTitle("Temporary Blanket Traveler")
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(
            f"{snapshot.customer}   Blanket PO {snapshot.po_number}\n"
            f"{snapshot.part_number}   Rev {snapshot.revision or '-'}   Ends {snapshot.end_date or '-'}"
        ))
        form = QFormLayout()
        for label, value in (
            ("Blanket total", f"{snapshot.blanket_quantity:,}"), ("Released", f"{snapshot.released:,}"),
            ("Invoiced", f"{snapshot.invoiced:,}"), ("Open releases", f"{snapshot.open_releases:,}"),
            ("Unreleased remaining", f"{snapshot.remaining:,}"), ("Total needed", f"{snapshot.needed:,}"),
            ("Stock on hand", snapshot.stock_text), ("Parts to make", f"{snapshot.to_make:,}"),
        ):
            form.addRow(label, QLabel(value))
        self.entry = QLineEdit(str(snapshot.to_make) if snapshot.to_make else "")
        self.entry.setAccessibleName("Qty to run")
        form.addRow("Qty to run", self.entry)
        layout.addLayout(form)
        self.note = QLabel()
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        notice = QLabel(
            "Temporary: no job, traveler, board card or stock change is saved. The PDF goes to "
            "Downloads\\Open ERP - Blanket Travelers with a space to write the material cert #."
        )
        notice.setWordWrap(True)
        layout.addWidget(notice)
        self.error = QLabel()
        self.error.setObjectName("warning")
        self.error.setWordWrap(True)
        layout.addWidget(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        buttons.addButton("Create PDF", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.entry.textChanged.connect(self.update_note)
        self.update_note()
        self.entry.setFocus()
        self.entry.selectAll()

    def update_note(self) -> None:
        snapshot = self.snapshot
        notes = []
        if snapshot.stock_unavailable:
            notes.append("Crystal Ball stock could not be read; Parts to make assumes none on the shelf.")
        elif snapshot.stock is None:
            notes.append("Stock has not been counted in Crystal Ball; Parts to make assumes none on the shelf.")
        elif not snapshot.to_make:
            notes.append("Stock already covers everything the blanket still needs.")
        try:
            overrun = snapshot.overrun(validate_run_quantity(self.entry.text()))
        except ValueError:
            overrun = 0
        if overrun:
            notes.append(f"{overrun:,} more than the blanket still needs (extra parts go to stock).")
        self.note.setText("\n".join(notes))

    def accept(self) -> None:
        try:
            self.quantity = validate_run_quantity(self.entry.text())
        except ValueError as error:
            self.error.setText(str(error))
            return
        super().accept()


class BlanketCloseoutDialog(QDialog):
    def __init__(self, parent, plan: BlanketCloseoutPlan) -> None:
        super().__init__(parent)
        self.setWindowTitle("Close Blanket")
        self.resize(800, 450)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(
            f"{plan.invoice.customer}   Blanket PO {plan.display_number}\n"
            "The closeout covers every part on this blanket PO and bills what was never released."
        ))
        table = QTableWidget(len(plan.parts), 7)
        table.setHorizontalHeaderLabels(("Part #", "Rev", "Blanket Qty", "Released", "Bill Now", "Price Each", "Amount"))
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        for row, part in enumerate(plan.parts):
            for column, value in enumerate((
                part.part_number, part.revision or "-", f"{part.blanket_quantity:,}", f"{part.released:,}",
                f"{part.billed:,}", "-" if part.price_each is None else f"${part.price_each:,.2f}",
                f"${part.amount:,.2f}",
            )):
                table.setItem(row, column, QTableWidgetItem(value))
        table.resizeColumnsToContents()
        layout.addWidget(table)
        layout.addWidget(QLabel(f"Total  ${plan.total:,.2f}"))
        notes = [
            f"Invoice date {plan.invoice.date}, terms {plan.invoice.terms}. The remaining qty is billed as shipped "
            "at the blanket PO price."
        ]
        releases = [f"{part.part_number} {label}" for part in plan.parts for label in part.open_releases]
        if releases:
            notes.append("Still open, invoiced separately as usual: " + ", ".join(releases) + ".")
        if not plan.total:
            notes.append("Nothing is left to bill, so this is a $0 closeout that is saved as paid.")
        if plan.jobs:
            notes.append(
                f"Creates {len(plan.jobs)} closeout job(s) with travelers for Bill Now, plus any assembly components. "
                "Use Open Closeout Job in Invoice Builder to print travelers and prepare inspection."
            )
        notes.append("A blanket PO is closed out once. Its lines can't be changed afterwards; "
                     "the invoice opens in Invoice Builder to print.")
        note = QLabel("\n".join(notes))
        note.setWordWrap(True)
        layout.addWidget(note)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        buttons.addButton("Create Closeout Invoice", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
