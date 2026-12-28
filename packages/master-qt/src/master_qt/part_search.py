"""Saved build selection for the Job Pipeline."""

from collections.abc import Callable

from PySide6.QtCore import QEvent, QModelIndex, QObject, QPoint, Qt
from PySide6.QtGui import QAction, QKeyEvent, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView, QCompleter, QLabel, QLineEdit, QMenu, QMessageBox, QVBoxLayout, QWidget,
)

from part_builder.part_model import PartBuild
from qms_common.record_search import ranked_search

from .editing import BuilderPage, registry_search
from .flow_layout import flow_row, labelled
from .requests import RequestOwner
from .toggle_switch import ToggleSwitch
from .widgets import PART_COLUMNS, RecordPicker, hint

Summary = dict[str, str]
OpenPart = Callable[[str, str, str, str], None]
PART_LINK_ROLE = Qt.ItemDataRole.UserRole + 3


def bind_part_menu(view: QAbstractItemView, open_part: OpenPart | None) -> None:
    """Open the clicked row's (customer, part number, revision, build ID) from column zero."""
    if open_part is None:
        return

    def show_menu(position: QPoint) -> None:
        link = view.indexAt(position).siblingAtColumn(0).data(PART_LINK_ROLE)
        if not link:
            return
        menu = QMenu(view)
        menu.addAction("Open in Part Builder...", lambda: open_part(*link))
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(view.viewport().mapToGlobal(position))

    view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
    view.customContextMenuRequested.connect(show_menu)


def matching_parts(
    rows: list[Summary], text: str, customer: str | None, include_obsolete: bool,
    columns: tuple[tuple[str, str], ...] = PART_COLUMNS,
) -> tuple[list[Summary], bool]:
    return ranked_search(
        (row for row in rows
         if (include_obsolete or row.get("status") != "Obsolete")
         and (customer is None or row.get("customer", "").strip().casefold() == customer)),
        text, lambda row: (row.get(key) for _, key in columns),
    )


class PartPicker(RecordPicker):
    def __init__(
        self, parent: QWidget | None, summaries: list[Summary], *, customer: str = "",
        title: str = "Open Part Build", action: str = "Open", active_only: bool = False,
        obsolete: QAction | None = None, columns: tuple[tuple[str, str], ...] = PART_COLUMNS,
    ) -> None:
        self.active_only = active_only
        super().__init__(
            parent, summaries, title=title, action=action, columns=columns,
            customer_key="customer", customer=customer, remember="part_builds",
        )
        if obsolete is not None and self.include_obsolete is not None:
            self.include_obsolete.setChecked(obsolete.isChecked())
            self.include_obsolete.toggled.connect(obsolete.setChecked)

    def _add_filters(self, layout: QVBoxLayout) -> None:
        self.search = registry_search("Search all part fields")
        self.customer_filter = self._customer_combo()
        filters = [
            labelled(QLabel("Search"), self.search), labelled(QLabel("Customer"), self.customer_filter),
        ]
        self.include_obsolete: ToggleSwitch | None = None
        if not self.active_only:
            self.include_obsolete = ToggleSwitch("Include obsolete")
            self.include_obsolete.toggled.connect(self._populate)
            filters.append(self.include_obsolete)
        layout.addWidget(flow_row(*filters))
        self.match_hint = hint()
        layout.addWidget(self.match_hint)
        self.search.textChanged.connect(self._search_changed)
        self.customer_filter.currentIndexChanged.connect(self._populate)

    def _search_changed(self) -> None:
        self.table.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        self._populate()

    def _matching_summaries(self) -> list[Summary]:
        matches, suggested = matching_parts(
            self.summaries, self.search.text(), self.customer_filter.currentData(),
            self.include_obsolete is not None and self.include_obsolete.isChecked(), self.columns,
        )
        message = "No direct matches. Showing close suggestions only." if suggested else ""
        if not matches:
            message = "No part builds match these filters." if self.summaries else "No saved part builds."
        self.match_hint.setText(message)
        self.match_hint.setVisible(bool(message))
        return matches


class PartCompleter(RequestOwner, QCompleter):
    """Fetch on first edit, then rank locally until the user leaves the field."""

    def __init__(
        self, page: BuilderPage, editor: QLineEdit, customer: Callable[[], str],
        selected: Callable[[str], None], *, obsolete: QAction | None = None,
    ) -> None:
        super().__init__(editor)
        self.page = page
        self.editor = editor
        self.customer = customer
        self.obsolete = obsolete
        self.rows: list[Summary] | None = None
        self._query = ""
        self.items = QStandardItemModel(self)
        self.setModel(self.items)
        self.popup().setMinimumWidth(440)
        # Drive completion ourselves: highlighting a suggestion must not edit the current build.
        self.setWidget(editor)

        def activate(index: QModelIndex) -> None:
            self._reset()
            selected(index.data(Qt.ItemDataRole.UserRole))

        self.activated[QModelIndex].connect(activate)
        editor.textEdited.connect(self._typed)
        editor.editingFinished.connect(self._reset)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if isinstance(event, QKeyEvent) and event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            self._query = ""
        return super().eventFilter(watched, event)

    def _reset(self) -> None:
        self.rows = None
        self._query = ""

    def _typed(self, text: str) -> None:
        self._query = text.strip()
        client = self.page.client
        if client is None or not self._query:
            self.popup().hide()
            return
        if self.rows is None:
            include_obsolete = self.obsolete is not None
            self.launch(
                lambda: client.part_build_summaries(include_obsolete=include_obsolete),
                self._loaded, self._failed,
            )
        else:
            self._show_matches(self.rows)

    def _searching(self) -> bool:
        return bool(self._query) and self.editor.hasFocus() and self.editor.isModified()

    def _failed(self, error: Exception) -> None:
        if self._searching():
            self.page.notice.setText(f"Part suggestions unavailable: {error}")

    def _loaded(self, rows: list[Summary]) -> None:
        if self._searching():
            self.rows = rows
            self._show_matches(rows)

    def _show_matches(self, rows: list[Summary]) -> None:
        matches, suggested = matching_parts(
            rows, self._query, self.customer().strip().casefold() or None,
            self.obsolete is not None and self.obsolete.isChecked(),
        )
        self.items.clear()
        for row in matches[:50]:
            label = " | ".join(value for value in (
                f"{row['part_number']} Rev {row['revision'] or '-'}",
                "Obsolete" if row.get("status") == "Obsolete" else "", row["customer"], row.get("description"),
            ) if value)
            item = QStandardItem(f"Close suggestion: {label}" if suggested else label)
            item.setToolTip(item.text())
            item.setData(row["id"], Qt.ItemDataRole.UserRole)
            self.items.appendRow(item)
        if matches:
            self.complete()
        else:
            self.popup().hide()


def pick_active_part(page: BuilderPage, customer: str, stage: Callable[[PartBuild], None]) -> None:
    client = page.client
    if client is None:
        return

    def choose(rows: list[Summary]) -> None:
        key = PartPicker(
            page, rows, title="Load Part Build", customer=customer, active_only=True,
            columns=(*PART_COLUMNS, ("Updated", "updated_at")),
        ).choose()
        if key:
            load_active_part(page, key, stage)

    page.run(lambda: client.part_build_summaries(include_obsolete=False), choose)


def load_active_part(page: BuilderPage, key: str, stage: Callable[[PartBuild], None]) -> None:
    client = page.client
    if client is None:
        return

    def load() -> PartBuild:
        part = client.part_build(key)
        if part is None:
            raise ValueError("The selected part build no longer exists. Choose another part.")
        if part.is_obsolete:
            raise ValueError("This part build is obsolete. Choose an active saved part build.")
        return part

    page.run(load, stage)


def ask_to_switch_customer(page: QWidget, part: PartBuild, customer: str, record: str, blocked: str = "") -> bool:
    """Whether to switch this ``record`` (quote or PO) from ``customer`` to the customer of ``part``.

    A record links only its own customer's builds. ``blocked`` says why it cannot switch; the person is then
    only told why the part was not loaded.
    """
    message = (
        f"{part.part_number} Rev {part.revision or '-'} belongs to {part.customer}, "
        f"but this {record} is for {customer}."
    )
    if blocked:
        QMessageBox.information(
            page, "Load Part Build", f"{message} {blocked}\n\nChoose a part build for {customer} instead.",
        )
        return False
    return QMessageBox.question(
        page, "Load Part Build", f"{message}\n\nSwitch this {record} to {part.customer}?",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
    ) == QMessageBox.StandardButton.Yes
