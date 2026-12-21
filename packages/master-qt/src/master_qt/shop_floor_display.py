"""Read-only, refreshable Shop Board display."""

from datetime import date

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from master_schedule.board_model import station_loads
from master_schedule.capacity import (
    MachineLoad, capacity_indicator, capacity_text, has_machine_choice, machine_indicator, machine_loads,
    station_machines,
)

from .kanban_board import display_stage, due_text, operation_text, paid_view_stage, where_text


class ShopFloorDisplay(QDialog):
    def __init__(self, board) -> None:
        super().__init__(board.window())
        self.board = board
        self.setWindowTitle("Shop-floor Display")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(1200, 700)
        layout = QVBoxLayout(self)
        controls = QHBoxLayout()
        controls.addWidget(QLabel("Work Center"))
        self.station = QComboBox()
        self.station.currentIndexChanged.connect(self.render)
        controls.addWidget(self.station)
        controls.addStretch()
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(board.reloadRequested.emit)
        controls.addWidget(refresh)
        self.fullscreen = QPushButton("Full Screen")
        self.fullscreen.clicked.connect(self.toggle_fullscreen)
        controls.addWidget(self.fullscreen)
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        controls.addWidget(close)
        layout.addLayout(controls)
        self.notice = QLabel()
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)
        self.area = QScrollArea()
        self.area.setWidgetResizable(True)
        layout.addWidget(self.area, 1)
        self.escape = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self.escape.activated.connect(self.escape_fullscreen)
        board.displayChanged.connect(self.render)
        board.messageShown.connect(self.message)
        self.render()

    def message(self, text: str, error: bool, _timeout: int, _undo: bool) -> None:
        if error:
            self.notice.setText(text)

    def toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()
        self.fullscreen.setText("Exit Full Screen" if self.isFullScreen() else "Full Screen")

    def escape_fullscreen(self) -> None:
        if self.isFullScreen():
            self.showNormal()
            self.fullscreen.setText("Full Screen")

    def render(self) -> None:
        board = self.board
        self.notice.clear()
        selected = self.station.currentText()
        paid = paid_view_stage(board.stages)
        stages = (*board.stages, paid) if board.stages else ()
        self.station.blockSignals(True)
        self.station.clear()
        self.station.addItems(["All work centers", *stages])
        self.station.setCurrentText(selected if selected in stages else "All work centers")
        self.station.blockSignals(False)
        host = QWidget()
        columns = QHBoxLayout(host)
        columns.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        today = date.today()
        loads = station_loads(board.cards, board.stages)
        machine_queues = machine_loads(board.cards, board.machines)
        for stage in stages:
            if self.station.currentText() not in ("All work centers", stage):
                continue
            column = QFrame()
            column.setFrameShape(QFrame.Shape.StyledPanel)
            column.setMinimumWidth(250)
            column.setMaximumWidth(320)
            content = QVBoxLayout(column)
            cards = [card for card in board.shown if display_stage(card, paid) == stage]
            heading = QLabel(f"{stage}  ·  {len(cards)} cards")
            heading.setStyleSheet("font-weight: bold;")
            content.addWidget(heading)
            if stage in loads:
                load = loads[stage]
                capacity = QLabel(
                    f"Here {load.here_minutes / 60:.1f} h | Upcoming {load.upcoming_minutes / 60:.1f} h\n"
                    f"Unknown ops: {load.here_unknown + load.upcoming_unknown}\n"
                    + capacity_text(board.machines, stage, today) + "\n"
                    + capacity_indicator(board.machines, stage, load).text
                )
                capacity.setWordWrap(True)
                content.addWidget(capacity)
                if has_machine_choice(board.machines, stage):
                    queues = machine_queues.get(stage, {})
                    for machine in station_machines(board.machines, stage):
                        content.addWidget(QLabel(machine_indicator(machine, queues.get(machine.entity_id, MachineLoad())).text))
                    unassigned = queues.get("")
                    if unassigned is not None and (unassigned.minutes or unassigned.unknown):
                        content.addWidget(QLabel(
                            f"Unassigned: {unassigned.minutes / 60:.1f} h + {unassigned.unknown} unknown"
                        ))
            for card in cards:
                frame = QFrame()
                frame.setFrameShape(QFrame.Shape.StyledPanel)
                body = QVBoxLayout(frame)
                title = QLabel(
                    f"PO {card.row.display_number} · Line {card.row.line_number}\n"
                    f"{card.row.part_number} Rev {card.row.revision or '-'}"
                )
                title.setWordWrap(True)
                body.addWidget(title)
                for text in (card.row.customer, due_text(card, today)[0],
                             operation_text(card, board.machines), where_text(card),
                             f"{sum(step.completed for step in card.steps)}/{len(card.steps)} operations finished",
                             card.row.readiness):
                    if not text:
                        continue
                    label = QLabel(text)
                    label.setWordWrap(True)
                    body.addWidget(label)
                if card.warning:
                    warning = QLabel(card.warning)
                    warning.setWordWrap(True)
                    body.addWidget(warning)
                content.addWidget(frame)
            content.addStretch()
            columns.addWidget(column)
        self.area.setWidget(host)
