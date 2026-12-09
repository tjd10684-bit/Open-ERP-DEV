"""A keyboard-accessible, segmented view switch."""

import tkinter as tk
from tkinter import font as tkfont

from PIL import Image, ImageDraw, ImageTk

from .theme import add_theme_listener, palette


class PillSwitch(tk.Canvas):
    def __init__(self, parent: tk.Misc, variable: tk.StringVar, options: tuple[str, ...]) -> None:
        if len(options) < 2 or len(set(options)) != len(options) or variable.get() not in options:
            raise ValueError("A pill switch needs distinct options and a selected value among them.")
        self._variable = variable
        self._labels = options
        self._enabled = True
        font = tkfont.nametofont("TkDefaultFont", root=parent)
        height = font.metrics("linespace") + 10
        self._segment_width = max(font.measure(option) for option in options) + height
        super().__init__(parent, width=self._segment_width * len(options), height=height, bd=0, highlightthickness=1,
                         takefocus=True, cursor="hand2")
        self._height = height
        self._font = font
        self.bind("<Button-1>", self._click)
        self.bind("<Left>", lambda _: self._choose(max(0, options.index(variable.get()) - 1)))
        self.bind("<Right>", lambda _: self._choose(min(len(options) - 1, options.index(variable.get()) + 1)))
        self.bind("<space>", lambda _: self._choose((options.index(variable.get()) + 1) % len(options)))
        self._trace = variable.trace_add("write", lambda *_: self._draw(palette()))
        add_theme_listener(self, self._draw)

    def destroy(self) -> None:
        self._variable.trace_remove("write", self._trace)
        super().destroy()

    @property
    def enabled(self) -> bool:
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        """A disabled switch is greyed out, keeps its selection and ignores clicks and keys."""
        if value != self._enabled:
            self._enabled = value
            self.configure(takefocus=value, cursor="hand2" if value else "")
            self._draw(palette())

    def _click(self, event: tk.Event) -> str:
        if self._enabled:
            self.focus_set()
        index = (event.x - 1) // self._segment_width
        return self._choose(max(0, min(len(self._labels) - 1, index)))

    def _choose(self, index: int) -> str:
        if self._enabled and self._variable.get() != self._labels[index]:
            self._variable.set(self._labels[index])
        return "break"

    def _draw(self, colors: dict[str, str]) -> None:
        enabled = self._enabled
        self.configure(background=colors["bg"], highlightbackground=colors["bg"],
                       highlightcolor=colors["select_bg" if enabled else "bg"])
        width, height = self._segment_width * len(self._labels), self._height
        selected = self._labels.index(self._variable.get())
        scale = 4
        image = Image.new("RGB", (width * scale, height * scale), colors["bg"])
        draw = ImageDraw.Draw(image)
        radius = height * scale // 2
        draw.rounded_rectangle((0, 0, image.width - 1, image.height - 1), radius,
                               fill=colors["select_bg" if enabled else "button"])
        x = selected * self._segment_width * scale
        draw.rounded_rectangle((x + scale, scale, x + self._segment_width * scale - scale, image.height - scale),
                               radius, fill=colors["field"])
        self._image = ImageTk.PhotoImage(image.resize((width, height), Image.Resampling.LANCZOS), master=self)
        self.delete("all")
        self.create_image(1, 1, image=self._image, anchor="nw")
        for index, option in enumerate(self._labels):
            self.create_text(1 + (index + 0.5) * self._segment_width, 1 + height / 2, text=option, font=self._font,
                             fill=colors["disabled_fg" if not enabled else "fg" if index == selected else "select_fg"])
