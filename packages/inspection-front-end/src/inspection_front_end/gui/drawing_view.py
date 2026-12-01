"""Show an inspection drawing with one dimension highlighted.

Balloon locations are stored the way PyMuPDF reports text: points on the unrotated page,
top-left origin. They are mapped through the page rotation for display and back again
when a location is drawn by hand.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys
import tkinter as tk
from tkinter import ttk

from qms_common.database import get_config_dir
from qms_common.save_shortcut import SaveButton

HIGHLIGHT = "#ff8c00"
_MAX_ZOOM = 6.0
_MAX_PIXELS = 7000

_PREFERENCES_FILE = "preferences.json"
_GEOMETRY_KEY = "inspection_drawing_window"
_DEFAULT_GEOMETRY = "900x650"
_MIN_WIDTH, _MIN_HEIGHT = 300, 200
_GEOMETRY_PATTERN = re.compile(r"^(\d+)x(\d+)\+(-?\d+)\+(-?\d+)$")


def load_window_placement() -> dict | None:
    """The drawing window's saved size/position on this computer, or None."""
    try:
        data = json.loads((get_config_dir() / _PREFERENCES_FILE).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    placement = data.get(_GEOMETRY_KEY) if isinstance(data, dict) else None
    if not isinstance(placement, dict) or not isinstance(placement.get("geometry"), str):
        return None
    if not _GEOMETRY_PATTERN.match(placement["geometry"]):
        return None
    return {"geometry": placement["geometry"], "zoomed": bool(placement.get("zoomed"))}


def save_window_placement(geometry: str, zoomed: bool = False) -> None:
    if not _GEOMETRY_PATTERN.match(geometry or ""):
        return
    path = get_config_dir() / _PREFERENCES_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    data[_GEOMETRY_KEY] = {"geometry": geometry, "zoomed": bool(zoomed)}
    try:
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass  # Losing the window position isn't worth interrupting an inspection over.


def _title_bar_visible(widget: tk.Misc, x: int, y: int, width: int) -> bool:
    """True when the top strip of a window at (x, y) lands on a connected monitor."""
    probe = (x + 10, y + 5, x + max(width - 10, 11), y + 30)
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            rect = wintypes.RECT(*probe)
            return bool(ctypes.windll.user32.MonitorFromRect(ctypes.byref(rect), 0))  # 0 = MONITOR_DEFAULTTONULL
        except (AttributeError, OSError):
            pass
    left, top = widget.winfo_vrootx(), widget.winfo_vrooty()
    right = left + widget.winfo_vrootwidth()
    bottom = top + widget.winfo_vrootheight()
    return probe[2] > left and probe[0] < right and probe[3] > top and probe[1] < bottom


def restorable_geometry(widget: tk.Misc, placement: dict | None) -> str:
    """The saved geometry when it still fits a connected monitor; otherwise just its size."""
    if not placement:
        return _DEFAULT_GEOMETRY
    match = _GEOMETRY_PATTERN.match(placement["geometry"])
    width = max(_MIN_WIDTH, int(match.group(1)))
    height = max(_MIN_HEIGHT, int(match.group(2)))
    x, y = int(match.group(3)), int(match.group(4))
    if _title_bar_visible(widget, x, y, width):
        return f"{width}x{height}+{x}+{y}"  # Tk writes left/above-primary monitors as +-N
    # Its monitor is gone (unplugged/rearranged): keep the size, let Windows place it.
    return f"{width}x{height}"


def _add_maximize_button(window: tk.Misc) -> None:
    """Give a Toplevel the standard maximize box (Windows only; a no-op elsewhere).

    Tk reports the native maximize/restore as state "zoomed"/"normal", so the
    placement save in DrawingWindow picks it up without any extra wiring.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes

        user32 = ctypes.windll.user32
        hwnd = user32.GetParent(window.winfo_id())
        if not hwnd:
            return
        style = user32.GetWindowLongW(hwnd, -16)  # GWL_STYLE
        user32.SetWindowLongW(hwnd, -16, style | 0x00010000)  # WS_MAXIMIZEBOX
        # Tell Windows the frame changed so the new title-bar button is drawn.
        user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0027)  # NOMOVE|NOSIZE|NOZORDER|FRAMECHANGED
    except (AttributeError, OSError):
        pass


class DrawingError(RuntimeError):
    """Raised when a drawing PDF cannot be opened or shown."""


def balloon_location(source) -> tuple[int, tuple[float, float, float, float]] | None:
    """Return (page, (x0, y0, x1, y1)) from a characteristic or plan-row dict, or None
    when no location was recorded. Page numbers start at 1."""
    def get(name):
        value = source.get(name) if isinstance(source, dict) else getattr(source, name, None)
        try:
            return float(value or 0)
        except (TypeError, ValueError):
            return 0.0

    width, height = get("pdf_width"), get("pdf_height")
    if width <= 0 or height <= 0:
        return None
    x, y = get("pdf_x"), get("pdf_y")
    return max(1, int(get("pdf_page"))), (x, y, x + width, y + height)


class DrawingCanvas(ttk.Frame):
    """A PDF page scaled to fit, with an optional highlight box.

    Mouse wheel zooms around the pointer and dragging pans (right button when ``pick`` is
    on, where the left button draws a box and calls ``on_box_drawn(page, rect)``)."""

    def __init__(self, parent, *, pick: bool = False, on_box_drawn=None):
        super().__init__(parent)
        self.pick = pick
        self.on_box_drawn = on_box_drawn
        self.document = None
        self.path: Path | None = None
        self.page_number = 1
        self.box = None
        self.label = ""
        self.zoom = 1.0
        self._scale = 1.0
        self._origin = (0.0, 0.0)
        self._photo = None
        self._render_key = None
        self._resize_id = None
        self._drag = None
        self._rubber = None
        self.canvas = tk.Canvas(self, background="#3a3a3a", highlightthickness=0, cursor="fleur")
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self.canvas.bind("<Configure>", self._on_resize)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        pan_button = 3 if pick else 1
        self.canvas.bind(f"<ButtonPress-{pan_button}>", self._pan_start)
        self.canvas.bind(f"<B{pan_button}-Motion>", self._pan_move)
        if pick:
            self.canvas.configure(cursor="crosshair")
            self.canvas.bind("<ButtonPress-1>", self._pick_start)
            self.canvas.bind("<B1-Motion>", self._pick_move)
            self.canvas.bind("<ButtonRelease-1>", self._pick_end)
        self.bind("<Destroy>", lambda event: self.close() if event.widget is self else None, add="+")

    # ---- document -------------------------------------------------------------------------

    def open(self, path) -> None:
        path = Path(path)
        if self.document is not None and self.path == path:
            return
        try:
            import fitz
            document = fitz.open(path)
        except Exception as error:  # noqa: BLE001 - PyMuPDF raises several error types.
            raise DrawingError(f"Could not open the drawing:\n{path}\n\n{error}") from error
        self.close()
        self.document, self.path = document, path
        self.page_number, self.box, self.label = 1, None, ""

    def close(self) -> None:
        if self.document is not None:
            self.document.close()
        self.document, self.path = None, None
        self._photo, self._render_key = None, None
        if self.canvas.winfo_exists():
            self.canvas.delete("all")

    @property
    def page_count(self) -> int:
        return len(self.document) if self.document is not None else 0

    def show(self, page: int = 1, box=None, label: str = "") -> None:
        """Show ``page`` fitted to the window with ``box`` (unrotated page points) outlined."""
        if self.document is None:
            return
        self.page_number = min(max(1, page), self.page_count)
        self.box, self.label = box, label
        self.zoom = 1.0
        self.render(recentre=True)

    def message(self, text: str) -> None:
        self.close()
        self.canvas.create_text(
            self.canvas.winfo_width() // 2 or 200, self.canvas.winfo_height() // 2 or 100,
            text=text, fill="#dddddd", font=("Segoe UI", 11), tags="message",
        )

    # ---- drawing -------------------------------------------------------------------------

    def _page(self):
        return self.document[self.page_number - 1]

    def _fit_scale(self, page) -> float:
        width, height = max(self.canvas.winfo_width(), 50), max(self.canvas.winfo_height(), 50)
        return min((width - 16) / page.rect.width, (height - 16) / page.rect.height)

    def render(self, recentre: bool = False) -> None:
        if self.document is None:
            return
        import fitz

        page = self._page()
        scale = self._fit_scale(page) * self.zoom
        scale = min(scale, _MAX_PIXELS / max(page.rect.width, page.rect.height))
        key = (self.page_number, round(scale, 4))
        if key != self._render_key:
            pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
            self._photo = tk.PhotoImage(master=self.canvas, data=pixmap.tobytes("ppm"))
            self._render_key = key
        if recentre:
            self._origin = (
                (self.canvas.winfo_width() - page.rect.width * scale) / 2,
                (self.canvas.winfo_height() - page.rect.height * scale) / 2,
            )
        self._scale = scale
        self.canvas.delete("all")
        self.canvas.create_image(*self._origin, image=self._photo, anchor="nw", tags="page")
        self._draw_box()

    def _to_canvas(self, rect) -> tuple[float, float, float, float]:
        import fitz

        shown = fitz.Rect(rect) * self._page().rotation_matrix
        shown.normalize()
        x, y = self._origin
        return (x + shown.x0 * self._scale, y + shown.y0 * self._scale,
                x + shown.x1 * self._scale, y + shown.y1 * self._scale)

    def _to_page(self, x0, y0, x1, y1) -> tuple[float, float, float, float]:
        import fitz

        ox, oy = self._origin
        shown = fitz.Rect(
            (min(x0, x1) - ox) / self._scale, (min(y0, y1) - oy) / self._scale,
            (max(x0, x1) - ox) / self._scale, (max(y0, y1) - oy) / self._scale,
        )
        rect = shown * self._page().derotation_matrix
        rect.normalize()
        return (round(rect.x0, 2), round(rect.y0, 2), round(rect.x1, 2), round(rect.y1, 2))

    def _draw_box(self) -> None:
        if self.box is None:
            return
        x0, y0, x1, y1 = self._to_canvas(self.box)
        pad = 4
        self.canvas.create_rectangle(x0 - pad, y0 - pad, x1 + pad, y1 + pad,
                                     outline=HIGHLIGHT, width=3, tags="highlight")
        if self.label:
            text = self.canvas.create_text(x0 - pad, y0 - pad - 3, text=self.label, anchor="sw",
                                           fill="black", font=("Segoe UI", 10, "bold"), tags="highlight")
            self.canvas.create_rectangle(*self.canvas.bbox(text), fill=HIGHLIGHT, outline=HIGHLIGHT,
                                         tags="highlight")
            self.canvas.tag_raise(text)

    # ---- events --------------------------------------------------------------------------

    def _on_resize(self, _event=None) -> None:
        if self._resize_id is not None:
            self.after_cancel(self._resize_id)
        self._resize_id = self.after(120, self._resized)

    def _resized(self) -> None:
        self._resize_id = None
        if self.document is not None:
            self.render(recentre=self.zoom == 1.0)

    def _on_wheel(self, event) -> None:
        if self.document is None:
            return
        old = self._scale
        self.zoom = min(max(self.zoom * (1.25 if event.delta > 0 else 0.8), 1.0), _MAX_ZOOM)
        if self.zoom == 1.0:
            self.render(recentre=True)
            return
        new = min(self._fit_scale(self._page()) * self.zoom,
                  _MAX_PIXELS / max(self._page().rect.width, self._page().rect.height))
        x, y = self._origin
        self._origin = (event.x - (event.x - x) * new / old, event.y - (event.y - y) * new / old)
        self.render()

    def fit(self) -> None:
        self.zoom = 1.0
        self.render(recentre=True)

    def _pan_start(self, event) -> None:
        self._drag = (event.x, event.y)

    def _pan_move(self, event) -> None:
        if self._drag is None or self.document is None:
            return
        dx, dy = event.x - self._drag[0], event.y - self._drag[1]
        self._drag = (event.x, event.y)
        self._origin = (self._origin[0] + dx, self._origin[1] + dy)
        self.canvas.move("all", dx, dy)

    def _pick_start(self, event) -> None:
        if self.document is None:
            return
        self._rubber = (event.x, event.y, self.canvas.create_rectangle(
            event.x, event.y, event.x, event.y, outline=HIGHLIGHT, width=2, dash=(4, 2)))

    def _pick_move(self, event) -> None:
        if self._rubber is not None:
            x, y, item = self._rubber
            self.canvas.coords(item, x, y, event.x, event.y)

    def _pick_end(self, event) -> None:
        if self._rubber is None:
            return
        x, y, item = self._rubber
        self._rubber = None
        self.canvas.delete(item)
        if abs(event.x - x) < 4 or abs(event.y - y) < 4:
            return
        self.box = self._to_page(x, y, event.x, event.y)
        self.render()
        if self.on_box_drawn is not None:
            self.on_box_drawn(self.page_number, self.box)


class _PageBar(ttk.Frame):
    """Fit and page buttons shared by both drawing windows."""

    def __init__(self, parent, view: DrawingCanvas, on_page=None):
        super().__init__(parent)
        self.view = view
        self.on_page = on_page
        self.page_var = tk.StringVar()
        ttk.Button(self, text="Fit", width=5, command=view.fit).pack(side=tk.LEFT)
        self.previous = ttk.Button(self, text="< Page", command=lambda: self.turn(-1))
        self.previous.pack(side=tk.LEFT, padx=(8, 0))
        ttk.Label(self, textvariable=self.page_var).pack(side=tk.LEFT, padx=6)
        self.next = ttk.Button(self, text="Page >", command=lambda: self.turn(1))
        self.next.pack(side=tk.LEFT)

    def turn(self, step: int) -> None:
        view = self.view
        page = view.page_number + step
        if view.document is None or not 1 <= page <= view.page_count:
            return
        view.show(page)
        if self.on_page is not None:
            self.on_page(page)
        self.refresh()

    def refresh(self) -> None:
        view = self.view
        count = view.page_count
        self.page_var.set(f"Page {view.page_number} of {count}" if count else "")
        state = "normal" if count > 1 else "disabled"
        self.previous.configure(state=state)
        self.next.configure(state=state)


class DrawingWindow(tk.Toplevel):
    """A separate window that follows the inspection: the current balloon is boxed.

    Its size, position and maximized state are remembered on this computer, so it reopens
    where it was last placed (e.g. on a second monitor), even after Open ERP restarts.
    """

    _SAVE_DELAY_MS = 500

    def __init__(self, parent, title: str = "Inspection Drawing"):
        super().__init__(parent)
        self.title(title)
        placement = load_window_placement()
        self.geometry(restorable_geometry(self, placement))
        if placement and placement["zoomed"]:
            try:
                self.state("zoomed")
            except tk.TclError:
                pass
        self._save_job = None
        self.status_var = tk.StringVar()
        top = ttk.Frame(self, padding=(8, 6))
        top.pack(fill=tk.X)
        self.view = DrawingCanvas(self)
        self.page_bar = _PageBar(top, self.view)
        self.page_bar.pack(side=tk.LEFT)
        ttk.Label(top, textvariable=self.status_var).pack(side=tk.LEFT, padx=(16, 0))
        ttk.Label(self, text="Mouse wheel zooms, drag to pan, Fit shows the whole sheet.",
                  style="Hint.TLabel", padding=(8, 0, 8, 6)).pack(side=tk.BOTTOM, anchor=tk.W)
        self.view.pack(fill=tk.BOTH, expand=True)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Configure>", self._placement_changed, add="+")
        self.update_idletasks()  # the window must exist before its frame can be restyled
        _add_maximize_button(self)

    def _placement_changed(self, event=None) -> None:
        if event is not None and event.widget is not self:
            return
        if self._save_job is not None:
            self.after_cancel(self._save_job)
        self._save_job = self.after(self._SAVE_DELAY_MS, self.remember_placement)

    def remember_placement(self) -> None:
        """Save the current size/position (the normal size when maximized)."""
        self._save_job = None
        if not self.winfo_exists() or not self.winfo_ismapped():
            return
        state = self.state()
        if state == "zoomed":
            # Keep the last normal geometry so un-maximizing later still restores sensibly.
            previous = load_window_placement()
            geometry = previous["geometry"] if previous else self.geometry()
            save_window_placement(geometry, zoomed=True)
        elif state == "normal":
            save_window_placement(self.geometry())

    def close(self) -> None:
        if self.winfo_exists():
            if self._save_job is not None:
                self.after_cancel(self._save_job)
            self.remember_placement()
            self.destroy()

    def show_pdf(self, path) -> None:
        """Open ``path`` (raises DrawingError) unless it is already shown."""
        self.view.open(path)
        self.page_bar.refresh()

    def show_message(self, text: str) -> None:
        self.view.message(text)
        self.status_var.set("")
        self.page_bar.refresh()

    def highlight(self, characteristic) -> None:
        """Box ``characteristic`` (or just keep the page when it is None)."""
        if self.view.document is None:
            return
        if characteristic is None:
            self.view.show(self.view.page_number)
            self.status_var.set("")
        else:
            label = f"Balloon {characteristic.balloon}"
            location = balloon_location(characteristic)
            if location is None:
                self.view.show(self.view.page_number)
                self.status_var.set(f"{label}: no location stored. Set one in Inspection Plan > Set Location...")
            else:
                page, box = location
                self.view.show(page, box, label)
                self.status_var.set(f"{label}: {characteristic.description or ''}".rstrip(": "))
        self.page_bar.refresh()


class LocationPicker(tk.Toplevel):
    """Modal dialog for drawing a balloon's location box on the plan PDF.

    ``result`` is None when cancelled, ``{}`` to clear the location, else the plan-row
    location fields."""

    def __init__(self, parent, pdf_path, balloon: str, location=None):
        super().__init__(parent)
        self.title(f"Set Location - Balloon {balloon}")
        self.geometry("1000x720")
        self.transient(parent)
        self.result = None
        self.picked = None
        self.balloon = balloon
        top = ttk.Frame(self, padding=(8, 6))
        top.pack(fill=tk.X)
        self.view = DrawingCanvas(self, pick=True, on_box_drawn=self._picked)
        self.page_bar = _PageBar(top, self.view, on_page=self._page_turned)
        self.page_bar.pack(side=tk.LEFT)
        buttons = ttk.Frame(top)
        buttons.pack(side=tk.RIGHT)
        self.save_button = SaveButton(buttons, text="Save Location", command=self._save, state="disabled")
        self.save_button.pack(side=tk.LEFT)
        ttk.Button(buttons, text="Clear Location", command=self._clear).pack(side=tk.LEFT, padx=6)
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side=tk.LEFT)
        ttk.Label(self, text="Drag a box around the dimension. Mouse wheel zooms, right-drag pans.",
                  style="Hint.TLabel", padding=(8, 0, 8, 6)).pack(side=tk.BOTTOM, anchor=tk.W)
        self.view.pack(fill=tk.BOTH, expand=True)
        self.view.open(pdf_path)
        page, box = location if location else (1, None)
        self.page_bar.refresh()
        self.after_idle(lambda: self._first_show(page, box))
        self.bind("<Escape>", lambda _event: self.destroy())

    def _first_show(self, page, box) -> None:
        if self.winfo_exists():
            self.view.show(page, box, f"Balloon {self.balloon}")
            self.page_bar.refresh()

    def _page_turned(self, _page) -> None:
        self.picked = None
        self.save_button.configure(state="disabled")

    def _picked(self, page, box) -> None:
        self.picked = (page, box)
        self.view.label = f"Balloon {self.balloon}"
        self.view.render()
        self.save_button.configure(state="normal")

    def _save(self) -> None:
        page, (x0, y0, x1, y1) = self.picked
        self.result = {"pdf_page": page, "pdf_x": x0, "pdf_y": y0,
                       "pdf_width": round(x1 - x0, 2), "pdf_height": round(y1 - y0, 2)}
        self.destroy()

    def _clear(self) -> None:
        self.result = {}
        self.destroy()

    def run(self):
        self.grab_set()
        self.focus_set()
        self.wait_window()
        return self.result
