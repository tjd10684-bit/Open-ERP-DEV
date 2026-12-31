"""Module navigation that folds to an icon rail and opens its groups as accordion drawers.

Modelled on Coding2GO's responsive sidebar: the toggle turns while the sidebar narrows to its icons, and
each group's drawer slides open as its chevron rotates. Qt's own animations drive everything; QtAwesome
supplies the Material Design icons.
"""

import json

from PySide6.QtCore import QPointF, QRect, QRectF, QSettings, QSize, Qt, Signal
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QPainter, QPen
from PySide6.QtWidgets import QAbstractButton, QFrame, QScrollArea, QSizePolicy, QVBoxLayout, QWidget

import qtawesome  # after PySide6, so QtAwesome's qtpy layer binds to the same Qt

from .widgets import SlideAnimation


# A module label switches pages; a menu action opens its tool over the current page.
NavigationItems = dict[str, str | QAction]
ADMINISTRATION = "Administration"
IT_SYSTEMS = "IT & Systems"
EXPANDED_WIDTH = 260
RAIL_WIDTH = 56
MARGIN = 8
SPACING = 2
GROUP_HEIGHT = 40
MODULE_HEIGHT = 34
ICON_SIZE = 20
# Group icons sit centred in the rail; every label starts after them so module labels line up with groups.
ICON_X = (RAIL_WIDTH - 2 * MARGIN - ICON_SIZE) // 2
TEXT_X = ICON_X + ICON_SIZE + 14
RADIUS = 6
BADGE_RADIUS = 4
BRAND = "Open ERP"

GROUP_ICONS = {
    "Job Pipeline": "mdi6.factory",
    "Planning & Reports": "mdi6.chart-timeline-variant",
    "Business Operations": "mdi6.briefcase-outline",
    "Quality & Tooling": "mdi6.check-decagram-outline",
    ADMINISTRATION: "mdi6.account-cog-outline",
    IT_SYSTEMS: "mdi6.server-network",
}
FALLBACK_ICON = "mdi6.application-outline"
CHEVRON_ICON = "mdi6.chevron-down"
TOGGLE_ICON = "mdi6.chevron-double-left"
ALWAYS_OPEN_ICON = "mdi6.pin"


def _paint_frame(painter: QPainter, button: QAbstractButton, colors: dict[str, str], fill: str | None) -> None:
    frame = QRectF(button.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
    if fill is None and (button.isDown() or button.underMouse()):
        fill = "button_active"
    if fill is not None:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(colors[fill]))
        painter.drawRoundedRect(frame, RADIUS, RADIUS)
    if button.hasFocus():
        painter.setPen(QPen(QColor(colors["select_bg"]), 1.5))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(frame.adjusted(0.5, 0.5, -0.5, -0.5), RADIUS, RADIUS)


class NavigationButton(QAbstractButton):
    """A group header (icon and chevron) or a module link, painted so labels clip instead of eliding."""

    doubleClicked = Signal()

    def __init__(
        self, sidebar: "NavigationSidebar", label: str, height: int, icon_name: str | None = None,
    ) -> None:
        super().__init__()
        self.sidebar = sidebar
        self.label = label  # not setText(): its "&" would register a mnemonic shortcut
        self.icon_name = icon_name
        self.active = False
        self.always_open = False
        self.chevron_angle = 0.0
        self.badge: str | None = None  # A theme colour role for a status dot, such as "warning"
        self.setAccessibleName(label)
        self.setFixedHeight(height)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        font = QFont(self.font())
        font.setPixelSize(13)
        font.setBold(icon_name is not None)
        self.setFont(font)

    def sizeHint(self) -> QSize:
        return QSize(EXPANDED_WIDTH - 2 * MARGIN, self.height())

    def mouseDoubleClickEvent(self, event) -> None:
        # Reported instead of treated as a second press, so a double-click is one click plus this signal.
        if event.button() == Qt.MouseButton.LeftButton:
            self.doubleClicked.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def paintEvent(self, event) -> None:
        colors = self.sidebar.colors
        is_group = self.icon_name is not None
        selected = self.active and not is_group
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        _paint_frame(painter, self, colors, "select_bg" if selected else None)
        middle = self.height() // 2
        if is_group:
            # The group holding the open page keeps an accent icon, which is all that shows on the rail.
            icon = self.sidebar.icon(self.icon_name, "select_bg" if self.active else "fg")
            icon.paint(painter, QRect(ICON_X, middle - ICON_SIZE // 2, ICON_SIZE, ICON_SIZE))
        painter.setFont(self.font())
        text_role = "select_fg" if selected else "fg"
        painter.setPen(QColor(colors[text_role if self.isEnabled() else "disabled_fg"]))
        text_width = painter.fontMetrics().horizontalAdvance(self.label)
        painter.drawText(QRect(TEXT_X, 0, text_width + 2, self.height()), Qt.AlignmentFlag.AlignVCenter, self.label)
        if is_group:
            self._paint_markers(painter, TEXT_X + text_width, middle)
        if self.badge is not None:
            # On a group it marks the icon's corner, so it still shows on the rail.
            centre = (QPointF(ICON_X + ICON_SIZE, middle - ICON_SIZE / 2 + 2) if is_group
                      else QPointF(TEXT_X + text_width + 10, middle))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(colors[self.badge]))
            painter.drawEllipse(centre, BADGE_RADIUS, BADGE_RADIUS)

    def _paint_markers(self, painter: QPainter, text_end: int, middle: int) -> None:
        chevron, pin, gap = 16, 14, 4
        markers = chevron + (gap + pin if self.always_open else 0)
        # Like CSS overflow, the chevron rides the right edge until it meets the label, then clips with it.
        right = max(self.width() - 10, text_end + 10 + markers)
        painter.save()
        painter.translate(right - chevron / 2, middle)
        painter.rotate(self.chevron_angle)
        self.sidebar.icon(CHEVRON_ICON, "fg").paint(painter, QRect(-chevron // 2, -chevron // 2, chevron, chevron))
        painter.restore()
        if self.always_open:
            self.sidebar.icon(ALWAYS_OPEN_ICON, "hint").paint(
                painter, QRect(right - chevron - gap - pin, middle - pin // 2, pin, pin),
            )


class SidebarToggle(QAbstractButton):
    """The « button; it turns into » as the sidebar folds to the rail."""

    SIZE = 40

    def __init__(self, sidebar: "NavigationSidebar", parent: QWidget) -> None:
        super().__init__(parent)
        self.sidebar = sidebar
        self.angle = 0.0
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        _paint_frame(painter, self, self.sidebar.colors, None)
        size = 22
        painter.translate(self.width() / 2, self.height() / 2)
        painter.rotate(self.angle)
        self.sidebar.icon(TOGGLE_ICON, "fg").paint(painter, QRect(-size // 2, -size // 2, size, size))


class SidebarHeader(QWidget):
    """Brand and toggle. As in the video, the toggle holds the right edge and the brand slides out left."""

    HEIGHT = 56

    def __init__(self, sidebar: "NavigationSidebar") -> None:
        super().__init__(sidebar)
        self.sidebar = sidebar
        self.toggle = SidebarToggle(sidebar, self)
        self.setFixedHeight(self.HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        font = QFont(self.font())
        font.setPixelSize(22)
        font.setBold(True)
        self.setFont(font)

    def resizeEvent(self, event) -> None:
        self.toggle.move(self.width() - MARGIN - self.toggle.width(), (self.height() - self.toggle.height()) // 2)
        super().resizeEvent(event)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setFont(self.font())
        painter.setPen(QColor(self.sidebar.colors["fg"]))
        width = painter.fontMetrics().horizontalAdvance(BRAND)
        x = min(2 * MARGIN, self.toggle.x() - MARGIN - width)
        painter.drawText(QRect(x, 0, width + 2, self.height()), Qt.AlignmentFlag.AlignVCenter, BRAND)


class GroupDrawer(QWidget):
    """Keeps a group's module links at full size and clips them while it grows, like CSS overflow: hidden."""

    def __init__(self, buttons: list[NavigationButton]) -> None:
        super().__init__()
        self.buttons = buttons
        for button in buttons:
            button.setParent(self)
        self.open_height = len(buttons) * (MODULE_HEIGHT + SPACING)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

    def resizeEvent(self, event) -> None:
        for row, button in enumerate(self.buttons):
            button.setGeometry(0, SPACING + row * (MODULE_HEIGHT + SPACING), self.width(), MODULE_HEIGHT)
        super().resizeEvent(event)


class NavigationGroup(QWidget):
    """A group header and the drawer of module links it slides open."""

    def __init__(self, sidebar: "NavigationSidebar", name: str, entries: NavigationItems) -> None:
        super().__init__()
        self.name = name
        self.expanded = False
        self.header = NavigationButton(sidebar, name, GROUP_HEIGHT, GROUP_ICONS.get(name, FALLBACK_ICON))
        self.buttons: dict[str, NavigationButton] = {}
        for key, item in entries.items():
            label = item.iconText() if isinstance(item, QAction) else item
            button = NavigationButton(sidebar, label, MODULE_HEIGHT)
            if isinstance(item, QAction):
                button.setEnabled(item.isEnabled())
                button.setToolTip(item.toolTip())
                item.enabledChanged.connect(button.setEnabled)
                button.clicked.connect(item.trigger)
            else:
                button.clicked.connect(lambda _checked=False, module_id=key: sidebar.moduleSelected.emit(module_id))
            self.buttons[key] = button
        self.drawer = GroupDrawer(list(self.buttons.values()))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.header)
        layout.addWidget(self.drawer)
        self.animation = SlideAnimation(self)
        self.animation.valueChanged.connect(self._show_progress)
        self._show_progress(0.0)
        self.set_always_open(False)

    @property
    def always_open(self) -> bool:
        return self.header.always_open

    def set_always_open(self, always_open: bool) -> None:
        self.header.always_open = always_open
        self.header.setToolTip(
            f"{self.name} (always open)\nDouble-click to let it close again." if always_open
            else f"{self.name}\nDouble-click to keep this group open."
        )
        self.header.update()

    def set_expanded(self, expanded: bool, animate: bool) -> None:
        if expanded != self.expanded:
            self.expanded = expanded
            self.animation.set_expanded(expanded, animate)

    def _show_progress(self, progress: float) -> None:
        height = round(progress * self.drawer.open_height)
        self.drawer.setFixedHeight(height)
        # Sized in the same frame as the drawer, so a pending relayout never spreads spare space around the header.
        self.setFixedHeight(GROUP_HEIGHT + height)
        self.drawer.setVisible(progress > 0)
        self.header.chevron_angle = 180 * progress
        self.header.update()


class NavigationSidebar(QWidget):
    """Module navigation that folds between full width and an icon rail; the shell places the page beside it.

    Groups open as an accordion. Double-clicking a group header keeps that group always open; folding to
    the rail closes every drawer and unfolding brings the always-open ones back. Both preferences persist.
    """

    moduleSelected = Signal(str)
    widthChanged = Signal(int)
    saveFailed = Signal()

    def __init__(
        self, groups: dict[str, NavigationItems], settings: QSettings, colors: dict[str, str],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.settings = settings
        self.colors = dict(colors)
        self._icons: dict[tuple[str, str], QIcon] = {}
        self.current_module_id: str | None = None
        self.header = SidebarHeader(self)
        self.toggle_button = self.header.toggle
        self.toggle_button.clicked.connect(self.toggle)
        menu = QWidget()
        menu.setObjectName("sidebarMenu")
        menu_layout = QVBoxLayout(menu)
        menu_layout.setContentsMargins(MARGIN, 0, MARGIN, MARGIN)
        menu_layout.setSpacing(SPACING)
        self.groups: dict[str, NavigationGroup] = {}
        self.buttons: dict[str, NavigationButton] = {}
        always_open = self._saved_always_open()
        for name, members in groups.items():
            if not members:
                continue
            group = NavigationGroup(self, name, members)
            group.set_always_open(name in always_open)
            group.header.clicked.connect(lambda _checked=False, group=group: self._group_clicked(group))
            group.header.doubleClicked.connect(lambda group=group: self._group_double_clicked(group))
            self.buttons.update(group.buttons)
            self.groups[name] = group
            menu_layout.addWidget(group)
        menu_layout.addStretch()
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setWidgetResizable(True)
        self.scroll.setWidget(menu)
        # The sidebar paints its own background; the window style would otherwise fill these plain widgets.
        self.scroll.setStyleSheet(
            "QScrollArea, QWidget#qt_scrollarea_viewport, QWidget#sidebarMenu { background: transparent; }"
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.header)
        layout.addWidget(self.scroll)
        self.expanded = settings.value("navigation/expanded", True, type=bool)
        self.width_animation = SlideAnimation(self, RAIL_WIDTH, EXPANDED_WIDTH)
        self.width_animation.valueChanged.connect(self._width_changed)
        self.width_animation.set_expanded(self.expanded, animate=False)
        self._width_changed(self.width_animation.currentValue())
        if self.expanded:
            self._open_group(self._current_group(), animate=False)
        self._describe_toggle()

    @property
    def visible_width(self) -> int:
        return int(self.width_animation.currentValue())

    def icon(self, name: str, role: str) -> QIcon:
        key = (name, self.colors[role])
        if key not in self._icons:
            self._icons[key] = qtawesome.icon(name, color=key[1])
        return self._icons[key]

    def apply_theme(self, colors: dict[str, str]) -> None:
        self.colors = dict(colors)
        for widget in [self, *self.findChildren(QWidget)]:
            widget.update()

    def toggle(self) -> None:
        self.set_expanded(not self.expanded)

    def set_badge(self, key: str, role: str | None, description: str = "") -> None:
        """Mark an item with a status dot in a theme colour role (None removes it), described for screen readers.

        Its group header shows the most urgent attention ("warning", then "purchase_stock") among its items."""
        button = self.buttons.get(key)
        if button is None:
            return
        button.badge = role
        button.setAccessibleDescription(description)
        button.setToolTip(description)
        button.update()
        for group in self.groups.values():
            if key in group.buttons:
                badges = {item.badge for item in group.buttons.values()}
                group.header.badge = next((urgent for urgent in ("warning", "purchase_stock") if urgent in badges), None)
                group.header.update()

    def set_expanded(self, expanded: bool, open_group: NavigationGroup | None = None) -> None:
        animate = self.isVisible()
        if expanded != self.expanded:
            self.expanded = expanded
            self._save("navigation/expanded", expanded)
            self.width_animation.set_expanded(expanded, animate)
            self._describe_toggle()
        if expanded:
            self._open_group(open_group or self._current_group(), animate)
        else:
            # As in the video, folding to the rail closes every drawer; always-open ones return on unfold.
            for group in self.groups.values():
                group.set_expanded(False, animate)

    def set_current(self, module_id: str) -> None:
        self.current_module_id = module_id
        for button_id, button in self.buttons.items():
            button.active = button_id == module_id
            button.update()
        current = self._current_group()
        for group in self.groups.values():
            group.header.active = group is current
            group.header.update()
        if self.expanded and current is not None and not current.expanded:
            self._open_group(current, self.isVisible())

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(self.colors["readonly_field"]))
        painter.fillRect(self.width() - 1, 0, 1, self.height(), QColor(self.colors["border"]))

    def _open_group(self, target: NavigationGroup | None, animate: bool) -> None:
        for group in self.groups.values():
            group.set_expanded(group is target or group.always_open, animate)

    def _current_group(self) -> NavigationGroup | None:
        if self.current_module_id is None:
            return next(iter(self.groups.values()), None)
        return next((group for group in self.groups.values() if self.current_module_id in group.buttons), None)

    def _group_clicked(self, group: NavigationGroup) -> None:
        if not self.expanded:
            self.set_expanded(True, open_group=group)
        elif not group.always_open:
            if group.expanded:
                group.set_expanded(False, self.isVisible())
            else:
                self._open_group(group, self.isVisible())

    def _group_double_clicked(self, group: NavigationGroup) -> None:
        group.set_always_open(not group.always_open)
        if group.always_open and self.expanded:
            # The double-click's first click may have closed the drawer; pinning settles it open.
            group.set_expanded(True, self.isVisible())
        self._save("navigation/always_open", json.dumps([name for name, item in self.groups.items() if item.always_open]))

    def _describe_toggle(self) -> None:
        text = "Collapse navigation to icons" if self.expanded else "Expand navigation"
        self.toggle_button.setToolTip(text)
        self.toggle_button.setAccessibleName(text)

    def _width_changed(self, value: int) -> None:
        width = int(value)
        self.toggle_button.angle = 180 * (EXPANDED_WIDTH - width) / (EXPANDED_WIDTH - RAIL_WIDTH)
        self.toggle_button.update()
        self.widthChanged.emit(width)

    def _saved_always_open(self) -> set[str]:
        saved = self.settings.value("navigation/always_open", "[]")
        try:
            names = json.loads(saved) if isinstance(saved, str) else []
        except json.JSONDecodeError:
            names = []
        return {name for name in names if isinstance(name, str)} if isinstance(names, list) else set()

    def _save(self, key: str, value) -> None:
        self.settings.setValue(key, value)
        self.settings.sync()
        if self.settings.status() != QSettings.Status.NoError:
            self.saveFailed.emit()
