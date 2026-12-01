"""A keyboard-accessible, two-option view switch."""

import tkinter as tk
from tkinter import font as tkfont

from PIL import Image, ImageDraw, ImageTk

from .theme import add_theme_listener, palette


class PillSwitch(tk.Canvas):
    def __init__(self, parent: tk.Misc, variable: tk.StringVar, options: tuple[str, str]) -> None:
        self._variable = variable
        self._labels = options
        font = tkfont.nametofont("TkDefaultFont", root=parent)
        height = font.metrics("linespace") + 10
        self._half = max(font.measure(option) for option in options) + height
        super().__init__(parent, width=self._half * 2, height=height, bd=0, highlightthickness=1,
                         takefocus=True, cursor="hand2")
        self._height = height
        self._font = font
        self.bind("<Button-1>", self._click)
        self.bind("<Left>", lambda _: self._choose(0))
        self.bind("<Right>", lambda _: self._choose(1))
        self.bind("<space>", lambda _: self._choose(int(variable.get() == options[0])))
        self._trace = variable.trace_add("write", lambda *_: self._draw(palette()))
        add_theme_listener(self, self._draw)

    def destroy(self) -> None:
        self._variable.trace_remove("write", self._trace)
        super().destroy()

    def _click(self, event: tk.Event) -> str:
        self.focus_set()
        return self._choose(int(event.x >= self._half + 1))

    def _choose(self, index: int) -> str:
        if self._variable.get() != self._labels[index]:
            self._variable.set(self._labels[index])
        return "break"

    def _draw(self, colors: dict[str, str]) -> None:
        self.configure(background=colors["bg"], highlightbackground=colors["bg"],
                       highlightcolor=colors["select_bg"])
        width, height = self._half * 2, self._height
        selected = self._labels.index(self._variable.get())
        scale = 4
        image = Image.new("RGB", (width * scale, height * scale), colors["bg"])
        draw = ImageDraw.Draw(image)
        radius = height * scale // 2
        draw.rounded_rectangle((0, 0, image.width - 1, image.height - 1), radius, fill=colors["select_bg"])
        x = selected * self._half * scale
        draw.rounded_rectangle((x + scale, scale, x + self._half * scale - scale, image.height - scale),
                               radius, fill=colors["field"])
        self._image = ImageTk.PhotoImage(image.resize((width, height), Image.Resampling.LANCZOS), master=self)
        self.delete("all")
        self.create_image(1, 1, image=self._image, anchor="nw")
        for index, option in enumerate(self._labels):
            self.create_text(1 + (index + 0.5) * self._half, 1 + height / 2, text=option, font=self._font,
                             fill=colors["fg" if index == selected else "select_fg"])
