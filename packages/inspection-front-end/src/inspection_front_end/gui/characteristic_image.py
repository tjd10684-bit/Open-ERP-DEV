"""Preview, choose and enlarge the image assigned to an inspection characteristic."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from qms_common.database import DatabaseError
from qms_common.document_store import DocumentStoreError
from qms_common.gui_helpers import center_window
from qms_common.folder_actions import open_in_file_manager

from ..modules.characteristic_images import (
    IMAGE_FILETYPES, ImageError, render_image, stock_image_folder, suggested_images, upload_image,
)


def choose_image_file(parent, folder: Path, title: str, *, current="", suggested: Path | None = None):
    folder = folder.resolve()
    if not folder.is_dir():
        raise ImageError(f"Image folder not found:\n{folder}")
    existing = Path(current).resolve() if current else None
    if existing and existing.is_file() and existing.is_relative_to(folder):
        suggested = existing
    selected = filedialog.askopenfilename(
        parent=parent, title=title, filetypes=IMAGE_FILETYPES,
        initialdir=str(suggested.parent if suggested else folder),
        initialfile=suggested.name if suggested else "",
    )
    if not selected:
        return None
    path = Path(selected).resolve()
    if not path.is_relative_to(folder):
        raise ImageError("Select an image from this folder.\nUse the upload button for a file stored elsewhere.")
    render_image(path, 360, 240)
    return path


class ImagePanel(ttk.Frame):
    def __init__(self, parent, *, enlarge=True, on_close=None, empty_message="No image for this characteristic"):
        super().__init__(parent, width=360, height=200)
        self.grid_propagate(False)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.path = ""
        self.error = None
        self._photo = None
        self._redraw_id = None
        self._viewer = None
        self._enlarge = enlarge
        self._on_close = on_close
        self._empty_message = empty_message
        self.canvas = tk.Canvas(self, width=1, height=1, highlightthickness=0, borderwidth=0)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.hint = ttk.Label(self, anchor="center", style="Hint.TLabel")
        self.hint.grid(row=1, column=0, sticky="ew")
        self.canvas.bind("<Configure>", self._queue_render)
        if enlarge:
            self.canvas.bind("<Button-1>", self.open_viewer)
        self.bind("<<ThemeChanged>>", self._queue_render)
        self.bind("<Destroy>", self._destroyed, add="+")
        self.show_image("")

    def show_image(self, path: str | Path) -> bool:
        value = str(path) if path else ""
        if value != self.path and self._viewer is not None and self._viewer.winfo_exists():
            self._viewer.close()
        self.path = value
        self._render()
        return bool(self.path) and self.error is None

    def _queue_render(self, _event=None):
        if self._redraw_id is not None:
            self.after_cancel(self._redraw_id)
        self._redraw_id = self.after(60, self._render)

    def _render(self):
        if self._redraw_id is not None:
            self.after_cancel(self._redraw_id)
            self._redraw_id = None
        width, height = max(1, self.canvas.winfo_width()), max(1, self.canvas.winfo_height())
        style = ttk.Style(self)
        self.canvas.configure(background=style.lookup("TFrame", "background") or "white", cursor="")
        self.canvas.delete("all")
        self._photo = None
        self.error = None
        message = self._empty_message
        if self.path:
            try:
                self._photo = tk.PhotoImage(
                    master=self.canvas, data=render_image(self.path, width, height),
                )
            except (ImageError, tk.TclError) as error:
                self.error = str(error)
                message = self.error
            else:
                self.canvas.create_image(width / 2, height / 2, image=self._photo, anchor="center")
                if self._enlarge:
                    self.canvas.configure(cursor="hand2")
        if self._photo is None:
            self.canvas.create_text(
                width / 2, height / 2, text=message, width=max(1, width - 16), justify="center",
                fill=style.lookup("TLabel", "foreground") or "black",
            )
        self.hint.configure(text="Click image to enlarge" if self._photo and self._enlarge else "")

    def open_viewer(self, _event=None):
        if not self.path or self.error:
            return
        if self._viewer is not None and self._viewer.winfo_exists():
            self._viewer.lift()
            return
        self._viewer = ImageViewer(self.winfo_toplevel(), self.path, on_close=self._on_close)

    def _destroyed(self, event):
        if event.widget is not self:
            return
        if self._redraw_id is not None:
            self.after_cancel(self._redraw_id)
            self._redraw_id = None
        if self._viewer is not None and self._viewer.winfo_exists():
            self._viewer.destroy()


class ImageViewer(tk.Toplevel):
    def __init__(self, parent, path: str, *, on_close=None):
        super().__init__(parent)
        self.title(f"Inspection Image - {Path(path).name}")
        self.transient(parent)
        self.geometry(f"{int(self.winfo_screenwidth() * .8)}x{int(self.winfo_screenheight() * .8)}")
        self._on_close = on_close
        self.view = ImagePanel(self, enlarge=False)
        self.view.pack(fill="both", expand=True, padx=10, pady=10)
        ttk.Label(self, text="Click image or press Esc to close", anchor="center").pack(fill="x", pady=(0, 10))
        self.view.canvas.bind("<Button-1>", self.close)
        self.bind("<Escape>", self.close)
        self.protocol("WM_DELETE_WINDOW", self.close)
        center_window(self, parent)
        self.view.show_image(path)
        self.grab_set()
        self.focus_set()

    def close(self, _event=None):
        self.destroy()
        if self._on_close is not None:
            self._on_close()


class ImagePicker(tk.Toplevel):
    """None cancels, an empty string removes the assignment, otherwise result is an absolute path."""

    def __init__(
        self, parent, *, balloon: str, description: str, method: str, current: str,
        custom_folder: Callable[[tk.Misc], Path | None],
    ):
        super().__init__(parent)
        self.title(f"Choose Inspection Image - Balloon {balloon}")
        self.transient(parent)
        self.geometry(f"{min(780, self.winfo_screenwidth() - 80)}x{min(620, self.winfo_screenheight() - 100)}")
        self.minsize(550, 420)
        self.result = None
        self._selected = current
        self._method = method
        self._description = description
        self._custom_folder = custom_folder
        self.columnconfigure(0, weight=1)
        self.rowconfigure(3, weight=1)
        ttk.Label(
            self, text=f"Balloon {balloon}: {description or '(no description)'}\nInspection method: {method or 'None'}",
            wraplength=680,
        ).grid(row=0, column=0, sticky="w", padx=12, pady=12)
        sources = ttk.Frame(self)
        sources.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 10))
        self.stock_button = ttk.Button(sources, text="Select Stock Image", command=self.select_stock)
        self.stock_button.pack(side="left")
        self.upload_button = ttk.Button(sources, text="Upload Custom Image", command=self.upload_custom)
        self.upload_button.pack(side="left", padx=8)
        self.custom_button = ttk.Button(sources, text="Select Custom Image", command=self.select_custom)
        self.custom_button.pack(side="left")
        self.filename_var = tk.StringVar(self, value=Path(current).name if current else "")
        ttk.Entry(self, textvariable=self.filename_var, state="readonly").grid(
            row=2, column=0, sticky="ew", padx=12, pady=(0, 8),
        )
        self.preview = ImagePanel(self, enlarge=False)
        self.preview.grid(row=3, column=0, sticky="nsew", padx=12)
        ttk.Label(
            self, text="Search in the file picker, then preview your choice here.\n"
            "Custom uploads remain in the part's folder even if you cancel. Removing an image only clears its assignment.",
            wraplength=680, style="Hint.TLabel",
        ).grid(row=4, column=0, sticky="w", padx=12, pady=10)
        buttons = ttk.Frame(self)
        buttons.grid(row=5, column=0, sticky="e", padx=12, pady=(0, 12))
        self.use_button = ttk.Button(buttons, text="Use Image", command=self.use_image)
        self.use_button.pack(side="left")
        ttk.Button(buttons, text="Remove Image", command=self.remove_image).pack(side="left", padx=8)
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="left")
        self.bind("<Escape>", lambda _event: self.destroy())
        center_window(self, parent)
        self.use_button.configure(state="normal" if self.preview.show_image(current) else "disabled")

    def _choose_from(self, folder: Path, title: str, *, suggested: Path | None = None):
        path = choose_image_file(self, folder, title, current=self._selected, suggested=suggested)
        if path is not None:
            self._select(path)

    def _select(self, path: Path):
        render_image(path, 360, 240)
        self._selected = str(path.resolve())
        self.filename_var.set(path.name)
        self.use_button.configure(state="normal" if self.preview.show_image(self._selected) else "disabled")

    def select_stock(self):
        try:
            folder = stock_image_folder()
            suggestions = suggested_images(folder, self._method, self._description)
            self._choose_from(folder, "Select Stock Image", suggested=suggestions[0] if suggestions else None)
        except (DatabaseError, DocumentStoreError, OSError, ValueError) as error:
            messagebox.showerror("Stock Images", str(error), parent=self)

    def upload_custom(self):
        source = filedialog.askopenfilename(parent=self, title="Upload Custom Image", filetypes=IMAGE_FILETYPES)
        if not source:
            return
        try:
            folder = self._custom_folder(self)
            if folder is not None:
                self._select(upload_image(source, folder))
        except (DatabaseError, DocumentStoreError, OSError, ValueError) as error:
            messagebox.showerror("Upload Custom Image", str(error), parent=self)

    def select_custom(self):
        try:
            folder = self._custom_folder(self)
            if folder is not None:
                self._choose_from(folder, "Select Custom Image")
        except (DatabaseError, DocumentStoreError, OSError, ValueError) as error:
            messagebox.showerror("Custom Images", str(error), parent=self)

    def use_image(self):
        try:
            if not self._selected:
                raise ImageError("Select an image first, or use Remove Image to clear the assignment.")
            render_image(self._selected, 360, 240)
        except ImageError as error:
            self.preview.show_image(self._selected)
            self.use_button.configure(state="disabled")
            messagebox.showerror("Inspection Image", str(error), parent=self)
            return
        self.result = self._selected
        self.destroy()

    def remove_image(self):
        self.result = ""
        self.destroy()

    def run(self):
        self.grab_set()
        self.focus_set()
        self.wait_window()
        return self.result


class StockImageManager(tk.Toplevel):
    """Manage shared images without needing or modifying a part or characteristic."""

    def __init__(self, parent, folder: Path):
        super().__init__(parent)
        self.folder = folder.resolve()
        self._selected = ""
        self.title("Stock Inspection Images")
        self.transient(parent)
        self.geometry(f"{min(780, self.winfo_screenwidth() - 80)}x{min(620, self.winfo_screenheight() - 100)}")
        self.minsize(550, 420)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(3, weight=1)
        ttk.Label(self, text=f"Shared stock image library:\n{self.folder}", wraplength=680).grid(
            row=0, column=0, sticky="w", padx=12, pady=12,
        )
        sources = ttk.Frame(self)
        sources.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 10))
        ttk.Button(sources, text="Select Stock Image", command=self.select_image).pack(side="left")
        ttk.Button(sources, text="Upload Stock Image", command=self.upload_image).pack(side="left", padx=8)
        ttk.Button(sources, text="Open Library Folder", command=self.open_folder).pack(side="left")
        self.filename_var = tk.StringVar(self)
        ttk.Entry(self, textvariable=self.filename_var, state="readonly").grid(
            row=2, column=0, sticky="ew", padx=12, pady=(0, 8),
        )
        self.preview = ImagePanel(self, enlarge=False, empty_message="Select a stock image to preview")
        self.preview.grid(row=3, column=0, sticky="nsew", padx=12)
        ttk.Label(
            self, text="Uploads are copied into the library folder you choose and are available to all parts.\n"
            "Search in the file picker. Renaming, moving or deleting images can break existing inspection-plan links.",
            wraplength=680, style="Hint.TLabel",
        ).grid(row=4, column=0, sticky="w", padx=12, pady=10)
        ttk.Button(self, text="Close", command=self.destroy).grid(row=5, column=0, sticky="e", padx=12, pady=(0, 12))
        self.bind("<Escape>", lambda _event: self.destroy())
        center_window(self, parent)

    def _select(self, path: Path):
        self._selected = str(path)
        self.filename_var.set(path.name)
        self.preview.show_image(path)

    def select_image(self):
        try:
            path = choose_image_file(self, self.folder, "Select Stock Image", current=self._selected)
            if path is not None:
                self._select(path)
        except (DocumentStoreError, OSError, ValueError) as error:
            messagebox.showerror("Stock Inspection Images", str(error), parent=self)

    def upload_image(self):
        source = filedialog.askopenfilename(parent=self, title="Upload Stock Image", filetypes=IMAGE_FILETYPES)
        if not source:
            return
        try:
            render_image(source, 360, 240)
            destination = filedialog.askdirectory(
                parent=self, title="Choose a Folder in the Stock Image Library",
                initialdir=str(Path(self._selected).parent if self._selected else self.folder),
                mustexist=True,
            )
            if not destination:
                return
            folder = Path(destination).resolve()
            if not folder.is_relative_to(self.folder):
                raise ImageError("Choose the stock image library or a folder inside it, not a part folder.")
            self._select(upload_image(source, folder))
        except (DocumentStoreError, OSError, ValueError) as error:
            messagebox.showerror("Upload Stock Image", str(error), parent=self)

    def open_folder(self):
        try:
            if not self.folder.is_dir():
                raise ImageError(f"Image folder not found:\n{self.folder}")
            open_in_file_manager(self.folder, self, "Stock Inspection Images")
        except (DocumentStoreError, OSError) as error:
            messagebox.showerror("Stock Inspection Images", str(error), parent=self)

    def run(self):
        self.grab_set()
        self.focus_set()
        self.wait_window()
