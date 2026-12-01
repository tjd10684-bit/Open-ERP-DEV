"""File inputs that accept a Browse dialog or a file dragged in from Explorer.

Drag and drop uses the optional ``tkinterdnd2`` package. It is loaded into the running Tk
interpreter the first time a drop target is registered. When it is missing or cannot load,
the fields keep working with Browse only.
"""

from __future__ import annotations

import os
import tkinter as tk
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .document_store import DocumentStoreError, make_link, resolve_link

DISABLE_ENV = "OPEN_ERP_DISABLE_DRAG_AND_DROP"
_DND_FILES = "DND_Files"
_DROP_REGISTERED = "_open_erp_drop_registered"

FileTypes = Sequence[tuple[str, str]]
DropHandler = Callable[..., object]


def enable_drag_and_drop(widget: tk.Misc) -> bool:
    """Load tkdnd into ``widget``'s interpreter once; False when unavailable."""
    root = widget._root()
    cached = getattr(root, "_open_erp_dnd", None)
    if cached is not None:
        return cached
    available = False
    if not os.environ.get(DISABLE_ENV):
        try:
            from tkinterdnd2 import TkinterDnD

            TkinterDnD.require(root)
            available = True
        except (ImportError, RuntimeError, tk.TclError):
            available = False
    root._open_erp_dnd = available  # type: ignore[attr-defined]
    return available


def dropped_paths(widget: tk.Misc, data: str) -> list[Path]:
    """Split tkdnd's drop data (a Tcl list; paths with spaces are braced) into paths."""
    return [Path(item) for item in widget.tk.splitlist(data) if str(item).strip()]


def _descendants(widget: tk.Misc) -> Iterable[tk.Misc]:
    yield widget
    for child in widget.winfo_children():
        if isinstance(child, (tk.Toplevel, tk.Menu)):
            continue
        yield from _descendants(child)


def register_file_drop(
    widget: tk.Misc, on_drop: DropHandler, *, include_children: bool = False, with_position: bool = False
) -> bool:
    """Call ``on_drop(paths)`` when files are dropped on ``widget``.

    With ``with_position`` the handler is called as ``on_drop(paths, (x_root, y_root))`` so it
    can tell which row or area the files were dropped on.

    With ``include_children`` every descendant is registered too, except widgets that already
    have their own drop handling (such as a FileField inside the area). Returns False, and
    registers nothing, when drag and drop is unavailable.
    """
    if not enable_drag_and_drop(widget):
        return False

    def handle(event: object) -> str:
        paths = dropped_paths(widget, getattr(event, "data", ""))
        if paths:
            if with_position:
                position = (int(getattr(event, "x_root", 0) or 0), int(getattr(event, "y_root", 0) or 0))
                on_drop(paths, position)
            else:
                on_drop(paths)
        return "copy"

    for target in _descendants(widget) if include_children else [widget]:
        if getattr(target, _DROP_REGISTERED, False):
            continue
        target.drop_target_register(_DND_FILES)  # type: ignore[attr-defined]
        target.dnd_bind("<<Drop>>", handle)  # type: ignore[attr-defined]
        setattr(target, _DROP_REGISTERED, True)
    return True


def extensions_from_filetypes(filetypes: FileTypes) -> frozenset[str]:
    """Lower-case suffixes allowed by ``filetypes``; empty when any file is accepted."""
    suffixes: set[str] = set()
    for _label, patterns in filetypes:
        for pattern in patterns.split():
            if pattern in {"*", "*.*"}:
                return frozenset()
            if pattern.startswith("*."):
                suffixes.add(pattern[1:].lower())
    return frozenset(suffixes)


def single_file_from_drop(
    paths: Sequence[Path], extensions: Iterable[str] = (), *, kind: str = "file"
) -> tuple[Path | None, str]:
    """The one acceptable file in ``paths``, or None and a message explaining why not."""
    allowed = {suffix.lower() for suffix in extensions}
    if len(paths) != 1:
        return None, f"Drop one {kind} at a time."
    path = Path(paths[0])
    if path.is_dir():
        return None, f"Drop a {kind}, not a folder."
    if not path.is_file():
        return None, f"The dropped item is not a file that can be opened:\n{path}"
    if allowed and path.suffix.lower() not in allowed:
        expected = ", ".join(sorted(allowed))
        return None, f"{path.name} is not a {kind} ({expected})."
    return path, ""


class FileField(ttk.Frame):
    """Entry + Browse button that also accepts a dropped file.

    ``variable`` holds the stored value. With ``root_provider`` (the document root, or None when
    unavailable), files inside the root are stored as root-relative links; otherwise the
    absolute path is stored. ``on_change(path)`` runs after a Browse or drop selection.
    """

    def __init__(
        self,
        parent: tk.Misc,
        *,
        variable: tk.StringVar | None = None,
        title: str = "Select File",
        filetypes: FileTypes = (("All Files", "*.*"),),
        kind: str = "file",
        on_change: Callable[[Path], object] | None = None,
        readonly: bool = False,
        root_provider: Callable[[], Path | None] | None = None,
        browse_text: str = "Browse",
        initialdir: Callable[[], str | Path | None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.variable = variable if variable is not None else tk.StringVar()
        self.title = title
        self.filetypes = list(filetypes)
        self.extensions = extensions_from_filetypes(self.filetypes)
        self.kind = kind
        self.on_change = on_change
        self.root_provider = root_provider
        self.initialdir = initialdir
        self.columnconfigure(0, weight=1)

        self.entry = ttk.Entry(self, textvariable=self.variable, state="readonly" if readonly else "normal")
        self.entry.grid(row=0, column=0, sticky="ew")
        self.status_label = ttk.Label(self, text="Not found", style="Warning.TLabel")
        self.status_label.grid(row=0, column=1, padx=(6, 0))
        self.button = ttk.Button(self, text=browse_text, command=self.browse)
        self.button.grid(row=0, column=2, padx=(6, 0))

        self.drop_enabled = register_file_drop(self, self.handle_drop, include_children=True)
        self._trace = self.variable.trace_add("write", lambda *_args: self.refresh_status())
        self.bind("<Destroy>", self._on_destroy, add="+")
        self.refresh_status()

    def _on_destroy(self, event: tk.Event) -> None:
        if event.widget is self:
            try:
                self.variable.trace_remove("write", self._trace)
            except tk.TclError:
                pass

    def _document_root(self) -> Path | None:
        return self.root_provider() if self.root_provider else None

    def path(self) -> Path | None:
        """The selected file as an absolute path, or None when empty or unresolvable."""
        value = self.variable.get().strip()
        if not value:
            return None
        if self.root_provider is not None:
            try:
                return resolve_link(value, self._document_root())
            except DocumentStoreError:
                return None
        path = Path(value)
        return path if path.is_absolute() else None

    def refresh_status(self) -> None:
        path = self.path()
        if path is not None and not path.exists():
            self.status_label.grid()
        else:
            self.status_label.grid_remove()

    def set_path(self, path: str | Path) -> None:
        """Store ``path`` (as a link when it is inside the document root) and notify."""
        selected = Path(path)
        self.variable.set(make_link(selected, self._document_root()) if self.root_provider else str(selected))
        if self.on_change is not None:
            self.on_change(selected)

    def browse(self) -> None:
        current = self.path()
        start = self.initialdir() if self.initialdir else None
        if start is None and current is not None:
            start = current.parent
        selected = filedialog.askopenfilename(
            parent=self.winfo_toplevel(),
            title=self.title,
            filetypes=self.filetypes,
            initialdir=str(start) if start and Path(start).is_dir() else None,
        )
        if selected:
            self.set_path(selected)

    def handle_drop(self, paths: Sequence[Path]) -> None:
        selected, problem = single_file_from_drop(paths, self.extensions, kind=self.kind)
        if selected is None:
            messagebox.showwarning(self.title, problem, parent=self.winfo_toplevel())
            return
        self.set_path(selected)
