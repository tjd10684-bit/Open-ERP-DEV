"""Square application-icon cropping, keeping the original report logo untouched."""

from __future__ import annotations

import tkinter as tk
from io import BytesIO
from tkinter import messagebox, ttk

from PIL import Image, ImageOps, ImageTk

from qms_common.company_profile import APPLICATION_ICON_SIZE, MAX_LOGO_BYTES, logo_kind
from qms_common.gui_helpers import center_window

MAX_SOURCE_PIXELS = 25_000_000


def load_icon_source(data: bytes) -> Image.Image:
    if len(data) > MAX_LOGO_BYTES or not logo_kind(data):
        raise ValueError("Choose a PNG or JPEG image smaller than 5 MB.")
    try:
        with Image.open(BytesIO(data)) as image:
            if image.format not in ("PNG", "JPEG"):
                raise ValueError("Choose a PNG or JPEG image.")
            if image.width * image.height > MAX_SOURCE_PIXELS:
                raise ValueError("This image is too large to crop. Choose a copy with at most 25 million pixels.")
            return ImageOps.exif_transpose(image).convert("RGBA")
    except (OSError, Image.DecompressionBombError) as error:
        raise ValueError(f"Could not read the logo image: {error}") from error


def crop_application_icon(image: Image.Image, box: tuple[int, int, int, int]) -> bytes:
    left, top, right, bottom = box
    if not (0 <= left < right <= image.width and 0 <= top < bottom <= image.height
            and right - left == bottom - top):
        raise ValueError("Select a square crop inside the image.")
    cropped = image.crop(box).convert("RGBA").resize(
        (APPLICATION_ICON_SIZE, APPLICATION_ICON_SIZE), Image.Resampling.LANCZOS,
    )
    cropped.info.clear()
    output = BytesIO()
    cropped.save(output, format="PNG")
    return output.getvalue()


class IconCropDialog:
    def __init__(self, parent: tk.Misc, data: bytes) -> None:
        self.source = load_icon_source(data)
        self.result: bytes | None = None
        self.window = tk.Toplevel(parent)
        self.window.title("Crop Application Icon")
        self.window.transient(parent.winfo_toplevel())
        self.window.resizable(False, False)
        self.center = (self.source.width / 2, self.source.height / 2)
        self._drag_offset = (0.0, 0.0)
        self.crop_percent = tk.DoubleVar(self.window, 100)
        self.notice = tk.StringVar(self.window)
        self._preview_images: list[ImageTk.PhotoImage] = []

        frame = ttk.Frame(self.window, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text="Drag the square to choose the part of your logo to use. Adjust Crop size below.\n"
                  "Only the application icon is cropped; your report logo and original file are unchanged.",
                  wraplength=560, justify=tk.LEFT).grid(row=0, column=0, columnspan=2, sticky=tk.W, pady=(0, 10))
        self.canvas = tk.Canvas(frame, width=420, height=320, background="#E0E0E0", highlightthickness=0)
        self.canvas.grid(row=1, column=0, sticky=tk.NSEW)
        self.scale = min(400 / self.source.width, 300 / self.source.height)
        display = self.source.resize(
            (max(1, round(self.source.width * self.scale)), max(1, round(self.source.height * self.scale))),
            Image.Resampling.LANCZOS,
        )
        self.offset = ((420 - display.width) / 2, (320 - display.height) / 2)
        self._source_image = ImageTk.PhotoImage(display, master=self.window)
        self.canvas.create_image(*self.offset, image=self._source_image, anchor=tk.NW)
        self.canvas.create_rectangle(0, 0, 1, 1, outline="white", width=4, tags="crop")
        self.canvas.create_rectangle(0, 0, 1, 1, outline="#1E63B5", width=2, tags="crop")
        self.canvas.bind("<Button-1>", self._start_drag)
        self.canvas.bind("<B1-Motion>", self._move_crop)

        previews = ttk.LabelFrame(frame, text="Actual icon sizes", padding=8)
        previews.grid(row=1, column=1, sticky=tk.N, padx=(12, 0))
        self.preview_labels: list[ttk.Label] = []
        for row, size in enumerate((16, 32, 64)):
            ttk.Label(previews, text=f"{size} px").grid(row=row * 2, column=0, pady=(5, 2))
            label = ttk.Label(previews)
            label.grid(row=row * 2 + 1, column=0, pady=(0, 6))
            self.preview_labels.append(label)
        ttk.Label(frame, text="Crop size").grid(row=2, column=0, sticky=tk.W, pady=(10, 0))
        ttk.Scale(frame, from_=10, to=100, variable=self.crop_percent,
                  command=lambda _value: self._draw_crop()).grid(row=3, column=0, sticky=tk.EW)
        ttk.Label(frame, textvariable=self.notice, style="Hint.TLabel", wraplength=560).grid(
            row=4, column=0, columnspan=2, sticky=tk.W, pady=8,
        )
        buttons = ttk.Frame(frame)
        buttons.grid(row=5, column=0, columnspan=2, sticky=tk.E)
        ttk.Button(buttons, text="Center crop", command=self._center_crop).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(buttons, text="Use crop", command=self._use_crop).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Cancel", command=self.window.destroy).pack(side=tk.LEFT, padx=(8, 0))
        self.window.bind("<Escape>", lambda _event: self.window.destroy())
        self._draw_crop()
        center_window(self.window, parent)

    def crop_box(self) -> tuple[int, int, int, int]:
        side = max(1, round(min(self.source.size) * self.crop_percent.get() / 100))
        left = max(0, min(self.source.width - side, round(self.center[0] - side / 2)))
        top = max(0, min(self.source.height - side, round(self.center[1] - side / 2)))
        return left, top, left + side, top + side

    def _center_crop(self) -> None:
        self.center = (self.source.width / 2, self.source.height / 2)
        self.crop_percent.set(100)
        self._draw_crop()

    def _move_crop(self, event: tk.Event) -> None:
        self.center = ((event.x - self.offset[0]) / self.scale + self._drag_offset[0],
                       (event.y - self.offset[1]) / self.scale + self._drag_offset[1])
        self._draw_crop()

    def _start_drag(self, event: tk.Event) -> None:
        x, y = (event.x - self.offset[0]) / self.scale, (event.y - self.offset[1]) / self.scale
        left, top, right, bottom = self.crop_box()
        self._drag_offset = ((self.center[0] - x, self.center[1] - y)
                             if left <= x <= right and top <= y <= bottom else (0.0, 0.0))
        self._move_crop(event)

    def _draw_crop(self) -> None:
        left, top, right, bottom = self.crop_box()
        self.center = ((left + right) / 2, (top + bottom) / 2)
        coordinates = (self.offset[0] + left * self.scale, self.offset[1] + top * self.scale,
                       self.offset[0] + right * self.scale, self.offset[1] + bottom * self.scale)
        for rectangle in self.canvas.find_withtag("crop"):
            self.canvas.coords(rectangle, *coordinates)
        cropped = self.source.resize((64, 64), Image.Resampling.LANCZOS, box=(left, top, right, bottom))
        self._preview_images = [
            ImageTk.PhotoImage(cropped.resize((size, size), Image.Resampling.LANCZOS), master=self.window)
            for size in (16, 32, 64)
        ]
        for label, image in zip(self.preview_labels, self._preview_images):
            label.configure(image=image)
        self.notice.set(
            "Small crop: the icon may look soft. A cropped area of at least 256 x 256 pixels is recommended."
            if right - left < APPLICATION_ICON_SIZE else
            "Open ERP will create a 256 x 256 icon and resize it for each window."
        )

    def _use_crop(self) -> None:
        try:
            self.result = crop_application_icon(self.source, self.crop_box())
        except (OSError, ValueError) as error:
            messagebox.showerror("Application Icon", str(error), parent=self.window)
            return
        self.window.destroy()

    def show(self) -> bytes | None:
        previous_grab = self.window.grab_current()
        try:
            self.window.grab_set()
            self.window.wait_window()
        finally:
            if previous_grab is not None and previous_grab.winfo_exists():
                previous_grab.grab_set()
        return self.result
