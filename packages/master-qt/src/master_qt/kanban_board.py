"""KanbanFlow-style Shop Board: drag cards between work centers; changes save through the API.

Click a card to slide its details in beside the board; drag it without opening the panel.
Dropping a card on its next work center finishes the current operation, or starts it when the
card is somewhere else. Dropping farther along the route offers to finish several operations;
any other column moves the card without finishing work. The bar after each move offers Undo.
In Complete, Invoiced and Delivered, lines of one PO share a colored box whose header drags them all.
Paid is a derived view of Delivered cards and does not change their saved location.
"""

import hashlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from functools import partial
from pathlib import Path

from PySide6.QtCore import QEvent, QMimeData, QPoint, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QCursor, QDrag, QFont, QKeySequence, QPainter, QPen, QShortcut
from PySide6.QtWidgets import (
    QApplication, QFrame, QGraphicsOpacityEffect, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMenu, QMessageBox, QProgressBar, QPushButton, QScrollArea, QSizePolicy, QToolButton,
    QComboBox, QDialog, QFormLayout, QTableWidgetItem, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from erp_api.client import ApiClient, RemoteBoardStore
from inspection_front_end.document_folders import existing_part_folder, find_inspection_job, inspection_line_id
from inspection_front_end.modules.excel_storage import file_signature, load_workbook_data, wait_for_background_save
from inspection_front_end.traveler_jobs import update_production_counts
from invoicing.packing_labels import generate_job_tag_images
from job_traveler.document_gathering import collect_documents
from master_schedule.board_model import (
    FINISHED_STAGES, FIXED_STAGES, INVOICE_STAGES, BoardCard, BoardStep, StationLoad, estimated_minutes, station_loads,
    work_center_color,
)
from master_schedule.capacity import (
    assigned_machine, capacity_indicator, capacity_text, has_machine_choice, station_machines,
)
from master_schedule.schedule_model import PAID, OrderProgress, ScheduleRow
from qms_common import desktop_api
from qms_common.database import DatabaseError
from qms_common.document_gathering import DocumentPart
from qms_common.document_store import DocumentRootNotConfigured, current_document_root
from qms_common.documents import open_file
from qms_common.inspection_documents import ProductionCounts
from qms_common.part_stock import part_key

from .editing import add_buttons
from .flow_layout import flow_row
from .opening import open_local_or_alert
from .production_counts import CountDialog
from .requests import RequestOwner, api_context
from .toggle_switch import ToggleSwitch
from .widgets import SlideAnimation, colors_for, hint, segmented, set_style_property, table

CARD_MIME = "application/x-open-erp-board-card"
GROUP_MIME = "application/x-open-erp-board-po-group"
PAID_STAGE = "Paid"
GROUP_STAGES = ("Complete", "Invoiced", "Delivered")
# Job tags are printed for finished work: Complete through Paid (Paid shows delivered, fully paid cards).
TAG_STAGES = (*FINISHED_STAGES, PAID_STAGE)
# PO box colors: clearly different hues, none green, amber or red (invoice-ready, late and warning).
PO_COLORS = ("#3d7be0", "#8a5cd6", "#17a2b8", "#c2549c", "#8091a5")
COLUMN_WIDTH = 248
COLLAPSED_WIDTH = 46
PANEL_WIDTH = 340
UNDO_MS = 20_000
MESSAGE_MS = 6_000

ALL_CARDS, LATE, DUE_THIS_WEEK, NEEDS_REVIEW = "All cards", "Late", "Due this week", "Needs review"
FILTERS = (ALL_CARDS, LATE, DUE_THIS_WEEK, NEEDS_REVIEW)
TRAVELERS = ("Travelers",)
DRAWINGS = ("Manufacturing Drawings", "Inspection Drawings")
DOCUMENT_PRIORITY = {"Manufacturing Drawings": 0, "Inspection Drawings": 0, "Travelers": 1, "PO Attachments": 2}
NO_TRAVELER = "No saved traveler PDF found."
NO_DRAWING = "No drawing PDF found for this part/revision."
REVIEW_ROUTE = "Right-click this card and choose Review Route before moving it."

Board = tuple[tuple[str, ...], list[BoardCard], list]


# -- moves (no widgets) ----------------------------------------------------------------


@dataclass(frozen=True)
class Move:
    """One board change. Undo reopens the ``finished`` operations, or moves the card back."""

    kind: str  # "advance", "relocate" or "reopen"
    station: str  # where the card ends up
    label: str  # menu and button text
    done_text: str  # shown in the Undo bar
    through: int | None = None
    finished: int = 0


def ops_text(first: BoardStep, last: BoardStep) -> str:
    if first.operation_number == last.operation_number:
        return f"Op {first.operation_number}"
    return f"Ops {first.operation_number}–{last.operation_number}"


def finish_move(card: BoardCard, through: int | None = None) -> Move | None:
    """Start the current operation (card elsewhere), or finish it and every op through ``through``."""
    if not card.can_advance:
        return None
    index, current = card.current_index, card.current
    if card.location != current.station:
        if through is not None and through != index:
            return None
        return Move("advance", current.station, f"Start Op {current.operation_number} at {current.station}",
                    f"Started Op {current.operation_number} at {current.station}")
    last = index if through is None else through
    if not index <= last < len(card.steps):
        return None
    station = card.steps[last + 1].station if last + 1 < len(card.steps) else "Complete"
    ops = ops_text(card.steps[index], card.steps[last])
    return Move("advance", station, f"Finish {ops} and move to {station}", f"Finished {ops} and moved to {station}",
                None if last == index else last, last - index + 1)


def relocate_block(card: BoardCard, station: str) -> str:
    """Why the API would refuse to move ``card`` to ``station`` without finishing work; "" if allowed."""
    if station == card.location:
        return "The card is already here."
    if card.row.is_component_job and station in INVOICE_STAGES:
        return f"Component jobs are not customer PO lines and cannot be marked {station}."
    if not card.route_ready:
        return card.warning or REVIEW_ROUTE
    if station in FINISHED_STAGES and card.current is not None:
        return f"Finish the route before moving to {station}."
    if station == "New" and any(step.completed for step in card.steps):
        return "New means no operations are finished. Reopen the finished operations first."
    if station in INVOICE_STAGES and not card.row.delivery_ready:
        return f"{station} needs saved invoices covering the full ordered quantity."
    return ""


def needs_invoice(card: BoardCard, station: str) -> bool:
    """True when missing invoice coverage is the only thing keeping ``card`` out of ``station``."""
    return (station in INVOICE_STAGES and station != card.location and not card.row.is_component_job
            and card.route_ready and card.current is None and not card.row.delivery_ready)


def job_tag_block(card: BoardCard) -> str:
    """Why ``card`` cannot print a job tag; "" when it can."""
    if card.row.is_component_job:
        return "Component jobs are not shipped on their own; tag the assembly's card."
    if card.location not in TAG_STAGES:
        return "Job tags are for cards in Complete through Paid."
    return ""


def invoice_needed_text(cards: list[BoardCard], station: str) -> str:
    lines = "\n".join(
        f"• PO {card.row.display_number} Line {card.row.line_number} · {card.row.part_number} "
        f"Rev {card.row.revision or '-'}: {card.row.quantity_invoiced}/{card.row.quantity} invoiced"
        for card in cards
    )
    return f"{station} needs saved invoices covering the full ordered quantity.\n\n{lines}"


def po_color(purchase_order_id: str) -> str:
    """The same color for a PO every time, so its box is easy to find again after a reload."""
    return PO_COLORS[hashlib.sha256(purchase_order_id.encode("utf-8")).digest()[0] % len(PO_COLORS)]


def po_groups(cards: list[BoardCard]) -> list[list[BoardCard]]:
    """``cards`` in board order, with the customer lines of one PO gathered where its first card is."""
    groups: dict[str, list[BoardCard]] = {}
    entries: list[list[BoardCard]] = []
    for card in cards:
        key = "" if card.row.is_component_job else card.row.purchase_order_id
        if key in groups:
            groups[key].append(card)
            continue
        entry = [card]
        if key:
            groups[key] = entry
        entries.append(entry)
    return entries


def paid_view_stage(stages: tuple[str, ...]) -> str:
    if PAID_STAGE not in stages:
        return PAID_STAGE
    label, suffix = f"{PAID_STAGE} (automatic)", 2
    while label in stages:
        label = f"{PAID_STAGE} (automatic {suffix})"
        suffix += 1
    return label


def display_stage(card: BoardCard, paid_stage: str) -> str:
    """Paid is a view of delivered cards, never a persisted board location."""
    return paid_stage if card.location == "Delivered" and card.row.billing_status == PAID else card.location


def board_billing_text(card: BoardCard) -> str:
    if card.location == "Delivered" and card.row.billing_status == PAID:
        return "Paid - delivered; full invoice coverage"
    return card.invoice_text


def relocate_move(station: str) -> Move:
    return Move("relocate", station, f"Move to {station} without finishing",
                f"Moved to {station}; no operations finished")


def reopen_move(card: BoardCard) -> Move | None:
    done = [step for step in card.steps if step.completed]
    if not done or card.warning:
        return None
    step = done[-1]
    return Move("reopen", step.station, f"Reopen Op {step.operation_number}",
                f"Reopened Op {step.operation_number} at {step.station}")


def drop_choices(card: BoardCard, station: str) -> tuple[list[Move], str]:
    """What dropping ``card`` on ``station`` can do, most likely first, or why it cannot go there."""
    if station == card.location:
        return [], ""
    if not card.route_ready:
        return [], card.warning or REVIEW_ROUTE
    finish = finish_move(card)
    if finish is not None and finish.station == station:
        return [finish], ""
    moves = []
    if finish is not None and card.location == card.current.station:
        for last in range(card.current_index + 1, len(card.steps)):
            move = finish_move(card, last)
            if move is not None and move.station == station:
                moves.append(move)
                break
    reason = relocate_block(card, station)
    if not reason:
        moves.append(relocate_move(station))
    return moves, "" if moves else reason


def read_board(client: ApiClient) -> tuple[list[ScheduleRow], Board]:
    return RemoteBoardStore(client).load_snapshot()


def fresh_card(store: RemoteBoardStore, line_id: str) -> BoardCard:
    for card in store.load_state([])[1]:
        if card.row.line_id == line_id:
            return card
    raise ValueError("This card is no longer on the board. Refresh the board and check it.")


def apply_move(store: RemoteBoardStore, card: BoardCard, move: Move) -> None:
    if move.kind == "advance":
        store.advance(card, move.through)
    elif move.kind == "relocate":
        store.relocate(card, move.station)
    else:
        store.undo(card)


def undo_move(store: RemoteBoardStore, line_id: str, move: Move, previous: str) -> None:
    """Put a card back where ``move`` found it. Each step reloads the card, since writes bump its version."""
    if move.kind == "advance" and move.finished:
        for _ in range(move.finished):
            store.undo(fresh_card(store, line_id))
    elif move.kind == "reopen":
        store.advance(fresh_card(store, line_id))
    else:
        store.relocate(fresh_card(store, line_id), previous)


def card_matches(card: BoardCard, choice: str, today: date) -> bool:
    if choice == NEEDS_REVIEW:
        return not card.route_ready
    if choice == ALL_CARDS:
        return True
    days = card.row.days_until_due(today)
    if days is None or card.location in FINISHED_STAGES:
        return False
    return days < 0 if choice == LATE else 0 <= days <= 7


def card_state(card: BoardCard, today: date) -> str:
    if not card.route_ready:
        return "blocked"
    if card_matches(card, LATE, today):
        return "late"
    return "ready" if card.delivery_ready else ""


def clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def due_text(card: BoardCard, today: date) -> tuple[str, bool]:
    row = card.row
    text = f"Qty {row.quantity} · Due {row.due_date or '?'}"
    days = row.days_until_due(today)
    if days is None or days > 7 or card.location in FINISHED_STAGES:
        return text, False
    if days < 0:
        return f"{text} · {-days} d late", True
    when = "today" if days == 0 else f"{days} d"
    return f"{text} · {when}", False


def operation_text(card: BoardCard, machines: list) -> str:
    current = card.current
    if current is None:
        return "Route finished" if card.steps else "No operations in the route"
    text = f"Op {current.operation_number} {current.op_type}: {clip(current.description, 60)}"
    if has_machine_choice(machines, current.station):
        machine = assigned_machine(current, machines)
        text += f"\nMachine: {machine.name if machine else 'any (unassigned)'}"
    return text


def step_text(card: BoardCard, index: int) -> str:
    step = card.steps[index]
    mark = "✓" if step.completed else "▶" if index == card.current_index else "○"
    minutes = "? min/pc" if step.minutes_each is None else f"{step.minutes_each:g} min/pc"
    return f"{mark} Op {step.operation_number} · {step.station or '?'}: {step.description or step.op_type} ({minutes})"


def where_text(card: BoardCard) -> str:
    current = card.current
    if current is None or not card.route_ready:
        return f"At {card.location}"
    if card.location != current.station:
        return f"At {card.location} · Op {current.operation_number} starts at {current.station}"
    return f"At {card.location} · Next: {card.next_location}"


# -- documents and history (worker thread) --------------------------------------------


@dataclass(frozen=True)
class LinkedCounts:
    path: Path
    line_id: str
    signature: tuple[int, int]
    counts: ProductionCounts


def linked_counts(client: ApiClient, row: ScheduleRow) -> LinkedCounts | None:
    """Only an existing, explicitly linked inspection can receive a board hand count."""
    line_id = row.job_id if row.is_component_job else row.line_id
    if not line_id or not row.part_build_id:
        return None
    with api_context(client):
        build = client.part_build(row.part_build_id)
        if build is None:
            return None
        try:
            folder = existing_part_folder(build)
        except DocumentRootNotConfigured:
            return None
        if folder is None:
            return None
        path = find_inspection_job(folder, row.part_number, row.revision, row.display_number, line_id)
    if path is None:
        return None
    wait_for_background_save(path)
    signature = file_signature(path)
    if inspection_line_id(path) != line_id:
        return None
    job = load_workbook_data(path)
    if signature is None or file_signature(path) != signature:
        raise ValueError("The inspection workbook changed while checking counts.")
    if part_key(job.plan.customer, job.batch.part_number, job.batch.revision) != part_key(
        row.customer, row.part_number, row.revision,
    ):
        raise ValueError("The linked inspection does not match this customer, part and revision.")
    return LinkedCounts(path, line_id, signature, job.batch.counts)


@dataclass(frozen=True)
class CardDocuments:
    files: tuple[tuple[str, Path], ...] = ()
    notes: tuple[str, ...] = ()

    def first(self, categories: tuple[str, ...]) -> Path | None:
        return next((path for category, path in self.files if category in categories), None)


def card_documents(client: ApiClient, card: BoardCard) -> CardDocuments:
    """Existing drawings, travelers and PO files for a card, as the Tk board's Documents... lists them.

    Records come through the API and only the folder walk is local. desktop_api is per thread, so
    the worker thread sets its own client.
    """
    previous = desktop_api.current()
    desktop_api.configure(client)
    try:
        row = card.row
        gathered = collect_documents(current_document_root(), row.customer, [DocumentPart(
            row.part_number, row.revision, row.job_id if row.is_component_job else row.line_id, row.part_build_id,
        )], purchase_order_id=row.purchase_order_id)
        files = sorted(
            ((gathered.categories.get(path.resolve(), ""), path) for path in gathered.paths),
            key=lambda item: (DOCUMENT_PRIORITY.get(item[0], 3), item[1].name.casefold()),
        )
    finally:
        desktop_api.configure(previous)
    notes = list(gathered.warnings)
    if not any(category in DRAWINGS for category, _path in files):
        notes.insert(0, NO_DRAWING)
    if not any(category in TRAVELERS for category, _path in files):
        notes.insert(0, NO_TRAVELER)
    return CardDocuments(tuple(files), tuple(notes))


@dataclass
class CardExtras:
    line_id: str
    history: list[str] = field(default_factory=list)
    history_error: str = ""
    documents: CardDocuments | None = None
    documents_error: str = ""


def load_extras(client: ApiClient, card: BoardCard, *, documents: bool) -> CardExtras:
    extras = CardExtras(card.row.line_id)
    try:
        extras.history = RemoteBoardStore(client).history(card)
    except (RuntimeError, OSError, ValueError) as error:
        extras.history_error = str(error)
    if documents:
        try:
            extras.documents = card_documents(client, card)
        except (RuntimeError, OSError, ValueError) as error:
            extras.documents_error = str(error)
    return extras


# -- widgets ---------------------------------------------------------------------------


def card_label(text: str, name: str = "") -> QLabel:
    label = QLabel(text)
    label.setObjectName(name)
    label.setWordWrap(True)
    label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    return label


def section(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("sectionTitle")
    return label


class RouteStrip(QWidget):
    """One short bar per operation: finished in its work-center color, the current one highlighted."""

    def __init__(self, steps: list[BoardStep], current_index: int | None) -> None:
        super().__init__()
        self.steps = steps
        self.current_index = current_index
        self.setFixedHeight(6)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def paintEvent(self, _event) -> None:
        if not self.steps:
            return
        colors = colors_for(self)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        gap = 3
        width = (self.width() - gap * (len(self.steps) - 1)) / len(self.steps)
        for index, step in enumerate(self.steps):
            color = (work_center_color(step.station) if step.completed
                     else colors["select_bg"] if index == self.current_index else colors["border"])
            painter.setBrush(QColor(color))
            painter.drawRoundedRect(QRectF(index * (width + gap), 0, max(width, 1), self.height()), 2, 2)


class CardWidget(QFrame):
    def __init__(self, board: "KanbanBoard", card: BoardCard, machines: list, today: date) -> None:
        super().__init__()
        self.board = board
        self.card = card
        self.press: QPoint | None = None
        row = card.row
        self.stripe = work_center_color(card.next_location if card.can_advance else card.location)
        self.setObjectName("kanbanCard")
        self.setProperty("state", card_state(card, today))
        self.setProperty("selected", False)
        self.setAccessibleName(f"{row.part_number} card")
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(13, 7, 8, 8)
        layout.setSpacing(2)
        title = QHBoxLayout()
        title.setSpacing(6)
        title.addWidget(card_label(f"{row.part_number} Rev {row.revision or '-'}", "cardTitle"), 1)
        if card.can_advance:
            title.addWidget(card_label(f"→ {card.next_location}", "cardMeta"), 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(title)
        layout.addWidget(card_label(f"{row.display_number} · {row.customer}", "cardMeta"))
        if row.is_component_job:
            layout.addWidget(card_label(f"Component of {row.assembly_context}", "cardMeta"))
        text, late = due_text(card, today)
        due = card_label(text, "cardDue")
        due.setProperty("late", late)
        layout.addWidget(due)
        layout.addWidget(card_label(operation_text(card, machines)))
        if card.steps:
            layout.addWidget(RouteStrip(card.steps, card.current_index))
        if row.comment:
            layout.addWidget(card_label(f"💬 {clip(row.comment, 90)}", "cardComment"))
        if card.location in FINISHED_STAGES and card.steps and card.current is None:
            layout.addWidget(card_label(board_billing_text(card), "cardMeta"))
        if not card.route_ready:
            layout.addWidget(card_label(f"! {card.warning or 'Route needs review'}", "cardWarning"))
        self.setToolTip("\n".join(
            [f"{row.part_number} Rev {row.revision or '-'} · {where_text(card)}"]
            + [step_text(card, index) for index in range(len(card.steps))]
            + ["Drag to move. Right-click for more."]
        ))

    def set_selected(self, selected: bool) -> None:
        set_style_property(self, "selected", selected)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(self.stripe))
        painter.drawRoundedRect(QRectF(2, 2, 5, self.height() - 4), 2, 2)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.press = event.position().toPoint()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if (self.press is not None and event.buttons() & Qt.MouseButton.LeftButton
                and (event.position().toPoint() - self.press).manhattanLength() >= QApplication.startDragDistance()):
            start, self.press = self.press, None
            self.board.start_drag(self, start)
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        # A drag consumes the press. Only a click should move the columns under the pointer.
        if (event.button() == Qt.MouseButton.LeftButton and self.press is not None
                and self.rect().contains(event.position().toPoint())):
            self.board.select(self.card.row.line_id)
        self.press = None
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event) -> None:
        self.board.select(self.card.row.line_id)
        self.board.card_menu(self.card, event.globalPos())


class GroupHeader(QLabel):
    """PO box title; dragging it moves every card in the box."""

    def __init__(self, group: "PoGroup", text: str) -> None:
        super().__init__(text)
        self.group = group
        self.press: QPoint | None = None
        self.setObjectName("poGroupTitle")
        self.setWordWrap(True)
        self.setCursor(Qt.CursorShape.OpenHandCursor if group.draggable else Qt.CursorShape.ArrowCursor)
        if group.draggable:
            targets = [stage for stage in INVOICE_STAGES if stage != group.stage]
            self.setToolTip(
                f"Drag this header onto {' or '.join(targets)} to move every card in the box."
            )
        else:
            self.setToolTip("This group is automatically shown here while its delivered invoices are fully paid.")

    def mousePressEvent(self, event) -> None:
        if not self.group.draggable:
            event.ignore()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self.press = event.position().toPoint()
        event.accept()

    def mouseMoveEvent(self, event) -> None:
        if not self.group.draggable:
            event.ignore()
            return
        if (self.press is not None and event.buttons() & Qt.MouseButton.LeftButton
                and (event.position().toPoint() - self.press).manhattanLength() >= QApplication.startDragDistance()):
            start, self.press = self.press, None
            self.group.board.start_group_drag(self.group, self.mapTo(self.group, start))
        event.accept()

    def mouseReleaseEvent(self, event) -> None:
        if not self.group.draggable:
            event.ignore()
            return
        self.press = None
        event.accept()


class PoGroup(QFrame):
    """A colored box around same-stage cards of one PO."""

    def __init__(
        self, board: "KanbanBoard", cards: list[BoardCard], progress: OrderProgress | None, stage: str,
        *, draggable: bool = True,
    ) -> None:
        super().__init__()
        self.board = board
        self.cards = cards
        self.stage = stage
        self.draggable = draggable
        row = cards[0].row
        self.purchase_order_id = row.purchase_order_id
        self.color = po_color(self.purchase_order_id)
        self.setObjectName("poGroup")
        self.setAccessibleName(f"PO {row.display_number} group")
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 5, 6, 6)
        layout.setSpacing(6)
        lines = f"{progress.complete} of {progress.total} lines complete" if progress else f"{len(cards)} lines"
        self.header = GroupHeader(self, f"PO {row.display_number} · {row.customer} · {lines}")
        layout.addWidget(self.header)

    @property
    def line_ids(self) -> list[str]:
        return [card.row.line_id for card in self.cards]

    def add_card(self, widget: CardWidget) -> None:
        self.layout().addWidget(widget)

    def card_widgets(self) -> list[CardWidget]:
        layout = self.layout()
        return [widget for index in range(layout.count())
                if isinstance(widget := layout.itemAt(index).widget(), CardWidget)]

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        fill = QColor(self.color)
        fill.setAlpha(40)
        painter.setBrush(fill)
        painter.setPen(QPen(QColor(self.color), 2))
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 7, 7)


def first_line_id(widget: QWidget) -> str:
    return widget.cards[0].row.line_id if isinstance(widget, PoGroup) else widget.card.row.line_id


class ColumnHeader(QWidget):
    """Work-center colored header; painted so it can stand upright when the column is collapsed."""

    clicked = Signal()

    def __init__(self, stage: str) -> None:
        super().__init__()
        self.stage = stage
        self.count = 0
        self.collapsed = False
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Click to collapse or expand this column.")
        self.setAccessibleName(f"{stage} column header")

    def sizeHint(self) -> QSize:
        return QSize(COLLAPSED_WIDTH if self.collapsed else COLUMN_WIDTH, 30)

    def set_count(self, count: int) -> None:
        self.count = count
        self.update()

    def set_collapsed(self, collapsed: bool) -> None:
        self.collapsed = collapsed
        if collapsed:
            self.setMinimumHeight(0)
            self.setMaximumHeight(16_777_215)
            self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        else:
            self.setFixedHeight(30)
            self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.updateGeometry()
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(work_center_color(self.stage)))
        painter.drawRoundedRect(QRectF(self.rect()), 5, 5)
        font = QFont(self.font())
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor("white"))
        if self.collapsed:
            painter.translate(0, self.height())
            painter.rotate(-90)
            bounds = QRectF(12, 0, self.height() - 24, self.width())
            painter.drawText(bounds, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                             f"{self.stage}  ({self.count})")
            return
        bounds = QRectF(self.rect()).adjusted(10, 0, -10, 0)
        painter.drawText(bounds, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self.stage)
        painter.drawText(bounds, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, str(self.count))

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class KanbanColumn(QFrame):
    def __init__(self, board: "KanbanBoard", stage: str, *, display_only: bool = False) -> None:
        super().__init__()
        self.board = board
        self.stage = stage
        self.display_only = display_only
        self.collapsed = False
        self.setObjectName("boardColumn")
        self.setProperty("drop", "")
        self.setAcceptDrops(True)
        self.setAccessibleName(f"{stage} column")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(4)
        self.header = ColumnHeader(stage)
        self.header.clicked.connect(lambda: board.toggle_column(stage))
        layout.addWidget(self.header)
        self.load = QLabel("")
        self.load.setObjectName("columnLoad")
        layout.addWidget(self.load)
        self.capacity = QProgressBar()
        self.capacity.setObjectName("capacityBar")
        self.capacity.setTextVisible(False)
        self.capacity.setRange(0, 100)
        self.capacity.setFixedHeight(4)
        layout.addWidget(self.capacity)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.viewport().setObjectName("columnCards")
        self.cards = QWidget()
        self.cards.setObjectName("columnCards")
        self.cards_layout = QVBoxLayout(self.cards)
        self.cards_layout.setContentsMargins(0, 0, 0, 0)
        self.cards_layout.setSpacing(6)
        self.cards_layout.addStretch()
        self.scroll.setWidget(self.cards)
        layout.addWidget(self.scroll, 1)
        self.set_collapsed(False)

    @property
    def work_center(self) -> bool:
        return self.stage not in FIXED_STAGES and not self.display_only

    def set_collapsed(self, collapsed: bool) -> None:
        self.collapsed = collapsed
        self.header.set_collapsed(collapsed)
        self.setFixedWidth(COLLAPSED_WIDTH if collapsed else COLUMN_WIDTH)
        self.load.setVisible(not collapsed and self.work_center)
        self.capacity.setVisible(not collapsed and self.work_center)
        self.scroll.setVisible(not collapsed)

    def set_load(self, count: int, load: StationLoad, machines: list, today: date) -> None:
        self.header.set_count(count)
        if not self.work_center:
            return
        unknown = load.here_unknown + load.upcoming_unknown
        self.load.setText(
            f"Here {load.here_minutes / 60:.1f} h · Upcoming {load.upcoming_minutes / 60:.1f} h"
            + (f" · {unknown} unknown" if unknown else "")
        )
        indicator = capacity_indicator(machines, self.stage, load)
        self.capacity.setValue(round(indicator.fraction * 100))
        set_style_property(self.capacity, "status", indicator.status)
        tip = (f"{indicator.text}\n{capacity_text(machines, self.stage, today)}\n"
               "Hours = estimated minutes per piece x ordered quantity, not measured time.")
        self.capacity.setToolTip(tip)
        self.load.setToolTip(tip)

    def items(self) -> list[QWidget]:
        """Cards and PO boxes, top to bottom."""
        return [self.cards_layout.itemAt(index).widget() for index in range(self.cards_layout.count() - 1)]

    def card_widgets(self) -> list[CardWidget]:
        return [card for item in self.items()
                for card in (item.card_widgets() if isinstance(item, PoGroup) else [item])]

    def clear_cards(self) -> None:
        while self.cards_layout.count() > 1:
            widget = self.cards_layout.takeAt(0).widget()
            widget.hide()
            widget.deleteLater()

    def add_card(self, widget: QWidget) -> None:
        self.cards_layout.insertWidget(self.cards_layout.count() - 1, widget)

    def place(self, widget: CardWidget, order: dict[str, int]) -> None:
        """Insert a card moved here by hand where the next reload will put it."""
        rank = order.get(widget.card.row.line_id, 0)
        items = self.items()
        position = next((index for index, other in enumerate(items)
                         if order.get(first_line_id(other), 0) > rank), len(items))
        self.cards_layout.insertWidget(position, widget)

    def dragEnterEvent(self, event) -> None:
        if self.board.accepts(event.mimeData(), self.stage, display_only=self.display_only):
            event.acceptProposedAction()
            self.board.drag_over(self)
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        if not self.board.accepts(event.mimeData(), self.stage, display_only=self.display_only):
            event.ignore()
            return
        event.acceptProposedAction()
        self.board.drag_moved(self, event.position().toPoint())

    def dragLeaveEvent(self, _event) -> None:
        self.board.drag_over(None)

    def dropEvent(self, event) -> None:
        if self.board.accepts(event.mimeData(), self.stage, display_only=self.display_only):
            event.acceptProposedAction()
            self.board.dropped = self.stage


class UndoBar(QFrame):
    """A toast over the bottom of the board with the last result, and Undo while it can be reversed.

    It floats instead of sitting in the layout, so showing it never shifts the columns.
    """

    def __init__(self, parent: QWidget, anchor: QWidget) -> None:
        super().__init__(parent)
        self.anchor = anchor
        anchor.installEventFilter(self)
        self.setObjectName("undoBar")
        self.setProperty("kind", "info")
        self.action: Callable[[], None] | None = None
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 3, 3, 3)
        self.text = QLabel("")
        self.text.setWordWrap(True)
        self.text.setAccessibleName("Board message")
        layout.addWidget(self.text, 1)
        self.undo = QPushButton("Undo")
        self.undo.clicked.connect(self._undo)
        layout.addWidget(self.undo)
        close = QToolButton()
        close.setText("✕")
        close.setAccessibleName("Dismiss message")
        close.clicked.connect(self.dismiss)
        layout.addWidget(close)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.dismiss)
        self.hide()

    def show_message(self, text: str, *, error: bool = False, timeout: int = MESSAGE_MS,
                     undo: Callable[[], None] | None = None) -> None:
        self.text.setText(text)
        set_style_property(self, "kind", "error" if error else "info")
        self.action = undo
        self.undo.setVisible(undo is not None)
        self.timer.stop()
        if timeout:
            self.timer.start(timeout)
        self.show()
        self.reposition()

    def eventFilter(self, watched, event) -> bool:
        # The columns area narrows when the card panel opens; keep the bar centred over it.
        if watched is self.anchor and event.type() in (QEvent.Type.Resize, QEvent.Type.Move) and self.isVisible():
            self.reposition()
        return False

    def reposition(self) -> None:
        area = self.anchor.geometry()
        width = max(min(640, area.width() - 40), 200)
        self.setFixedWidth(width)
        self.setFixedHeight(self.layout().heightForWidth(width) if self.layout().hasHeightForWidth()
                            else self.sizeHint().height())
        self.move(area.x() + (area.width() - width) // 2, area.bottom() - self.height() - 16)
        self.raise_()

    def dismiss(self) -> None:
        self.timer.stop()
        self.action = None
        self.hide()

    def _undo(self) -> None:
        action, self.action = self.action, None
        if action is not None:
            action()


class CardPanel(RequestOwner, QFrame):
    """Details for the selected card: route, comment, documents and history."""

    def __init__(self, board: "KanbanBoard") -> None:
        super().__init__()
        self.board = board
        self.card: BoardCard | None = None
        self.comment_shown = ""
        self.documents: dict[str, CardDocuments] = {}
        self.document_errors: dict[str, str] = {}
        self.reload_wanted = False
        self.pending_open: tuple[str, ...] | None = None
        self.setObjectName("cardPanel")
        self.setFixedWidth(PANEL_WIDTH)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(1, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        outer.addWidget(scroll)
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(6)
        top = QHBoxLayout()
        self.title = QLabel("")
        self.title.setObjectName("panelTitle")
        self.title.setWordWrap(True)
        top.addWidget(self.title, 1)
        close = QToolButton()
        close.setText("✕")
        close.setAccessibleName("Close card details")
        close.clicked.connect(board.clear_selection)
        top.addWidget(close, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(top)
        self.where = QLabel("")
        self.where.setObjectName("cardMeta")
        self.where.setWordWrap(True)
        layout.addWidget(self.where)
        self.details = QLabel("")
        self.details.setWordWrap(True)
        self.details.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.details)
        self.primary = QPushButton("")
        self.primary.setObjectName("primaryAction")
        self.primary.clicked.connect(self._primary)
        layout.addWidget(self.primary)

        layout.addWidget(section("Route"))
        self.route = QListWidget()
        self.route.setAccessibleName("Route operations")
        self.route.setWordWrap(True)
        self.route.setMaximumHeight(150)
        self.route.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.route.customContextMenuRequested.connect(self._route_menu)
        layout.addWidget(self.route)
        layout.addWidget(hint("Right-click an operation to finish through it."))

        layout.addWidget(section("Comment"))
        comment_row = QHBoxLayout()
        self.comment = QLineEdit()
        self.comment.setAccessibleName("Comment")
        self.comment.setPlaceholderText("One comment for this line")
        self.comment.textChanged.connect(self.update_actions)
        self.comment.returnPressed.connect(self.save_comment)
        comment_row.addWidget(self.comment, 1)
        self.save_comment_button = QPushButton("Save")
        self.save_comment_button.clicked.connect(self.save_comment)
        comment_row.addWidget(self.save_comment_button)
        layout.addLayout(comment_row)

        layout.addWidget(section("Documents"))
        document_row = QHBoxLayout()
        self.traveler = QPushButton("Traveler")
        self.traveler.clicked.connect(lambda: self.open_document(TRAVELERS))
        self.drawing = QPushButton("Drawing")
        self.drawing.clicked.connect(lambda: self.open_document(DRAWINGS))
        reload_documents = QPushButton("Reload")
        reload_documents.setToolTip("Look for new files in the document folder.")
        reload_documents.clicked.connect(self.reload_documents)
        for button in (self.traveler, self.drawing, reload_documents):
            document_row.addWidget(button)
        document_row.addStretch()
        layout.addLayout(document_row)
        self.document_list = QListWidget()
        self.document_list.setAccessibleName("Documents")
        self.document_list.setMaximumHeight(130)
        self.document_list.itemDoubleClicked.connect(lambda item: self._open(item.data(Qt.ItemDataRole.UserRole)))
        layout.addWidget(self.document_list)
        self.document_notes = hint("")
        layout.addWidget(self.document_notes)

        layout.addWidget(section("History"))
        self.history = QListWidget()
        self.history.setAccessibleName("History")
        self.history.setWordWrap(True)
        self.history.setMaximumHeight(170)
        layout.addWidget(self.history)
        layout.addStretch()
        scroll.setWidget(body)

    @property
    def line_id(self) -> str | None:
        return None if self.card is None else self.card.row.line_id

    def show_card(self, card: BoardCard, *, reload_history: bool = False) -> None:
        same = card.row.line_id == self.line_id
        self.card = card
        row = card.row
        self.title.setText(f"{row.part_number} Rev {row.revision or '-'}")
        self.where.setText(where_text(card))
        text, _late = due_text(card, date.today())
        self.details.setText("\n".join(line for line in (
            f"{row.display_number} · {row.customer}",
            f"Component of {row.assembly_context}" if row.is_component_job else "",
            text, board_billing_text(card),
            f"{row.readiness} (informational)" if row.readiness else "",
            f"! {card.warning}" if card.warning else "",
        ) if line))
        self.route.clear()
        for index, step in enumerate(card.steps):
            item = QListWidgetItem(step_text(card, index))
            item.setData(Qt.ItemDataRole.UserRole, index)
            machine = assigned_machine(step, self.board.machines)
            if machine is not None:
                item.setToolTip(f"Machine: {machine.name}")
            self.route.addItem(item)
        if not self.route.count():
            self.route.addItem("No operations in this route.")
        if not same or self.comment.text() == self.comment_shown:
            self.comment_shown = row.comment or ""
            self.comment.setText(self.comment_shown)
        self.update_actions()
        if not same:
            self.pending_open = None
            self.history.clear()
            self.history.addItem("Loading...")
            self._show_documents()
            self.load()
        elif reload_history:
            self.load()

    def update_actions(self) -> None:
        card = self.card
        if card is None:
            return
        blocked = self.board.move_block(card)
        finish = finish_move(card)
        self.primary.setText(finish.label if finish else "Route finished" if card.steps else "No operations")
        self.primary.setEnabled(finish is not None and not blocked)
        self.primary.setToolTip(blocked)
        locked = self.board.write_block()
        self.comment.setReadOnly(bool(locked))
        self.comment.setToolTip(locked)
        self.save_comment_button.setEnabled(not locked and self.comment.text().strip() != self.comment_shown.strip())

    def _primary(self) -> None:
        move = None if self.card is None else finish_move(self.card)
        if move is not None:
            self.board.run_move(self.card, move)

    def _route_menu(self, position: QPoint) -> None:
        item = self.route.itemAt(position)
        card = self.card
        if item is None or card is None or item.data(Qt.ItemDataRole.UserRole) is None:
            return
        index = item.data(Qt.ItemDataRole.UserRole)
        move = finish_move(card, index)
        menu = QMenu(self)
        action = menu.addAction(move.label if move else "Finish through here")
        action.setEnabled(move is not None and move.finished > 0 and not self.board.move_block(card))
        action.triggered.connect(lambda: self.board.run_move(card, move))
        menu.exec(self.route.viewport().mapToGlobal(position))

    def save_comment(self) -> None:
        if self.card is not None and self.save_comment_button.isEnabled():
            self.board.save_comment(self.card, self.comment.text().strip())

    # -- extras --

    def load(self) -> None:
        card, client = self.card, self.board.client
        if card is None:
            return
        if client is None:
            self.history.clear()
            self.history.addItem("No workspace connected.")
            return
        if self.busy:
            self.reload_wanted = True
            return
        documents = card.row.line_id not in self.documents
        self.launch(
            lambda: load_extras(client, card, documents=documents), self._loaded, self._failed,
        )

    def _loaded(self, extras: CardExtras) -> None:
        if extras.documents is not None:
            self.documents[extras.line_id] = extras.documents
            self.document_errors.pop(extras.line_id, None)
        elif extras.documents_error:
            self.document_errors[extras.line_id] = extras.documents_error
        if self.reload_wanted or extras.line_id != self.line_id:
            self.reload_wanted = False
            self.load()
            return
        self.history.clear()
        self.history.addItems(extras.history or [extras.history_error or "No board history yet."])
        self._show_documents()
        if self.pending_open is not None and extras.line_id in self.documents | self.document_errors:
            categories, self.pending_open = self.pending_open, None
            self.open_document(categories)

    def _failed(self, error: Exception) -> None:
        self.reload_wanted = False
        self.history.clear()
        self.history.addItem(f"Could not load: {error}")

    def _show_documents(self) -> None:
        self.document_list.clear()
        line_id = self.line_id
        documents = self.documents.get(line_id)
        error = self.document_errors.get(line_id, "")
        if documents is None:
            self.document_notes.setText(f"Documents unavailable: {error}" if error else "Looking for documents...")
        else:
            for category, path in documents.files:
                item = QListWidgetItem(f"{category or 'Other'} · {path.name}")
                item.setData(Qt.ItemDataRole.UserRole, path)
                item.setToolTip(str(path))
                self.document_list.addItem(item)
            self.document_notes.setText("\n".join(documents.notes) or "Double-click a file to open it.")
        self.traveler.setEnabled(documents is None or documents.first(TRAVELERS) is not None)
        self.drawing.setEnabled(documents is None or documents.first(DRAWINGS) is not None)

    def reload_documents(self) -> None:
        if self.line_id is not None:
            self.documents.pop(self.line_id, None)
            self.document_errors.pop(self.line_id, None)
            self._show_documents()
            self.load()

    def open_document(self, categories: tuple[str, ...]) -> None:
        line_id = self.line_id
        if line_id is None:
            return
        if line_id in self.document_errors:
            self.board.notify(f"Documents unavailable: {self.document_errors[line_id]}", error=True)
            return
        documents = self.documents.get(line_id)
        if documents is None:
            self.pending_open = categories
            self.load()
            return
        path = documents.first(categories)
        if path is None:
            self.board.notify(NO_TRAVELER if categories == TRAVELERS else NO_DRAWING)
        else:
            self._open(path)

    def _open(self, path: Path) -> None:
        try:
            open_file(path)
        except (OSError, RuntimeError) as error:
            self.board.notify(f"Could not open {path.name}: {error}", error=True)


class KanbanBoard(RequestOwner, QWidget):
    """Work-center columns of cards, a details panel and an Undo bar."""

    dataChanged = Signal(object)  # (rows, board) read right after a successful change
    open_invoice = None
    open_job = None
    reloadRequested = Signal()
    displayChanged = Signal()
    # (text, error, timeout ms, Undo offered): also report Set Status moves in Master Schedule.
    messageShown = Signal(str, bool, int, bool)

    def __init__(self, client: ApiClient | None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.client = client
        self.display = None
        self.capacity_dialog = None
        self.stages: tuple[str, ...] = ()
        self.cards: list[BoardCard] = []
        self.machines: list = []
        self.orders: dict[str, OrderProgress] = {}
        self.shown: list[BoardCard] = []
        self.order: dict[str, int] = {}
        self.columns: dict[str, KanbanColumn] = {}
        self.card_widgets: dict[str, CardWidget] = {}
        self.groups: dict[tuple[str, str], PoGroup] = {}
        self.collapsed: set[str] = set()
        self.selected_id: str | None = None
        self.filter = ALL_CARDS
        # (line ids, move, where they were, title); a PO box move undoes every card it moved.
        self.last_move: tuple[tuple[str, ...], Move, str, str] | None = None
        self.history_stale: set[str] = set()
        self.dragging: BoardCard | None = None
        self.dragging_group: list[BoardCard] | None = None
        self.dropped: str | None = None
        self.invoice_dialog: QMessageBox | None = None
        self.scrolling: tuple[int, KanbanColumn | None, int] = (0, None, 0)
        self.auto_scroll = QTimer(self)
        self.auto_scroll.setInterval(30)
        self.auto_scroll.timeout.connect(self._auto_scroll)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(6)
        filters, self.filter_group = segmented(FILTERS, self.set_filter)
        self.read_only = ToggleSwitch("Read-only")
        self.read_only.setToolTip("Lock this board on this PC so cards and comments cannot be changed by mistake.")
        self.read_only.toggled.connect(self._update_actions)
        self.add_button = QPushButton("Add Work Center...")
        self.add_button.clicked.connect(self.add_work_center)
        self.display_button = QPushButton("Shop-floor Display...")
        self.display_button.clicked.connect(self.open_display)
        self.capacity_button = QPushButton("Machine Capacity...")
        self.capacity_button.clicked.connect(self.open_capacity)
        layout.addWidget(flow_row(filters, self.read_only, self.add_button, self.display_button, self.capacity_button))
        self.notice = hint("")
        layout.addWidget(self.notice)
        body = QHBoxLayout()
        body.setSpacing(0)
        self.area = QScrollArea()
        self.area.setWidgetResizable(True)
        self.area.setFrameShape(QFrame.Shape.NoFrame)
        self.area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.host = QWidget()
        self.host_layout = QHBoxLayout(self.host)
        self.host_layout.setContentsMargins(0, 0, 0, 0)
        self.host_layout.setSpacing(8)
        self.host_layout.addStretch()
        self.area.setWidget(self.host)
        body.addWidget(self.area, 1)
        # Clip the full-width panel as it slides in so its controls never squeeze or rewrap.
        self.panel_clip = QWidget()
        clip_layout = QHBoxLayout(self.panel_clip)
        clip_layout.setContentsMargins(0, 0, 0, 0)
        self.panel = CardPanel(self)
        clip_layout.addWidget(self.panel, alignment=Qt.AlignmentFlag.AlignLeft)
        self.panel_clip.hide()
        body.addWidget(self.panel_clip)
        self.panel_animation = SlideAnimation(self, 0, PANEL_WIDTH)
        self.panel_animation.valueChanged.connect(self._slide_panel)
        layout.addLayout(body, 1)
        self.undo_bar = UndoBar(self, self.area)
        for keys, slot in ((QKeySequence(QKeySequence.StandardKey.Undo), self.undo_last),
                           (QKeySequence(Qt.Key.Key_Escape), self.clear_selection)):
            shortcut = QShortcut(keys, self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(slot)
        self._update_actions()

    # -- data --

    def set_data(self, stages: tuple[str, ...], cards: list[BoardCard], machines: list,
                 orders: dict[str, OrderProgress] | None = None, *, defer_render: bool = False) -> None:
        """``orders`` gives each PO's line progress for group headers; by default it counts the cards."""
        self.stages, self.cards, self.machines = tuple(stages), list(cards), list(machines)
        if orders is None:
            lines: dict[str, list[ScheduleRow]] = {}
            for card in self.cards:
                lines.setdefault(card.row.purchase_order_id, []).append(card.row)
            orders = {order: OrderProgress.from_lines(rows) for order, rows in lines.items()}
        self.orders = orders
        self.order = {card.row.line_id: index for index, card in enumerate(self.cards)}
        if defer_render:
            # The independent Shop-floor Display can be visible while this board is hidden.
            today = date.today()
            self.shown = [card for card in self.cards if card_matches(card, self.filter, today)]
            self.displayChanged.emit()
            return
        self.render()

    def card_by_id(self, line_id: str | None) -> BoardCard | None:
        return next((card for card in self.cards if card.row.line_id == line_id), None)

    def set_filter(self, choice: str) -> None:
        self.filter = choice
        self.render()

    def render(self) -> None:
        today = date.today()
        paid_stage = paid_view_stage(self.stages)
        self.shown = [card for card in self.cards if card_matches(card, self.filter, today)]
        self._sync_columns()
        positions = {stage: column.scroll.verticalScrollBar().value() for stage, column in self.columns.items()}
        loads = station_loads(self.cards, self.stages)
        by_stage: dict[str, list[BoardCard]] = {}
        for card in self.shown:
            by_stage.setdefault(display_stage(card, paid_stage), []).append(card)
        self.card_widgets = {}
        self.groups = {}
        for stage, column in self.columns.items():
            column.clear_cards()
            here = by_stage.get(stage, [])
            grouped = stage in GROUP_STAGES or stage == paid_stage
            for entry in po_groups(here) if grouped else [[card] for card in here]:
                widgets = [self._card_widget(card, today) for card in entry]
                if len(entry) == 1:
                    column.add_card(widgets[0])
                    continue
                group = PoGroup(
                    self, entry, self.orders.get(entry[0].row.purchase_order_id), stage,
                    draggable=stage != paid_stage,
                )
                for widget in widgets:
                    group.add_card(widget)
                column.add_card(group)
                self.groups[(stage, group.purchase_order_id)] = group
            if stage in self.stages:
                column.set_load(len(here), loads[stage], self.machines, today)
            else:
                column.header.set_count(len(here))
            column.set_collapsed(stage in self.collapsed)
        QTimer.singleShot(0, lambda: self._restore_scroll(positions))
        late = sum(card_matches(card, LATE, today) for card in self.cards)
        review = sum(not card.route_ready for card in self.cards)
        self.notice.setText(
            f"{len(self.shown)} of {len(self.cards)} cards shown | {late} late | {review} need route review. "
            "Drag a card onto its next work center (dashed outline) to finish the current operation; "
            "drop it anywhere else to move it without finishing work. Same-PO cards are grouped in "
            "Complete, Invoiced, Delivered and Paid. Right-click a card for more."
        )
        selected = self.card_by_id(self.selected_id)
        if selected is None:
            self.clear_selection()
        else:
            self.panel.show_card(selected, reload_history=self.selected_id in self.history_stale)
        self.history_stale.clear()
        self._update_actions()
        self.displayChanged.emit()

    def show_unavailable(self, text: str, *, defer_render: bool = False) -> None:
        self.set_data((), [], [], defer_render=defer_render)
        self.notice.setText(text)

    def _card_widget(self, card: BoardCard, today: date) -> CardWidget:
        widget = CardWidget(self, card, self.machines, today)
        widget.set_selected(card.row.line_id == self.selected_id)
        self.card_widgets[card.row.line_id] = widget
        return widget

    def _sync_columns(self) -> None:
        paid_stage = paid_view_stage(self.stages)
        stages = (*self.stages, paid_stage) if self.stages else ()
        if tuple(self.columns) == stages:
            return
        for column in self.columns.values():
            self.host_layout.removeWidget(column)
        columns = {}
        for stage in stages:
            column = self.columns.pop(stage, None)
            columns[stage] = (
                KanbanColumn(self, stage, display_only=stage == paid_stage) if column is None else column
            )
        for column in self.columns.values():
            column.hide()
            column.deleteLater()
        self.columns = columns
        for index, column in enumerate(columns.values()):
            self.host_layout.insertWidget(index, column)

    def _restore_scroll(self, positions: dict[str, int]) -> None:
        for stage, value in positions.items():
            column = self.columns.get(stage)
            if column is not None and isValid(column):
                column.scroll.verticalScrollBar().setValue(value)

    def toggle_column(self, stage: str) -> None:
        self.collapsed ^= {stage}
        column = self.columns.get(stage)
        if column is not None:
            column.set_collapsed(stage in self.collapsed)

    # -- selection --

    def _slide_panel(self, width: int) -> None:
        previous_width = self.area.viewport().width()
        self.panel_clip.setFixedWidth(width)
        self.panel_clip.setVisible(width > 0)
        self.layout().activate()
        self._reveal_selected_column(previous_width)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.panel.isVisible() and event.size().width() < event.oldSize().width():
            self._reveal_selected_column(event.oldSize().width() - self.panel_clip.width())

    def _reveal_selected_column(self, previous_width: int | None = None) -> None:
        widget = self.card_widgets.get(self.selected_id)
        if widget is None or self.dragging is not None or self.dragging_group is not None:
            return
        for column in self.columns.values():
            if column.isAncestorOf(widget):
                # Follow a shrinking viewport, but don't pull the user back after they scroll away.
                left = column.mapTo(self.area.viewport(), QPoint()).x()
                if previous_width is None or 0 <= left <= previous_width - column.width():
                    self.area.ensureWidgetVisible(column, 0, 0)
                break

    def select(self, line_id: str) -> None:
        card = self.card_by_id(line_id)
        if card is None:
            return
        opening = self.selected_id is None
        if line_id != self.selected_id:
            previous = self.card_widgets.get(self.selected_id)
            if previous is not None:
                previous.set_selected(False)
            self.selected_id = line_id
            widget = self.card_widgets.get(line_id)
            if widget is not None:
                widget.set_selected(True)
            self.panel.show_card(card)
        self._reveal_selected_column()
        if opening:
            self.panel_animation.set_expanded(True, animate=self.isVisible())

    def clear_selection(self) -> None:
        if self.selected_id is None:
            return
        widget = self.card_widgets.get(self.selected_id)
        if widget is not None:
            widget.set_selected(False)
        self.selected_id = None
        self.panel.card = None
        self.panel_animation.set_expanded(False, animate=self.isVisible())

    # -- permissions --

    def write_block(self) -> str:
        if self.client is None:
            return "No workspace connected."
        if self.read_only.isChecked():
            return "The board is read-only. Turn off Read-only to make changes."
        if self.busy:
            return "Wait for the current save or refresh to finish."
        return ""

    def move_block(self, card: BoardCard) -> str:
        if blocked := self.write_block():
            return blocked
        if card.row.closed:
            return "This PO line is closed, so its card cannot move."
        return "" if card.route_ready else card.warning or REVIEW_ROUTE

    def _update_actions(self) -> None:
        self.add_button.setEnabled(self.client is not None and not self.read_only.isChecked() and not self.busy)
        self.display_button.setEnabled(self.client is not None and bool(self.stages))
        self.capacity_button.setEnabled(
            self.client is not None and bool(self.stages) and not self.read_only.isChecked() and not self.busy
        )
        self.capacity_button.setToolTip(
            "Turn off Read-only to edit capacity." if self.read_only.isChecked() else ""
        )
        self.panel.update_actions()

    def open_display(self) -> None:
        if not self.display_button.isEnabled():
            return
        if self.display is None or not isValid(self.display):
            from .shop_floor_display import ShopFloorDisplay

            self.display = ShopFloorDisplay(self)
        self.display.show()
        self.display.raise_()
        self.display.activateWindow()

    def open_capacity(self) -> None:
        if not self.capacity_button.isEnabled():
            return
        if self.capacity_dialog is None or not isValid(self.capacity_dialog):
            from .machine_capacity import MachineCapacityDialog

            self.capacity_dialog = MachineCapacityDialog(self, self.client, self.stages, self.reloadRequested.emit)
            self.capacity_dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.capacity_dialog.open()

    def notify(self, text: str, *, error: bool = False) -> None:
        self._message(text, error=error, timeout=0 if error else MESSAGE_MS)

    def _message(self, text: str, *, error: bool = False, timeout: int = MESSAGE_MS,
                 undo: Callable[[], None] | None = None) -> None:
        self.undo_bar.show_message(text, error=error, timeout=timeout, undo=undo)
        self.messageShown.emit(text, error, timeout, undo is not None)

    def invoice_needed(self, cards: list[BoardCard], station: str) -> None:
        """Explain that ``cards`` stay put until their invoices are saved, and point to Invoice Builder."""
        if self.invoice_dialog is not None and isValid(self.invoice_dialog):
            self.invoice_dialog.close()
            self.invoice_dialog.deleteLater()
        where = cards[0].location
        box = QMessageBox(QMessageBox.Icon.Information, "Invoice needed", invoice_needed_text(cards, station),
                          QMessageBox.StandardButton.NoButton, self)
        box.setInformativeText(
            f"{'These cards stay' if len(cards) > 1 else 'The card stays'} in {where}. Save an invoice for "
            f"the full ordered quantity, refresh the board, then move {'them' if len(cards) > 1 else 'it'} "
            f"to {station} again."
        )
        builder = box.addButton("Open Invoice Builder", QMessageBox.ButtonRole.ActionRole)
        builder.setEnabled(self.open_invoice is not None)
        if self.open_invoice is not None:
            row = cards[0].row
            builder.clicked.connect(lambda: self.open_invoice(row.purchase_order_id, row.line_id))
        else:
            builder.setToolTip("Invoice Builder is not available in this workspace.")
        box.addButton(QMessageBox.StandardButton.Close)
        self.invoice_dialog = box
        box.open()

    # -- dragging --

    def start_drag(self, widget: CardWidget, hot_spot: QPoint) -> None:
        card = widget.card
        if blocked := self.move_block(card):
            self.notify(blocked)
            return
        self.dragging = card
        self._drag(widget, CARD_MIME, card.row.line_id, hot_spot)
        if self.dropped is not None:
            self.drop_card(card.row.line_id, self.dropped)

    def start_group_drag(self, group: PoGroup, hot_spot: QPoint) -> None:
        if blocked := self.write_block():
            self.notify(blocked)
            return
        line_ids = group.line_ids
        self.dragging_group = group.cards
        self._drag(group, GROUP_MIME, group.purchase_order_id, hot_spot)
        if self.dropped is not None:
            self.drop_group(line_ids, self.dropped)

    def _drag(self, widget: QWidget, kind: str, key: str, hot_spot: QPoint) -> None:
        self.dropped = None
        self._highlight(None)
        mime = QMimeData()
        mime.setData(kind, key.encode("utf-8"))
        drag = QDrag(widget)
        drag.setMimeData(mime)
        drag.setPixmap(widget.grab())
        drag.setHotSpot(hot_spot)
        effect = QGraphicsOpacityEffect(widget)
        effect.setOpacity(0.35)
        widget.setGraphicsEffect(effect)
        try:
            drag.exec(Qt.DropAction.MoveAction)
        finally:
            self.dragging = self.dragging_group = None
            self.auto_scroll.stop()
            self._highlight(None, clear=True)
            if isValid(widget):
                widget.setGraphicsEffect(None)

    def accepts(self, mime: QMimeData, stage: str, *, display_only: bool = False) -> bool:
        if display_only:
            return False
        if self.dragging_group is not None:
            return (mime.hasFormat(GROUP_MIME) and stage in INVOICE_STAGES
                    and stage != self.dragging_group[0].location)
        return self.dragging is not None and mime.hasFormat(CARD_MIME) and stage in self.stages

    def drag_over(self, column: KanbanColumn | None) -> None:
        self._highlight(column)

    def _highlight(self, hover: KanbanColumn | None, *, clear: bool = False) -> None:
        card = self.dragging
        if clear:
            target = None
        elif self.dragging_group is not None:
            current = self.dragging_group[0].location
            target = next((stage for stage in INVOICE_STAGES if stage != current), INVOICE_STAGES[0])
        else:
            target = card.next_location if card is not None and card.can_advance else None
        for stage, column in self.columns.items():
            state = "" if clear else "hover" if column is hover else "next" if stage == target else ""
            set_style_property(column, "drop", state)

    def drag_moved(self, column: KanbanColumn, position: QPoint) -> None:
        point = column.mapToGlobal(position)
        view = self.area.viewport()
        x = view.mapFromGlobal(point).x()
        dx = -20 if x < 48 else 20 if x > view.width() - 48 else 0
        dy = 0
        if not column.collapsed:
            inner = column.scroll.viewport()
            y = inner.mapFromGlobal(point).y()
            dy = -14 if y < 32 else 14 if y > inner.height() - 32 else 0
        self.scrolling = (dx, column, dy)
        if dx or dy:
            self.auto_scroll.start()
        else:
            self.auto_scroll.stop()

    def _auto_scroll(self) -> None:
        dx, column, dy = self.scrolling
        if dx:
            bar = self.area.horizontalScrollBar()
            bar.setValue(bar.value() + dx)
        if dy and column is not None and isValid(column):
            bar = column.scroll.verticalScrollBar()
            bar.setValue(bar.value() + dy)

    def drop_card(self, line_id: str, stage: str) -> None:
        card = self.card_by_id(line_id)
        if card is not None:
            self.move_card_to(card, stage)

    def move_card_to(self, card: BoardCard, stage: str) -> None:
        """Set Status can move a card even when the Shop Board filters hide it."""
        if blocked := self.move_block(card):
            self.notify(blocked)
            return
        moves, reason = drop_choices(card, stage)
        if not moves:
            if needs_invoice(card, stage):
                self.invoice_needed([card], stage)
            elif reason:
                self.notify(reason, error=True)
            return
        move = moves[0] if len(moves) == 1 and moves[0].finished <= 1 else self.choose_move(card, moves)
        if move is not None:
            self.run_move(card, move)

    def drop_group(self, line_ids: list[str], stage: str) -> None:
        """Move a PO box's cards to ``stage``; lines still missing invoices stay and are listed."""
        if blocked := self.write_block():
            self.notify(blocked)
            return
        movable, uncovered, refused = [], [], []
        for card in filter(None, map(self.card_by_id, line_ids)):
            reason = self.move_block(card) or relocate_block(card, stage)
            if not reason:
                movable.append(card)
            elif needs_invoice(card, stage) and not self.move_block(card):
                uncovered.append(card)
            else:
                refused.append(f"{self.title(card)}: {reason}")
        if uncovered:
            self.invoice_needed(uncovered, stage)
        if movable:
            self.run_group_move(movable, stage, refused)
        elif refused:
            self.notify("\n".join(refused), error=True)

    def choose_move(self, card: BoardCard, moves: list[Move]) -> Move | None:
        menu = QMenu(self)
        menu.addSection(f"{card.row.part_number}: {card.location} → {moves[0].station}")
        actions = {menu.addAction(move.label): move for move in moves}
        menu.addAction("Cancel")
        return actions.get(menu.exec(QCursor.pos()))

    # -- changes --

    def _write(self, action: Callable[[], None], saving: str, saved: Callable[[], None]) -> bool:
        if self.client is None or self.busy:
            return False
        client = self.client

        def work() -> tuple[list[ScheduleRow], Board]:
            action()
            return read_board(client)

        def finished(data) -> None:
            saved()
            self.dataChanged.emit(data)

        # Undo only ever reverses the latest change; anything saved after a move replaces it.
        self.last_move = None
        self.launch(work, finished, self._failed)
        self._message(saving, timeout=0)
        self._update_actions()
        return True

    def _failed(self, error: Exception) -> None:
        self.notify(str(error), error=True)
        self._update_actions()
        self.reloadRequested.emit()

    @staticmethod
    def title(card: BoardCard) -> str:
        return f"{card.row.part_number} Rev {card.row.revision or '-'}"

    def run_move(self, card: BoardCard, move: Move) -> None:
        # Reopening fixes a mistake, so it is allowed even when the route itself needs review.
        if blocked := (self.write_block() if move.kind == "reopen" else self.move_block(card)):
            self.notify(blocked)
            return
        saw, inspection = card.production_count_steps(move.finished)
        if not saw and not inspection:
            self._save_move(card, move)
            return
        client = self.client

        def offer(target: LinkedCounts | None) -> None:
            self._update_actions()
            if blocked := self.move_block(card):
                self.notify(blocked)
                return
            if target is None:
                self._save_move(card, move, note="No linked inspection workbook; no counts recorded.")
                return
            finish = inspection and target.counts.finished_pieces is None
            if not finish and not (saw and target.counts.parts_cut is None):
                self._save_move(card, move)
                return
            dialog = CountDialog(
                self, f"PO {card.row.display_number} - {self.title(card)}", target.counts, finish=finish, board=True,
            )
            accepted = dialog.exec()
            dialog.deleteLater()
            if not accepted:
                self.notify("Move cancelled.")
                return
            if dialog.result is None:
                self._save_move(card, move, note="Count entry skipped.")
                return
            save_counts = partial(
                update_production_counts, target.path, dialog.result,
                expected_signature=target.signature, line_id=target.line_id,
            )
            self._save_move(card, move, save_counts=save_counts, note="Counts saved. Undo moves the card only.")

        def unavailable(error: Exception) -> None:
            self._update_actions()
            if QMessageBox.question(
                self, "Stock and Scrap", f"Could not check inspection counts:\n{error}\n\n"
                "Skip count entry and finish the operation?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            ) == QMessageBox.StandardButton.Yes:
                self._save_move(card, move, note="Count entry skipped.")
            else:
                self.notify("Move cancelled.")

        self.launch(lambda: linked_counts(client, card.row), offer, unavailable)
        self._message(f"Checking inspection counts for {self.title(card)}...", timeout=0)
        self._update_actions()

    def _save_move(
        self, card: BoardCard, move: Move, *, save_counts: Callable[[], None] | None = None, note: str = "",
    ) -> None:
        if blocked := self.write_block():
            self.notify(blocked)
            return
        line_id, previous, title = card.row.line_id, card.location, self.title(card)
        store = RemoteBoardStore(self.client)

        def write() -> None:
            if save_counts:
                save_counts()
            try:
                apply_move(store, card, move)
            except (DatabaseError, ValueError, OSError) as error:
                if save_counts:
                    raise RuntimeError(f"Counts saved, but the board move was not confirmed: {error}") from error
                raise

        def saved() -> None:
            self.last_move = ((line_id,), move, previous, title)
            self.history_stale.add(line_id)
            text = f"{title}: {move.done_text}" + (f". {note}" if note else "")
            self._message(text, timeout=UNDO_MS, undo=self.undo_last)

        if self._write(write, f"Saving {title}: {move.label}...", saved):
            self._show_moved(line_id, move.station)

    def run_group_move(self, cards: list[BoardCard], stage: str, refused: Sequence[str] = ()) -> None:
        """Relocate each card in turn; a refused card does not stop the rest, and Undo moves back only the moved."""
        row, previous = cards[0].row, cards[0].location
        title = f"PO {row.display_number}"
        store = RemoteBoardStore(self.client)
        moved: list[str] = []
        failed = list(refused)

        def action() -> None:
            for card in cards:
                try:
                    store.relocate(card, stage)
                except (DatabaseError, ValueError, OSError) as error:
                    failed.append(f"{self.title(card)}: {error}")
                else:
                    moved.append(card.row.line_id)

        def saved() -> None:
            problems = "\n".join(failed)
            if not moved:
                self.notify(problems or f"{title}: nothing moved.", error=True)
                return
            count = f"{len(moved)} card{'s' if len(moved) != 1 else ''}"
            move = Move("relocate", stage, f"Move {count} to {stage}", f"Moved {count} to {stage}")
            self.last_move = (tuple(moved), move, previous, title)
            self.history_stale.update(moved)
            text = f"{title}: {move.done_text}" + (f"\nNot moved:\n{problems}" if problems else "")
            self._message(text, error=bool(problems), timeout=UNDO_MS, undo=self.undo_last)

        if self._write(action, f"Saving {title}: moving {len(cards)} cards to {stage}...", saved):
            group = self.groups.get((previous, row.purchase_order_id))
            if group is not None:
                group.setEnabled(False)

    def _show_moved(self, line_id: str, station: str) -> None:
        widget, column = self.card_widgets.get(line_id), self.columns.get(station)
        if widget is None or column is None or widget.card.location == station:
            return
        holder = widget.parentWidget()
        if holder is not None and holder.layout() is not None:
            holder.layout().removeWidget(widget)
        column.place(widget, self.order)
        widget.setEnabled(False)

    def undo_last(self) -> None:
        if self.last_move is None or self.write_block():
            return
        line_ids, move, previous, title = self.last_move
        store = RemoteBoardStore(self.client)

        def undo() -> None:
            for line_id in line_ids:
                undo_move(store, line_id, move, previous)

        def saved() -> None:
            self.history_stale.update(line_ids)
            self._message(f"{title}: undone ({move.done_text})")

        self._write(undo, f"Undoing {title}...", saved)

    def reopen_last(self, card: BoardCard) -> None:
        move = reopen_move(card)
        if move is not None:
            self.run_move(card, move)

    def move_only(self, card: BoardCard, stage: str) -> None:
        if needs_invoice(card, stage):
            self.invoice_needed([card], stage)
        else:
            self.run_move(card, relocate_move(stage))

    def assign_machine(self, card: BoardCard, index: int, machine) -> None:
        if blocked := self.move_block(card):
            self.notify(blocked)
            return
        store = RemoteBoardStore(self.client)
        name = machine.name if machine else "any machine"
        step = card.steps[index]
        self._write(
            lambda: store.assign_machines(card, {index: machine.entity_id if machine else ""}),
            f"Assigning Op {step.operation_number} to {name}...",
            lambda: self.notify(f"{self.title(card)}: Op {step.operation_number} will run on {name}."),
        )

    def save_comment(self, card: BoardCard, comment: str) -> None:
        if blocked := self.write_block():
            self.notify(blocked)
            return
        client, title = self.client, self.title(card)
        self._write(
            lambda: client.set_master_schedule_comment(card.row.line_id, comment),
            f"Saving the comment for {title}...", lambda: self.notify(f"{title}: comment saved."),
        )

    def save_manual_status(self, row: ScheduleRow, status: str) -> None:
        """Set or clear (``""``) the blanket-balance override; it saves like a board change so both views reload."""
        if blocked := self.write_block():
            self.notify(blocked)
            return
        client, expected = self.client, row.manual_status
        title = f"{row.part_number} Rev {row.revision or '-'}"
        shown = status or "Automatic (follows the board)"
        self._write(
            lambda: client.set_master_schedule_status(row.line_id, status, expected=expected),
            f"Saving the status for {title}...", lambda: self.notify(f"{title}: status set to {shown}."),
        )

    def add_work_center(self) -> None:
        if blocked := self.write_block():
            self.notify(blocked)
            return
        name, accepted = QInputDialog.getText(
            self, "Add Work Center", "New work center name (added before Complete):",
        )
        if accepted and name.strip():
            self.save_work_center(name.strip())

    def review_route(self, card: BoardCard) -> None:
        if blocked := self.write_block():
            self.notify(blocked)
            return
        store = RemoteBoardStore(self.client)

        def proposed(result):
            self._update_actions()
            source, proposal, warning = result
            if warning:
                self.notify(warning, error=True)
                return
            steps = card.steps if card.reviewed and source == card.source else proposal
            route = self.choose_route(card, steps)
            if route is None:
                return
            if card.reviewed and QMessageBox.question(
                self, "Reset Progress", "Replace the reviewed route and reset all progress to New? History is kept.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return
            self._write(lambda: store.review(card, source, route), "Saving reviewed route...",
                        lambda: self.notify(f"{self.title(card)}: route saved."))

        self.launch(lambda: store.proposal(card), proposed, self._failed)
        self._update_actions()

    def choose_route(self, card: BoardCard, steps: list[BoardStep]) -> list[BoardStep] | None:
        dialog = QDialog(self)
        dialog.setWindowTitle(f"Review Route - {card.row.part_number}")
        dialog.resize(860, 460)
        form = QFormLayout(dialog)
        form.addRow(hint("Blank minutes = unknown. Saving freezes the route and resets progress to New. "
                         "The saved traveler does not change."))
        view = table(["Op", "Operation", "Work Center", "Machine", "Min / Piece", "Description"])
        form.addRow(view)
        view.setRowCount(len(steps))
        fields = []

        def machines(name, combo):
            combo.clear()
            combo.addItem("(any)", "")
            for machine in station_machines(self.machines, name):
                combo.addItem(machine.name, machine.entity_id)
            combo.setEnabled(combo.count() > 2)

        for i, step in enumerate(steps):
            for column, value in ((0, step.operation_number), (1, step.op_type), (5, step.description)):
                view.setItem(i, column, QTableWidgetItem(str(value)))
            station, machine = QComboBox(), QComboBox()
            station.addItems(["", *(name for name in self.stages if name not in FIXED_STAGES)])
            station.setCurrentText(step.station)
            station.currentTextChanged.connect(lambda name, combo=machine: machines(name, combo))
            machines(step.station, machine)
            machine.setCurrentIndex(max(0, machine.findData(step.machine_id)))
            minutes = QLineEdit("" if step.minutes_each is None else str(step.minutes_each))
            fields.append((station, machine, minutes))
            for column, control in enumerate(fields[-1], 2):
                view.setCellWidget(i, column, control)
        add_buttons(dialog, form)
        while dialog.exec():
            try:
                return [replace(step, station=station.currentText(), minutes_each=estimated_minutes(minutes.text()),
                                machine_id=machine.currentData() if machine.isEnabled() else "")
                        for step, (station, machine, minutes) in zip(steps, fields)]
            except ValueError as error:
                QMessageBox.warning(self, "Review Route", str(error))
        return None

    def save_work_center(self, name: str) -> None:
        store = RemoteBoardStore(self.client)
        self._write(lambda: store.add_station(name), f"Adding work center {name}...",
                    lambda: self.notify(f"Added work center {name}."))

    # -- card menu --

    def card_menu(self, card: BoardCard, position: QPoint) -> None:
        blocked = self.move_block(card)
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        finish = finish_move(card)
        action = menu.addAction(finish.label if finish else "Route finished")
        action.setEnabled(finish is not None and not blocked)
        action.setToolTip(blocked)
        action.triggered.connect(lambda: self.run_move(card, finish))
        if finish is not None and card.location == card.current.station and card.current_index + 1 < len(card.steps):
            through = menu.addMenu("Finish through")
            through.setEnabled(not blocked)
            for last in range(card.current_index + 1, len(card.steps)):
                move = finish_move(card, last)
                step = card.steps[last]
                item = through.addAction(f"Op {step.operation_number} {step.op_type} → {move.station}")
                item.triggered.connect(lambda _checked=False, chosen=move: self.run_move(card, chosen))
        move_only = menu.addMenu("Move only to")
        move_only.setToolTipsVisible(True)
        move_only.setEnabled(not blocked)
        for stage in self.stages:
            if stage == card.location:
                continue
            reason = relocate_block(card, stage)
            item = move_only.addAction(stage)
            # Missing invoices open the Invoice needed prompt instead of a dead menu entry.
            item.setEnabled(not reason or needs_invoice(card, stage))
            item.setToolTip(reason)
            item.triggered.connect(lambda _checked=False, target=stage: self.move_only(card, target))
        reopen = reopen_move(card)
        item = menu.addAction(reopen.label if reopen else "Reopen last operation")
        item.setEnabled(reopen is not None and not self.write_block() and not card.row.closed)
        item.triggered.connect(lambda: self.reopen_last(card))
        current = card.current
        if current is not None and has_machine_choice(self.machines, current.station):
            machines = menu.addMenu(f"Op {current.operation_number} machine")
            machines.setEnabled(not blocked)
            chosen = assigned_machine(current, self.machines)
            for machine in (None, *station_machines(self.machines, current.station)):
                item = machines.addAction(machine.name if machine else "Any machine (unassigned)")
                item.setCheckable(True)
                item.setChecked((chosen.entity_id if chosen else "") == (machine.entity_id if machine else ""))
                item.triggered.connect(
                    lambda _checked=False, target=machine: self.assign_machine(card, card.current_index, target)
                )
        menu.addSeparator()
        menu.addAction("Open Traveler").triggered.connect(lambda: self.panel.open_document(TRAVELERS))
        menu.addAction("Open Drawing").triggered.connect(lambda: self.panel.open_document(DRAWINGS))
        tag = menu.addAction("Print Job Tag...")
        tag_block = job_tag_block(card) or ("" if self.client is not None else "No workspace connected.")
        tag.setEnabled(not tag_block)
        tag.setToolTip(tag_block)
        tag.triggered.connect(lambda: self.print_job_tag(card))
        menu.addSeparator()
        review = menu.addAction("Review Route...", lambda: self.review_route(card))
        review.setEnabled(not self.write_block() and not card.row.closed)
        job = menu.addAction("Job Builder...")
        job.setEnabled(self.open_job is not None and not card.row.is_component_job)
        if self.open_job:
            job.triggered.connect(lambda: self.open_job(card.row.purchase_order_id, card.row.line_id))
        menu.exec(position)

    def print_job_tag(self, card: BoardCard) -> None:
        """Make the line's packing label (Invoice Builder's layout) and open its Downloads folder."""
        client, row = self.client, card.row
        if client is None or job_tag_block(card):
            return
        if self.busy:
            self.notify("Wait for the current save or refresh to finish.")
            return
        quantity, accepted = QInputDialog.getInt(
            self, "Print Job Tag", f"Quantity on the tag for {self.title(card)}:", row.quantity, 1, 1_000_000,
        )
        if not accepted:
            return

        def make_tag() -> Path:
            order = client.purchase_order(row.purchase_order_id)
            if order is None:
                raise ValueError("The purchase order no longer exists.")
            return generate_job_tag_images(order, row.line_id, quantity, company=client.company_profile())

        def made(folder: Path) -> None:
            self.notify(f"Job tag saved to {folder}.")
            open_local_or_alert(self, "Print Job Tag", folder)

        self.launch(make_tag, made, lambda error: self.notify(f"Job tag not saved: {error}", error=True))
        self._message("Making the job tag...", timeout=0)
