"""Shared read-only tables, saved-record selection and small page helpers."""

import json
import logging
from collections.abc import Callable, Iterable, Iterator, Sequence
from typing import TypeVar

from PySide6.QtCore import (
    QAbstractAnimation, QByteArray, QCoreApplication, QEasingCurve, QEvent, QObject, QPoint, QRect, QSettings,
    QSize, QSortFilterProxyModel, Qt, QVariantAnimation, Signal,
)
from PySide6.QtGui import QFont, QPalette, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView, QButtonGroup, QComboBox, QDialog, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QMenu, QPushButton, QSizePolicy, QTableView, QTableWidget, QToolButton, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

import qtawesome  # after PySide6, so QtAwesome's qtpy layer binds to the same Qt
from qms_common.theme import DARK, LIGHT, PALETTES

from .app_settings import app_settings
from .toggle_switch import ToggleSwitch

W = TypeVar("W", bound=QWidget)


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


class SlideDrawer(QWidget):
    """Slide one widget open below a header, clipping it so it is uncovered rather than squeezed.

    The content keeps its own height. The drawer grows from nothing to `gap` plus that height with a
    `SlideAnimation`, so it eases and reverses like the sidebar's drawers; follow `animation.valueChanged`
    (0 to 1) to move anything else with it, such as a `DisclosureButton`.
    """

    def __init__(self, content: QWidget, gap: int = 0, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.content = content
        self.gap = gap
        content.setParent(self)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.animation = SlideAnimation(self)
        self.animation.valueChanged.connect(self._slide)
        self._slide(0.0)

    def set_expanded(self, expanded: bool, animate: bool = True) -> None:
        self.animation.set_expanded(expanded, animate)

    def refresh(self) -> None:
        """Re-measure after the content's height changed."""
        self._slide(float(self.animation.currentValue() or 0.0))
        self.content.setGeometry(0, self.gap, self.width(), self.content.height())

    def _slide(self, progress: float) -> None:
        self.setFixedHeight(round(progress * (self.gap + self.content.height())))
        self.setVisible(progress > 0)
        # Qt lays out one ancestor per event-loop pass, so a frame could paint the header squeezed by a
        # parent that has not grown yet; settle the whole chain now instead.
        widget = self.parentWidget()
        while widget is not None:
            QCoreApplication.sendPostedEvents(widget, QEvent.Type.LayoutRequest)
            widget = widget.parentWidget()

    def resizeEvent(self, event) -> None:
        self.content.setGeometry(0, self.gap, self.width(), self.content.height())
        super().resizeEvent(event)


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


PART_COLUMNS = (
    ("Part #", "part_number"), ("Revision", "revision"), ("Customer", "customer"),
    ("Description", "description"), ("Status", "status"),
)

# The customer last chosen in each kind of chooser (None: All customers), kept until the workspace closes.
_customer_memory: dict[str, str | None] = {}

# RecordPicker options for windows that choose a purchase order or PO line: a Customer filter shared by all of them.
PO_CUSTOMER_FILTER = {"customer_key": "customer", "remember": "purchase_orders"}


def forget_customer_filters() -> None:
    """Forget the customers choosers remembered, so the next workspace starts on All customers."""
    _customer_memory.clear()


class RecordPicker(QDialog):
    def __init__(
        self, parent: QWidget | None, summaries: list[dict[str, str]], *,
        title: str = "Open Part Build",
        columns: tuple[tuple[str, str], ...] = PART_COLUMNS,
        action: str = "Open", prompt: str = "", multiple: bool = False,
        filter_toggle: tuple[str, Callable[[dict[str, str]], bool]] | None = None,
        customer_key: str = "", customer: str = "", remember: str = "",
    ) -> None:
        """``filter_toggle`` is a (label, keep) pair; while it is checked only rows ``keep`` accepts are listed.

        ``customer_key`` names the summaries' customer field and adds a Customer drop-down of the customers
        listed; ``customer`` chooses one to start with. Choosers sharing a ``remember`` name otherwise start on
        the customer last chosen in any of them, until `forget_customer_filters`.
        """
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(820, 440)
        self.selected_id: str | None = None
        self.selected_ids: list[str] = []
        self.summaries = summaries
        self.columns = columns
        self.filter_toggle = filter_toggle
        self.customer_key = customer_key
        self.initial_customer = customer.strip()
        self.remember = remember
        layout = QVBoxLayout(self)
        if prompt:
            layout.addWidget(hint(prompt))
        self.filter_switch: ToggleSwitch | None = None
        self.model = QStandardItemModel(self)
        self.model.setHorizontalHeaderLabels([heading for heading, _ in columns])
        self.proxy = QSortFilterProxyModel(self)
        self.proxy.setSourceModel(self.model)
        self.proxy.setFilterKeyColumn(-1)
        self.proxy.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self._add_filters(layout)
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

    def _add_filters(self, layout: QVBoxLayout) -> None:
        search_row = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search saved records...")
        self.search.setAccessibleName("Search saved records")
        self.search.textChanged.connect(self.proxy.setFilterFixedString)
        self.customer_filter: QComboBox | None = None
        if self.customer_key:
            # Labelled like the part search window's Search / Customer row.
            search_row.addWidget(QLabel("Search"))
            search_row.addWidget(self.search, 1)
            self.customer_filter = self._customer_combo()
            self.customer_filter.currentIndexChanged.connect(self._populate)
            search_row.addWidget(QLabel("Customer"))
            search_row.addWidget(self.customer_filter)
        else:
            search_row.addWidget(self.search, 1)
        if self.filter_toggle is not None:
            self.filter_switch = ToggleSwitch(self.filter_toggle[0])
            self.filter_switch.setChecked(True)
            self.filter_switch.toggled.connect(self._populate)
            search_row.addWidget(self.filter_switch)
        layout.addLayout(search_row)

    def _customer_combo(self) -> QComboBox:
        """All customers, then each customer in the summaries once (ignoring case); blank is "(No customer)".

        Each customer's data is its case-folded name, which `_customer_matches` compares.
        """
        combo = QComboBox()
        combo.setAccessibleName("Filter by customer")
        combo.setMinimumContentsLength(24)
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        combo.addItem("All customers")
        names: dict[str, str] = {}
        for summary in self.summaries:
            name = str(summary.get(self.customer_key) or "").strip()
            names.setdefault(name.casefold(), name)
        if self.initial_customer:
            names.setdefault(self.initial_customer.casefold(), self.initial_customer)
        for key, name in sorted(names.items()):
            combo.addItem(name or "(No customer)", key)
        if self.initial_customer:
            combo.setCurrentIndex(combo.findData(self.initial_customer.casefold()))
        elif self.remember in _customer_memory:
            # A remembered customer with nothing listed this time falls back to All customers.
            remembered = _customer_memory[self.remember]
            combo.setCurrentIndex(0 if remembered is None else max(0, combo.findData(remembered)))
        if self.remember:
            memory = self.remember

            def remember_choice(_index: int) -> None:
                _customer_memory[memory] = combo.currentData()

            combo.currentIndexChanged.connect(remember_choice)
        return combo

    def _customer_matches(self, summary: dict[str, str]) -> bool:
        chosen = self.customer_filter.currentData() if self.customer_filter is not None else None
        return chosen is None or str(summary.get(self.customer_key) or "").strip().casefold() == chosen

    def _matching_summaries(self) -> Iterable[dict[str, str]]:
        summaries = filter(self._customer_matches, self.summaries)
        if self.filter_toggle and self.filter_switch is not None and self.filter_switch.isChecked():
            return filter(self.filter_toggle[1], summaries)
        return summaries

    def _populate(self) -> None:
        self.model.removeRows(0, self.model.rowCount())
        for summary in self._matching_summaries():
            items = [QStandardItem(str(summary.get(key, ""))) for _, key in self.columns]
            items[0].setData(summary["id"], Qt.ItemDataRole.UserRole)
            self.model.appendRow(items)
        self._selection_changed()

    def _selection_changed(self) -> None:
        self.open_button.setEnabled(bool(self.table.selectionModel().selectedRows()))

    def choose(self) -> str | None:
        try:
            return self.selected_id if self.exec() == QDialog.DialogCode.Accepted else None
        finally:
            self.deleteLater()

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


class ColumnLayout(QObject):
    """One ordered set of columns shared by tables that can show different subsets."""

    changed = Signal(str, object)

    def __init__(self, key: str, widths: dict[str, int], aliases: dict[str, str], legacy: tuple[str, ...]) -> None:
        super().__init__()
        self.key = f"columns/{key}"
        self.widths = widths
        self.aliases = aliases
        self.legacy = legacy

    def load(self, settings: QSettings, maximum_width: int) -> dict[str, int]:
        saved = settings.value(f"{self.key}/state")
        labels = settings.value(f"{self.key}/labels")
        if isinstance(saved, QByteArray) and labels == json.dumps(self.legacy):
            # Decode the old PO-only Qt header even when Invoice Builder opens first.
            table = QTableWidget(0, len(self.legacy))
            header = table.horizontalHeader()
            if header.restoreState(saved) and header.count() == len(self.legacy):
                header.setStretchLastSection(False)
                indices = (header.logicalIndex(i) for i in range(header.count()))
                widths = {}
                for name, width in self.widths.items():
                    if name in self.legacy:
                        index = next(indices)
                        name, width = self.legacy[index], header.sectionSize(index)
                    widths[name] = width
                return widths
        elif isinstance(saved, str) and labels == json.dumps(list(self.widths)):
            try:
                widths = json.loads(saved)
            except json.JSONDecodeError:
                widths = {}
            if (isinstance(widths, dict) and widths.keys() == self.widths.keys()
                    and all(type(size) is int and 0 < size <= maximum_width for size in widths.values())):
                return widths
        if saved is not None:
            logging.getLogger(__name__).warning("Ignoring incompatible column layout for %s", self.key)
        return self.widths.copy()


class ColumnMemory(QObject):
    """Apply the shared order and widths without changing logical data column indexes."""

    def __init__(self, view: QTableWidget, layout: ColumnLayout) -> None:
        header = view.horizontalHeader()
        super().__init__(header)
        self.header = header
        self.settings = app_settings()
        self.layout = layout
        self.widths: dict[str, int] = {}
        labels = [view.horizontalHeaderItem(i).text() for i in range(view.columnCount())]
        self.fields = [layout.aliases.get(label, label) for label in labels]
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setSectionsMovable(True)
        view.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.apply(self.settings.fileName(), layout.load(self.settings, header.maximumSectionSize()))
        layout.changed.connect(self.apply)
        header.sectionResized.connect(self.resized)
        header.sectionMoved.connect(self.moved)
        header.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        header.customContextMenuRequested.connect(self.menu_at)

    def apply(self, path: str, widths: dict[str, int]) -> None:
        if path != self.settings.fileName() or widths is self.widths:
            return
        self.widths = widths.copy()
        self.applying = True
        try:
            visible = (name for name in widths if name in self.fields)
            for position, name in enumerate(visible):
                index = self.fields.index(name)
                self.header.moveSection(self.header.visualIndex(index), position)
                self.header.resizeSection(index, widths[name])
        finally:
            self.applying = False

    def resized(self, index: int, _old: int, size: int) -> None:
        if not self.applying and size > 0:
            self.widths[self.fields[index]] = size
            self.save()

    def moved(self, index: int, old: int, new: int) -> None:
        if self.applying or old == new:
            return
        # Move only the dragged field, leaving invoice-only columns in their relative order.
        order = list(self.widths)
        name = self.fields[index]
        order.remove(name)
        neighbor = self.fields[self.header.logicalIndex(new + 1 if new < old else new - 1)]
        order.insert(order.index(neighbor) + int(new > old), name)
        self.widths = {field: self.widths[field] for field in order}
        self.save()

    def save(self) -> None:
        self.settings.setValue(f"{self.layout.key}/state", json.dumps(self.widths))
        self.settings.setValue(f"{self.layout.key}/labels", json.dumps(list(self.layout.widths)))
        self.layout.changed.emit(self.settings.fileName(), self.widths)

    def reset(self) -> None:
        self.settings.remove(self.layout.key)
        self.layout.changed.emit(self.settings.fileName(), self.layout.widths)

    def menu_at(self, position: QPoint) -> None:
        menu = QMenu(self.header)
        menu.addAction("Reset Columns", self.reset)
        menu.exec(self.header.mapToGlobal(position))


def hint(text: str = "") -> QLabel:
    label = QLabel(text)
    label.setObjectName("hint")
    label.setWordWrap(True)
    return label


class ElidedLabel(QLabel):
    """A one-line hint that shortens its text with "..." to fit, so a long message never widens the page.

    `text()` returns the whole message and the tooltip shows it unless `setToolTip` gave another.
    """

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._full = ""
        self._tooltip = ""
        self.setObjectName("hint")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setText(text)

    def text(self) -> str:
        return self._full

    def setText(self, text: str) -> None:
        self._full = text
        super().setToolTip(self._tooltip or text)
        self._elide()

    def setToolTip(self, text: str) -> None:
        self._tooltip = text
        super().setToolTip(text or self._full)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._elide()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._elide()

    def _elide(self) -> None:
        super().setText(self.fontMetrics().elidedText(self._full, Qt.TextElideMode.ElideRight, self.width()))


def warning_label(text: str = "") -> QLabel:
    """A wrapped message in the theme's warning colour, for validation problems."""
    label = hint(text)
    label.setObjectName("warning")
    return label


def segmented(
    choices: Sequence[str], changed: Callable[[str], None] | None = None, *, initial: str | None = None,
) -> tuple[QWidget, QButtonGroup]:
    """A Tk PillSwitch look-alike: one checked button among a few choices.

    `changed` hears only the user's clicks, not `setChecked`. The group's button ids are the choice indexes.
    """
    box = QWidget()
    layout = QHBoxLayout(box)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    group = QButtonGroup(box)
    group.setExclusive(True)
    selected = initial if initial is not None else choices[0]
    for index, choice in enumerate(choices):
        button = QPushButton(choice)
        button.setCheckable(True)
        button.setChecked(choice == selected)
        button.setObjectName("segment")
        group.addButton(button, index)
        layout.addWidget(button)
    if changed is not None:
        group.idClicked.connect(lambda index: changed(choices[index]))
    return box, group


class IconButton(QToolButton):
    """A compact icon-only button. The tooltip names it and says what it does; the glyph follows the theme.

    `glyph` is a QtAwesome name such as "mdi6.arrow-up". The icon is redrawn when the palette changes, so it
    stays readable after a light/dark switch and greys out with the button.
    """

    def __init__(self, glyph: str, text: str, detail: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.glyph = glyph
        self._tints: tuple[str, str] | None = None
        self.setObjectName("iconButton")
        self.setAccessibleName(text)
        self.setToolTip(f"{text}: {detail}" if detail else text)
        self._refresh_icon()
    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.PaletteChange:
            self._refresh_icon()
        super().changeEvent(event)

    def _refresh_icon(self) -> None:
        palette = self.palette()
        tints = (
            palette.color(QPalette.ColorGroup.Active, QPalette.ColorRole.ButtonText).name(),
            palette.color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText).name(),
        )
        if tints != self._tints:
            self._tints = tints
            self.setIcon(qtawesome.icon(self.glyph, color=tints[0], color_disabled=tints[1]))


class DisclosureButton(QToolButton):
    """A bold section title whose chevron turns from right to down as its section slides open.

    Feed it the slide's progress (0 to 1) with `set_progress`; the glyph follows the theme like `IconButton`.
    """

    GLYPH = "mdi6.chevron-right"

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._angle = 0
        bold(self)
        self.setText(text)
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.setAutoRaise(True)
        self._refresh_icon()

    def set_progress(self, progress: float) -> None:
        angle = round(90 * progress)
        if angle != self._angle:
            self._angle = angle
            self._refresh_icon()

    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.PaletteChange:
            self._refresh_icon()
        super().changeEvent(event)

    def _refresh_icon(self) -> None:
        palette = self.palette()
        self.setIcon(qtawesome.icon(
            self.GLYPH, rotated=self._angle,
            color=palette.color(QPalette.ColorGroup.Active, QPalette.ColorRole.ButtonText).name(),
            color_disabled=palette.color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText).name(),
        ))


class DrawerBox(QGroupBox):
    """A boxed section that folds to one line - its title and a summary - and slides `content` open below,
    like the document strips, so seldom-needed detail stays out of the way.

    With a `key`, the user's choice to keep it open or closed is remembered in this computer's preferences.
    """

    def __init__(
        self, title: str, content: QWidget, *, key: str = "", expanded: bool = False,
        settings: QSettings | None = None,
    ) -> None:
        super().__init__()
        self.content = content
        self.key = f"drawers/{key}" if key else ""
        self.settings = settings if settings is not None or not key else app_settings()
        self.expanded = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(0)
        self.head = QHBoxLayout()
        self.head.setSpacing(6)
        self.toggle = DisclosureButton(title)
        self.toggle.setToolTip(f"Show or hide {title}.")
        self.toggle.clicked.connect(lambda: self.set_expanded(not self.expanded, remember=True))
        self.head.addWidget(self.toggle)
        self.summary = ElidedLabel()
        self.head.addWidget(self.summary, 1)
        layout.addLayout(self.head)
        self.drawer = SlideDrawer(content, gap=8)
        self.drawer.animation.valueChanged.connect(self.toggle.set_progress)
        layout.addWidget(self.drawer)
        content.installEventFilter(self)
        if self.settings is not None:
            expanded = self.settings.value(self.key, expanded, type=bool)
        self.set_expanded(expanded, animate=False)

    def set_summary(self, text: str) -> None:
        self.summary.setText(text)

    def set_expanded(self, expanded: bool, *, animate: bool | None = None, remember: bool = False) -> None:
        self.expanded = expanded
        self._fit()
        self.drawer.set_expanded(expanded, self.isVisible() if animate is None else animate)
        if remember and self.settings is not None:
            self.settings.setValue(self.key, expanded)

    def _fit(self) -> None:
        """Size the content for the drawer's width; the drawer clips it while sliding."""
        width = self.drawer.width() or self.content.sizeHint().width()
        layout = self.content.layout()
        height = layout.heightForWidth(width) if layout is not None and layout.hasHeightForWidth() else -1
        if height < 0:
            height = self.content.sizeHint().height()
        if (width, height) != (self.content.width(), self.content.height()):
            self.content.resize(width, height)
            self.drawer.refresh()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self.content and event.type() == QEvent.Type.LayoutRequest:
            self._fit()
        return super().eventFilter(watched, event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit()


def menu_button(menu: QMenu) -> QPushButton:
    """A push button that opens `menu` and is labelled with its title, to fold related actions into one button."""
    button = QPushButton(menu.title())
    button.setAccessibleName(f"{menu.title()} menu")
    button.setMenu(menu)
    return button


def colors_for(widget: QWidget) -> dict[str, str]:
    return PALETTES[DARK if widget.palette().color(QPalette.ColorRole.Window).lightness() < 128 else LIGHT]


def restyle(widget: QWidget) -> None:
    """Re-apply the stylesheet after changing an object name or a property it matches."""
    widget.style().unpolish(widget)
    widget.style().polish(widget)
    widget.update()


def set_style_property(widget: QWidget, name: str, value: object) -> None:
    """Change a property that stylesheet selectors match, then restyle the widget."""
    if widget.property(name) == value:
        return
    widget.setProperty(name, value)
    restyle(widget)


def set_notice(label: QLabel, text: str, *, warning: bool = False) -> None:
    """Show a status message in the theme's hint or warning colour."""
    label.setText(text)
    label.setObjectName("warning" if warning else "hint")
    restyle(label)


def bold(widget: W, size: int | None = None) -> W:
    """Make a widget's text bold (optionally at a point size) and return it for chaining."""
    font = QFont(widget.font())
    font.setBold(True)
    if size is not None:
        font.setPointSize(size)
    widget.setFont(font)
    return widget
