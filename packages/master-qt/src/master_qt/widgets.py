"""Shared read-only tables, saved-record selection and small page helpers."""

from collections.abc import Callable, Iterator, Sequence

from PySide6.QtCore import QAbstractAnimation, QEasingCurve, QRect, QSize, QSortFilterProxyModel, Qt, QVariantAnimation
from PySide6.QtGui import QPalette, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView, QButtonGroup, QDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QPushButton, QTableView, QTableWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from qms_common.theme import DARK, LIGHT, PALETTES

from .toggle_switch import ToggleSwitch


class SlideAnimation(QVariantAnimation):
    """Slide a drawer or rail, reversing in place if toggled part-way."""

    def __init__(self, parent: QWidget, start: float = 0.0, end: float = 1.0) -> None:
        super().__init__(parent)
        self.setStartValue(start)
        self.setEndValue(end)
        self.setDuration(300)
        self.setEasingCurve(QEasingCurve.Type.InOutSine)

    def set_expanded(self, expanded: bool, animate: bool = True) -> None:
        self.setDirection(QAbstractAnimation.Direction.Forward if expanded else QAbstractAnimation.Direction.Backward)
        if not animate:
            self.stop()
            self.setCurrentTime(self.duration() if expanded else 0)
        elif self.state() != QAbstractAnimation.State.Running:
            self.start()


class PageLayout(QVBoxLayout):
    # QScrollArea grows a height-for-width page to its preferred height; hiding that keeps the
    # page filling the viewport while the box layout still sizes wrapped rows itself.
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._width = 0

    def hasHeightForWidth(self) -> bool:
        return False

    def minimumSize(self) -> QSize:
        # Wrapped rows report one line as their minimum, so count fixed rows at their wrapped height for
        # the current width; stretching rows keep their own minimum.
        size = super().minimumSize()
        margins = self.contentsMargins()
        width = self._width - margins.left() - margins.right()
        if width <= 0:
            return size
        rows = [(self.itemAt(index), self.stretch(index)) for index in range(self.count())]
        rows = [(item, stretch) for item, stretch in rows if not item.isEmpty()]
        height = sum(
            item.heightForWidth(width) if stretch == 0 and item.hasHeightForWidth() else item.minimumSize().height()
            for item, stretch in rows
        )
        height += max(0, self.spacing()) * max(0, len(rows) - 1) + margins.top() + margins.bottom()
        return QSize(size.width(), max(size.height(), height))

    def setGeometry(self, rect: QRect) -> None:
        resized = rect.width() != self._width
        self._width = rect.width()
        super().setGeometry(rect)
        if resized and self.parentWidget() is not None:
            # The wrapped minimum depends on width, so let the scroll area re-read it.
            self.parentWidget().updateGeometry()


class SortItem(QTreeWidgetItem):
    """Sorts by typed keys (dates, numbers) instead of display text."""

    def __init__(self, parent, columns: Sequence[str], values: dict[str, str],
                 sort_values: dict[str, object] | None = None) -> None:
        super().__init__(parent)
        self.columns = columns
        self.sort_values = sort_values or {}
        for index, column in enumerate(columns):
            self.setText(index, values.get(column, ""))

    def __lt__(self, other: QTreeWidgetItem) -> bool:
        column = self.treeWidget().sortColumn() if self.treeWidget() is not None else 0
        key = self.columns[column]
        mine, theirs = self.sort_values.get(key), getattr(other, "sort_values", {}).get(key)
        if mine is not None and theirs is not None:
            try:
                return mine < theirs
            except TypeError:
                pass
        return self.text(column).casefold() < other.text(column).casefold()


def tree(columns: tuple[tuple[str, str, int], ...], *, flat: bool = True) -> QTreeWidget:
    widget = QTreeWidget()
    widget.setColumnCount(len(columns))
    widget.setHeaderLabels([heading for _, heading, _ in columns])
    widget.setRootIsDecorated(not flat)
    widget.setUniformRowHeights(True)
    widget.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    widget.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    widget.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
    header = widget.header()
    header.setStretchLastSection(False)
    header.setSectionsMovable(True)
    for index, (_, _, width) in enumerate(columns):
        header.resizeSection(index, width)
    widget.setSortingEnabled(True)
    return widget


def tree_items(view: QTreeWidget) -> Iterator[QTreeWidgetItem]:
    pending = [view.topLevelItem(index) for index in range(view.topLevelItemCount())]
    while pending:
        item = pending.pop()
        yield item
        pending.extend(item.child(index) for index in range(item.childCount()))


class RecordPicker(QDialog):
    def __init__(
        self, parent: QWidget, summaries: list[dict[str, str]], *,
        title: str = "Open Part Build",
        columns: tuple[tuple[str, str], ...] = (
            ("Part #", "part_number"), ("Revision", "revision"), ("Customer", "customer"),
            ("Description", "description"), ("Status", "status"),
        ),
        action: str = "Open", prompt: str = "", multiple: bool = False,
        filter_toggle: tuple[str, Callable[[dict[str, str]], bool]] | None = None,
    ) -> None:
        """``filter_toggle`` is a (label, keep) pair; while it is checked only rows ``keep`` accepts are listed."""
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(820, 440)
        self.selected_id: str | None = None
        self.selected_ids: list[str] = []
        self.summaries = summaries
        self.columns = columns
        self.filter_toggle = filter_toggle
        layout = QVBoxLayout(self)
        if prompt:
            layout.addWidget(hint(prompt))
        search_row = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search saved records...")
        self.search.setAccessibleName("Search saved records")
        search_row.addWidget(self.search, 1)
        self.filter_switch: ToggleSwitch | None = None
        if filter_toggle is not None:
            self.filter_switch = ToggleSwitch(filter_toggle[0])
            self.filter_switch.setChecked(True)
            self.filter_switch.toggled.connect(lambda _checked: self._populate())
            search_row.addWidget(self.filter_switch)
        layout.addLayout(search_row)
        self.model = QStandardItemModel(self)
        self.model.setHorizontalHeaderLabels([heading for heading, _ in columns])
        self.proxy = QSortFilterProxyModel(self)
        self.proxy.setSourceModel(self.model)
        self.proxy.setFilterKeyColumn(-1)
        self.proxy.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.search.textChanged.connect(self.proxy.setFilterFixedString)
        self.table = QTableView()
        self.table.setModel(self.proxy)
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection if multiple
            else QAbstractItemView.SelectionMode.SingleSelection
        )
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSortingEnabled(True)
        self.table.horizontalHeader().setSectionsMovable(True)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table)
        buttons = QHBoxLayout()
        self.open_button = QPushButton(action)
        self.open_button.setEnabled(False)
        self.table.selectionModel().selectionChanged.connect(self._selection_changed)
        self.open_button.clicked.connect(self.open_selected)
        self.table.doubleClicked.connect(self.open_selected)
        buttons.addWidget(self.open_button)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        layout.addLayout(buttons)
        self._populate()

    def _populate(self) -> None:
        self.model.removeRows(0, self.model.rowCount())
        keep = self.filter_toggle[1] if self.filter_switch is not None and self.filter_switch.isChecked() else None
        for summary in self.summaries:
            if keep is not None and not keep(summary):
                continue
            items = [QStandardItem(str(summary.get(key, ""))) for _, key in self.columns]
            items[0].setData(summary["id"], Qt.ItemDataRole.UserRole)
            self.model.appendRow(items)
        self._selection_changed()

    def _selection_changed(self) -> None:
        self.open_button.setEnabled(bool(self.table.selectionModel().selectedRows()))

    def open_selected(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        if rows:
            self.selected_ids = [row.data(Qt.ItemDataRole.UserRole) for row in sorted(rows, key=lambda row: row.row())]
            self.selected_id = self.selected_ids[0]
            self.accept()


def table(headers: list[str], *, multiple: bool = False) -> QTableWidget:
    widget = QTableWidget(0, len(headers))
    widget.setHorizontalHeaderLabels(headers)
    widget.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    widget.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    widget.setSelectionMode(
        QAbstractItemView.SelectionMode.ExtendedSelection if multiple
        else QAbstractItemView.SelectionMode.SingleSelection
    )
    widget.verticalHeader().hide()
    widget.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    widget.setMinimumHeight(100)
    return widget


def hint(text: str = "") -> QLabel:
    label = QLabel(text)
    label.setObjectName("hint")
    label.setWordWrap(True)
    return label


def segmented(choices: Sequence[str], changed: Callable[[str], None]) -> tuple[QWidget, QButtonGroup]:
    """A Tk PillSwitch look-alike: one checked button among a few choices."""
    box = QWidget()
    layout = QHBoxLayout(box)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    group = QButtonGroup(box)
    group.setExclusive(True)
    for index, choice in enumerate(choices):
        button = QPushButton(choice)
        button.setCheckable(True)
        button.setChecked(index == 0)
        button.setObjectName("segment")
        group.addButton(button, index)
        layout.addWidget(button)
    group.idClicked.connect(lambda index: changed(choices[index]))
    return box, group


def colors_for(widget: QWidget) -> dict[str, str]:
    return PALETTES[DARK if widget.palette().color(QPalette.ColorRole.Window).lightness() < 128 else LIGHT]


def set_style_property(widget: QWidget, name: str, value: object) -> None:
    """Change a property that stylesheet selectors match, then restyle the widget."""
    if widget.property(name) == value:
        return
    widget.setProperty(name, value)
    widget.style().unpolish(widget)
    widget.style().polish(widget)
    widget.update()
