"""Part Builder's own tooling-churn breakdowns, one per operation type."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass

from PySide6.QtWidgets import QComboBox, QHBoxLayout, QInputDialog, QLabel, QPushButton, QWidget

from erp_api.client import ApiClient, RemoteToolingStore
from part_builder.part_model import PartBuild
from tooling_library.churn import ChurnProfile
from tooling_library.model import ToolItem

from .flow_layout import flow_row
from .tooling_churn import ChurnProfileDialog
from .tooling_widgets import ToolForm, confirm, fill_table, selected_id, tool_table
from .widgets import hint


@dataclass
class ChurnContext:
    profiles: list[ChurnProfile]
    items: dict[str, ToolItem]
    custom_types: dict[str, bool]


def load_churn_context(client: ApiClient) -> ChurnContext:
    store = RemoteToolingStore(client)
    return ChurnContext(store.profiles(), store.items(), store.custom_types())


def same_type(left: str, right: str) -> bool:
    return left.strip().casefold() == right.strip().casefold()


class PartChurnDialog(ToolForm):
    """List one breakdown per op type; each opens the shared wear-line editor in part mode."""

    def __init__(self, parent: QWidget, client: ApiClient, build: PartBuild, context: ChurnContext) -> None:
        super().__init__(parent, "Part Tooling Churn", 820, 520)
        self.client = client
        self.build = build
        self.context = context
        self.breakdowns = [deepcopy(profile) for profile in build.tooling_churn]
        self.result: list[ChurnProfile] | None = None
        self.body.addWidget(hint("Percentages use Part Builder's summed minutes for each operation type, across all setups."))
        self.body.addWidget(hint(
            "Wear costs are separate Other Charges with no extra markup. "
            "Do not also include the same wear allowance in a manual expense or shop rate."
        ))
        types = sorted({
            "Mill", "Turn", *(line.op_type.strip() for line in build.operation_lines if line.op_type.strip()),
            *(profile.op_type for profile in context.profiles),
        }, key=str.casefold)
        row = QHBoxLayout()
        row.addWidget(QLabel("Operation type"))
        self.op_type = QComboBox()
        self.op_type.setAccessibleName("Operation type")
        self.op_type.addItems(types)
        row.addWidget(self.op_type)
        row.addWidget(QPushButton("Add Breakdown", clicked=self.add))
        row.addStretch(1)
        self.body.addLayout(row)
        self.view = tool_table(("Operation type", 180), ("Part min", 90), ("% assigned", 100), ("Cost", 100))
        self.view.setMinimumHeight(180)
        self.view.doubleClicked.connect(lambda _index: self.edit())
        self.body.addWidget(self.view, 1)
        self.body.addWidget(flow_row(
            QPushButton("Edit Breakdown...", clicked=self.edit), QPushButton("Remove Breakdown", clicked=self.remove),
            QPushButton("Apply Profile Copy...", clicked=self.apply_profile),
        ))
        self.body.addWidget(hint("Create reusable profiles in Tooling Library > Tooling Churn."))
        self.add_buttons("Apply to Part")
        self.render()

    def minutes(self, op_type: str) -> float:
        return self.build.minutes_for_type(op_type)

    def render(self, select: str = "") -> None:
        rows = []
        for profile in self.breakdowns:
            try:
                minutes = self.minutes(profile.op_type)
                cost = f"{profile.cost(minutes):.4f}"
                shown = f"{minutes:g}"
            except ValueError as error:
                shown, cost = "", str(error)
            rows.append((profile.entity_id, (profile.op_type, shown, f"{profile.assigned_percent():.2f}", cost)))
        fill_table(self.view, rows, [select] if select else None)

    def current(self) -> ChurnProfile | None:
        key = selected_id(self.view)
        return next((profile for profile in self.breakdowns if profile.entity_id == key), None)

    def add(self) -> None:
        op_type = self.op_type.currentText().strip()
        existing = next((profile for profile in self.breakdowns if same_type(profile.op_type, op_type)), None)
        if existing is None:
            existing = ChurnProfile(op_type=op_type)
            self.breakdowns.append(existing)
        self.render(existing.entity_id)

    def edit(self) -> None:
        profile = self.current()
        if profile is None:
            self.error.setText("Select a breakdown first.")
            return
        self.error.clear()
        editor = ChurnProfileDialog(
            self, items=self.context.items, profile=profile, custom_types=self.context.custom_types,
            store=RemoteToolingStore(self.client), part_minutes=self.minutes(profile.op_type),
        )
        if editor.exec():
            updated = editor.value()
            self.breakdowns[self.breakdowns.index(profile)] = updated
            self.render(updated.entity_id)
        editor.deleteLater()

    def remove(self) -> None:
        profile = self.current()
        if profile is not None and confirm(
            self, "Remove Breakdown", f"Remove this part's {profile.op_type} tooling breakdown?",
        ):
            self.breakdowns.remove(profile)
            self.render()

    def apply_profile(self) -> None:
        profile = self.current()
        if profile is None:
            self.error.setText("Select a breakdown first.")
            return
        choices = [saved for saved in self.context.profiles if same_type(saved.op_type, profile.op_type)]
        if not choices:
            self.error.setText(f"No saved {profile.op_type} profiles. Create one in Tooling Library > Tooling Churn.")
            return
        labels = [f"{saved.name} [{saved.entity_id[:8]}]" for saved in choices]
        label, ok = QInputDialog.getItem(self, "Apply Profile", "Reusable profile", labels, 0, False)
        if not ok:
            return
        if profile.lines and not confirm(self, "Apply Profile", "Replace this breakdown with a copy of the selected profile?"):
            return
        copy = deepcopy(choices[labels.index(label)])
        copy.op_type = profile.op_type
        self.breakdowns[self.breakdowns.index(profile)] = copy
        self.error.clear()
        self.render(copy.entity_id)

    def value(self) -> list[ChurnProfile]:
        candidate = deepcopy(self.build)
        candidate.tooling_churn = deepcopy(self.breakdowns)
        candidate.validate_tooling_churn()
        self.result = candidate.tooling_churn
        return self.result
