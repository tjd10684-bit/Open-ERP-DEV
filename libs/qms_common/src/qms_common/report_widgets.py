"""Shared sortable report tables, scrollable tabs and theme-aware charts."""

from __future__ import annotations

import tkinter as tk
from decimal import Decimal, InvalidOperation
from tkinter import ttk

from .theme import add_theme_listener, palette


def cash(value: Decimal) -> str:
    return f"${value:,.2f}"


def report_tree(parent: tk.Misc, columns: tuple[tuple[str, str, int], ...], height: int = 6) -> ttk.Treeview:
    parent.columnconfigure(0, weight=1)
    parent.rowconfigure(0, weight=1)
    tree = ttk.Treeview(parent, columns=[item[0] for item in columns], show="headings",
                        selectmode="browse", height=height)
    for key, label, width in columns:
        tree.heading(key, text=label, command=lambda column=key: sort_tree(tree, column))
        tree.column(key, width=width, minwidth=55, anchor=tk.W)
    vertical = ttk.Scrollbar(parent, orient=tk.VERTICAL, command=tree.yview)
    horizontal = ttk.Scrollbar(parent, orient=tk.HORIZONTAL, command=tree.xview)
    tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
    tree.grid(row=0, column=0, sticky="nsew")
    vertical.grid(row=0, column=1, sticky="ns")
    horizontal.grid(row=1, column=0, sticky="ew")
    return tree


def sort_tree(tree: ttk.Treeview, column: str, reverse: bool = False) -> None:
    def key(identity: str):
        text = tree.set(identity, column)
        try:
            return (0, Decimal(text.replace("$", "").replace(",", "").replace("%", "")))
        except InvalidOperation:
            return (1, text.casefold())
    for position, identity in enumerate(sorted(tree.get_children(), key=key, reverse=reverse)):
        tree.move(identity, "", position)
    tree.heading(column, command=lambda: sort_tree(tree, column, not reverse))


class ScrollableTab(ttk.Frame):
    """Keep all controls reachable at the shell's minimum window size."""

    def __init__(
        self, parent: tk.Misc, *, preserve_requested_size: bool = False, padding: int = 10
    ) -> None:
        super().__init__(parent)
        self.preserve_requested_size = preserve_requested_size
        self._wheel_enabled = False
        self._wheel_widgets: set[tk.Misc] = set()
        self.rowconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)
        self.canvas = tk.Canvas(self, highlightthickness=0)
        self.scrollbar = ttk.Scrollbar(self, orient=tk.VERTICAL, command=self.canvas.yview)
        self.horizontal_scrollbar = ttk.Scrollbar(self, orient=tk.HORIZONTAL, command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.canvas.configure(xscrollcommand=self.horizontal_scrollbar.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.content = ttk.Frame(self.canvas, padding=padding)
        self.window = self.canvas.create_window(0, 0, window=self.content, anchor="nw")
        self.canvas.bind("<Configure>", self._resize)
        self.content.bind("<Configure>", self._resize)
        add_theme_listener(self, lambda colors: self.canvas.configure(background=colors["bg"]))

    def _resize(self, _event=None) -> None:
        height = max(self.canvas.winfo_height(), self.content.winfo_reqheight())
        width = self.canvas.winfo_width()
        if self.preserve_requested_size:
            width = max(width, self.content.winfo_reqwidth())
        self.canvas.itemconfigure(self.window, width=width, height=height)
        self.canvas.configure(scrollregion=(0, 0, width, height))
        if self.content.winfo_reqheight() > self.canvas.winfo_height():
            self.scrollbar.grid(row=0, column=1, sticky="ns")
        else:
            self.scrollbar.grid_remove()
            self.canvas.yview_moveto(0)
        if width > self.canvas.winfo_width():
            self.horizontal_scrollbar.grid(row=1, column=0, sticky="ew")
        else:
            self.horizontal_scrollbar.grid_remove()
            self.canvas.xview_moveto(0)
        if self._wheel_enabled:
            self._bind_children(self)

    def bind_wheel(self) -> None:
        self._wheel_enabled = True
        self._bind_children(self)

    def _bind_children(self, widget: tk.Misc) -> None:
        if widget is not self and isinstance(widget, (ScrollableTab, tk.Toplevel, tk.Menu)):
            return
        if widget not in self._wheel_widgets:
            widget.bind("<MouseWheel>", self._scroll, add="+")
            widget.bind("<Shift-MouseWheel>", self._scroll, add="+")
            widget.bind("<Button-4>", self._scroll, add="+")
            widget.bind("<Button-5>", self._scroll, add="+")
            widget.bind("<FocusIn>", self._reveal_focus, add="+")
            widget.bind("<Destroy>", lambda event: self._wheel_widgets.discard(event.widget), add="+")
            self._wheel_widgets.add(widget)
        for child in widget.winfo_children():
            self._bind_children(child)

    def _scroll(self, event):
        horizontal = bool(event.state & 1)
        widget = event.widget
        if widget is not self.canvas and isinstance(widget, (ttk.Treeview, tk.Text, tk.Listbox, tk.Canvas)):
            view = widget.xview() if horizontal else widget.yview()
            if view != (0.0, 1.0):
                return None
        view = self.canvas.xview() if horizontal else self.canvas.yview()
        if view == (0.0, 1.0):
            return None
        delta = -1 if event.num == 4 else 1 if event.num == 5 else (
            -max(1, abs(event.delta) // 120) if event.delta > 0 else max(1, abs(event.delta) // 120)
        )
        if horizontal:
            self.canvas.xview_scroll(delta, "units")
        else:
            self.canvas.yview_scroll(delta, "units")
        return "break"

    def _reveal_focus(self, event) -> None:
        widget = event.widget
        if isinstance(widget, (tk.Frame, tk.LabelFrame, tk.PanedWindow, ttk.Frame, ttk.LabelFrame,
                               ttk.PanedWindow, ttk.Notebook)) or widget in (
            self, self.canvas, self.content
        ) or not widget.winfo_ismapped():
            return
        scrolls_itself = isinstance(widget, (ttk.Treeview, tk.Text, tk.Listbox, tk.Canvas))
        for axis, start, size, viewport, extent in (
            ("y", widget.winfo_rooty() - self.canvas.winfo_rooty(), widget.winfo_height(),
             self.canvas.winfo_height(), self.content.winfo_height()),
            ("x", widget.winfo_rootx() - self.canvas.winfo_rootx(), widget.winfo_width(),
             self.canvas.winfo_width(), self.content.winfo_width()),
        ):
            if extent <= viewport:
                continue
            if (scrolls_itself or size > viewport) and start < viewport and start + size > 0:
                continue
            if size > viewport:
                offset = start if start >= viewport else start + size - viewport
            else:
                offset = start if start < 0 else start + size - viewport if start + size > viewport else 0
            if offset:
                view = self.canvas.yview if axis == "y" else self.canvas.xview
                move = self.canvas.yview_moveto if axis == "y" else self.canvas.xview_moveto
                move(view()[0] + offset / extent)

    def refit(self) -> None:
        """Re-measure once the content has asked for a different height.

        The window's height is pinned to the viewport, so growth after the first layout sends no
        <Configure> and the new rows would stay out of reach until the window is resized.
        """
        self.after_idle(self._refit)

    def _refit(self) -> None:
        if self.winfo_exists():
            self.update_idletasks()
            self._resize()


def refit_scroll_area(widget: tk.Misc) -> None:
    """Call after showing or hiding rows inside ``widget`` so every ScrollableTab holding it re-measures."""
    parent = widget.master
    while parent is not None:
        if isinstance(parent, ScrollableTab):
            parent.refit()
        parent = parent.master


class ReportChart(ttk.Frame):
    """Grouped bars or a line with a true zero baseline; negative values retain their sign."""

    def __init__(self, parent: tk.Misc, *, height: int = 180, on_select=None) -> None:
        super().__init__(parent)
        self.canvas = tk.Canvas(self, height=height, highlightthickness=0)
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self.labels: list[str] = []
        self.series: list[tuple[str, list[Decimal], str]] = []
        self.line = False
        self.forecast_from: int | None = None
        self.horizontal = False
        self.on_select = on_select
        self.canvas.bind("<Configure>", lambda _event: self.draw())
        self.canvas.bind("<Button-1>", self._select)
        add_theme_listener(self, lambda _colors: self.draw())

    def set_data(self, labels, series, *, line: bool = False, forecast_from=None, horizontal=False) -> None:
        self.labels, self.series = list(labels), series
        self.line, self.forecast_from, self.horizontal = line, forecast_from, horizontal
        self.draw()

    def _select(self, event) -> None:
        if not self.on_select or not self.labels:
            return
        slot = (self.canvas.winfo_width() - 70) / len(self.labels)
        index = int((event.x - 55) / max(slot, 1))
        if not self.horizontal and 0 <= index < len(self.labels):
            self.on_select(index)

    def draw(self) -> None:
        canvas, colors = self.canvas, palette()
        canvas.configure(background=colors["field"])
        canvas.delete("all")
        width, height = canvas.winfo_width(), canvas.winfo_height()
        if width < 100 or height < 80:
            return
        if not self.labels:
            canvas.create_text(width / 2, height / 2, text="No records for this selection.", fill=colors["hint"])
            return
        if self.horizontal:
            values = self.series[0][1]
            largest = max([*values, Decimal(1)])
            slot = (height - 12) / len(self.labels)
            left = min(180, width * 0.4)
            for index, (label, value) in enumerate(zip(self.labels, values)):
                y = index * slot + 6
                right = left + float(value / largest) * max(width - left - 85, 1)
                canvas.create_text(left - 5, y + slot / 2, text=label[:28], anchor="e",
                                   fill=colors["fg"], font=("", 8))
                canvas.create_rectangle(left, y + 3, right, y + slot - 3, fill=colors["charge"], outline="")
                canvas.create_text(right + 4, y + slot / 2, text=cash(value), anchor="w",
                                   fill=colors["fg"], font=("", 8))
            return
        values = [value for _, amounts, _ in self.series for value in amounts]
        low, high = min([ZERO, *values]), max([Decimal(1), *values])
        left, top, bottom = 55, 28, height - 27
        slot = (width - left - 15) / len(self.labels)

        def y(value):
            return bottom - float((value - low) / (high - low)) * (bottom - top)

        baseline = y(ZERO)
        canvas.create_line(left, baseline, width - 10, baseline, fill=colors["border"])
        for value in (low, high):
            canvas.create_text(left - 4, y(value), text=f"{value:,.0f}", anchor="e",
                               fill=colors["hint"], font=("", 8))
        for index, label in enumerate(self.labels):
            x = left + slot * (index + 0.5)
            canvas.create_text(x, height - 12, text=label, fill=colors["hint"], font=("", 8))
        legend_x = left
        for name, amounts, role in self.series:
            color = colors[role]
            canvas.create_text(legend_x, 10, text=name, anchor="w", fill=color, font=("", 8))
            legend_x += len(name) * 6 + 20
            if self.line:
                points = []
                for index, value in enumerate(amounts):
                    x = left + slot * (index + 0.5)
                    points.extend((x, y(value)))
                    canvas.create_oval(x - 2, y(value) - 2, x + 2, y(value) + 2, fill=color, outline="")
                if len(points) >= 4:
                    canvas.create_line(*points, fill=color, width=2)
            else:
                series_index = [s[0] for s in self.series].index(name)
                bar_width = slot * 0.75 / max(len(self.series), 1)
                for index, value in enumerate(amounts):
                    x = left + slot * index + slot * 0.12 + bar_width * series_index
                    forecast_bar = self.forecast_from is not None and index >= self.forecast_from
                    fill = colors["warning"] if value < 0 else color
                    canvas.create_rectangle(
                        x, y(value), x + bar_width - 1, baseline, fill="" if forecast_bar else fill,
                        outline=fill, width=2 if forecast_bar else 1,
                    )
        if self.forecast_from is not None and self.forecast_from < len(self.labels):
            x = left + slot * self.forecast_from
            canvas.create_line(x, top, x, bottom, fill=colors["hint"], dash=(3, 3))
            canvas.create_text(x + 4, top, text="Forecast (outline)", anchor="nw",
                               fill=colors["hint"], font=("", 8))


ZERO = Decimal("0")
