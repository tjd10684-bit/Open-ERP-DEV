"""Drag-to-reorder Treeview headings with per-user, per-view layouts."""

from __future__ import annotations

import json
import tkinter as tk
from pathlib import Path
from tempfile import NamedTemporaryFile
from tkinter import messagebox, ttk

from .database import get_config_dir
from .theme import theme_menu


class ColumnLayout:
    def __init__(self, tree: ttk.Treeview, view_key: str = "", *, footer: ttk.Treeview | None = None) -> None:
        self.tree = tree
        self._footer = footer
        self._view_key = ""
        self._default: tuple[str, ...] = ()
        self._source = ""
        self._start_x = 0
        self._dragging = False
        self._scroll_timer: str | None = None
        self._cue = ttk.Label(tree, relief="solid", padding=3)
        self._menu = tk.Menu(tree, tearoff=False)
        self._menu.add_command(label="Reset Column Order", command=self.reset)
        tree.bind("<ButtonPress-1>", self.press, add="+")
        tree.bind("<B1-Motion>", self._motion, add="+")
        tree.bind("<ButtonRelease-1>", self._release, add="+")
        tree.bind("<Escape>", self._cancel, add="+")
        tree.bind("<Destroy>", self._cancel, add="+")
        tree.bind("<Button-3>", self._heading_menu, add="+")
        if view_key:
            self.show(view_key)

    def _path(self) -> Path:
        return get_config_dir() / f"{self._view_key}.json"

    def show(self, view_key: str, default: tuple[str, ...] | None = None) -> None:
        """Use a stable settings key and only the columns applicable to this view."""
        if default is None:
            default = tuple(self.tree["columns"])
        if (view_key, default) == (self._view_key, self._default):
            return
        self._cancel()
        self._view_key = view_key
        self._default = default
        order = default
        try:
            saved = json.loads(self._path().read_text(encoding="utf-8"))
            if not isinstance(saved, list) or not all(isinstance(item, str) for item in saved):
                raise ValueError("Expected a list of column names.")
            # Keep surviving columns in saved order and append newly introduced columns.
            order = tuple(dict.fromkeys([*(item for item in saved if item in default), *default]))
        except FileNotFoundError:
            pass  # First use, or this view was reset.
        except (OSError, ValueError) as error:
            messagebox.showwarning("Column Order", f"Could not load the saved layout. "
                                   f"Showing the default order.\n\n{error}", parent=self.tree)
        self._apply(order)

    def _apply(self, order: tuple[str, ...] | list[str]) -> None:
        self.tree.configure(displaycolumns=order)
        if self._footer is not None:
            self._footer.configure(displaycolumns=order)

    def _heading_menu(self, event: tk.Event) -> str | None:
        if not self._view_key or self.tree.identify_region(event.x, event.y) != "heading":
            return None
        theme_menu(self._menu)
        try:
            self._menu.tk_popup(event.x_root, event.y_root)
        finally:
            self._menu.grab_release()
        return "break"

    def reset(self) -> None:
        try:
            self._path().unlink(missing_ok=True)
        except OSError as error:
            messagebox.showerror("Column Order", f"Could not reset the layout:\n{error}", parent=self.tree)
            return
        self._apply(self._default)

    def _save(self, order: list[str]) -> None:
        temporary = None
        try:
            path = self._path()
            with NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(order, stream)
            temporary.replace(path)
        except OSError as error:
            messagebox.showerror("Column Order", f"Could not save the layout:\n{error}", parent=self.tree)
            return
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        self._apply(order)

    def _heading(self, x: int, y: int) -> str:
        if self.tree.identify_region(x, y) not in ("heading", "separator"):
            return ""
        column = self.tree.identify_column(x)
        return column if column == "#0" else self.tree.column(column, "id")

    def press(self, event: tk.Event) -> str | None:
        if not self._view_key or self.tree.identify_region(event.x, event.y) != "heading":
            return None  # Let Tk resize separators and select rows normally.
        self.tree.focus_set()
        self._source = self._heading(event.x, event.y)
        self._start_x = event.x
        return "break"

    def _motion(self, event: tk.Event) -> str | None:
        if not self._source:
            return None
        if abs(event.x - self._start_x) >= 5:
            self._dragging = True
        if self._dragging and self._source != "#0":
            self._preview(event.x, event.y)
        return "break"

    def _preview(self, x: int, y: int) -> None:
        self._stop_scroll()
        width = self.tree.winfo_width()
        target = self._heading(x, y) if 0 <= x < width else ""
        if target and target not in (self._source, "#0"):
            columns = self.tree["displaycolumns"]
            side = "before" if columns.index(target) < columns.index(self._source) else "after"
            self._cue.configure(text=f"Drop {side} {self.tree.heading(target, 'text')}")
            self._cue.place(x=max(0, min(x, width - self._cue.winfo_reqwidth())), y=y + 16)
        else:
            self._cue.place_forget()
        direction = -1 if x < 20 else 1 if x >= width - 20 else 0
        left, right = self.tree.xview()
        if (direction == -1 and left > 0) or (direction == 1 and right < 1):
            def scroll() -> None:
                self._scroll_timer = None
                self.tree.xview_scroll(direction * 24, "units")
                self._preview(x, y)
            self._scroll_timer = self.tree.after(60, scroll)

    def _release(self, event: tk.Event) -> str | None:
        if not self._source:
            return None
        source, dragging = self._source, self._dragging
        self._cancel()
        target = self._heading(event.x, event.y) if 0 <= event.x < self.tree.winfo_width() else ""
        if not dragging:
            if target == source and (command := self.tree.heading(source, "command")):
                self.tree.tk.call("uplevel", "#0", command)
        elif target and "#0" not in (target, source) and target != source:
            order = list(self.tree["displaycolumns"])
            destination = order.index(target)
            order.remove(source)
            order.insert(destination, source)
            self._save(order)
        return "break"

    def _stop_scroll(self) -> None:
        if self._scroll_timer is not None:
            self.tree.after_cancel(self._scroll_timer)
            self._scroll_timer = None

    def _cancel(self, event: tk.Event | None = None) -> str | None:
        if not self._source:
            return None
        self._source = ""
        self._dragging = False
        self._stop_scroll()
        if self._cue.winfo_exists():
            self._cue.place_forget()
        return "break"
