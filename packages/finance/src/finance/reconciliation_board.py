"""Visual reconciliation cards and allocation links."""

from __future__ import annotations

import tkinter as tk
from tkinter import font, ttk

from qms_common.theme import add_theme_listener, palette

from .reconciliation_board_layout import (
    CARD_COLORS as _COLORS, board_columns, card_content, card_key as _card_key, layout_rows as _layout_rows,
    link_state, visible_records,
)


class ReconciliationBoard(ttk.Frame):
    def __init__(self, parent, on_select_bank, on_link, on_open_source, on_warnings, on_owner_paid):
        super().__init__(parent)
        self.on_select_bank = on_select_bank
        self.on_link = on_link
        self.on_open_source = on_open_source
        self.data = None
        self.selected_bank = None
        self.selected_source = None
        self._drag = None
        self._positions = {}
        self._cards = {}
        self._suggestions = {}
        self.card_font = font.nametofont("TkDefaultFont", root=self)
        controls = ttk.Frame(self)
        controls.pack(fill="x")
        ttk.Button(controls, text="Link Selected...", command=self.link_selected).pack(side="left")
        ttk.Button(controls, text="Open Selected Source", command=self.open_selected).pack(side="left", padx=4)
        ttk.Button(controls, text="Owner Paid...", command=on_owner_paid).pack(side="left", padx=(0, 4))
        ttk.Label(controls, text="Find:").pack(side="left")
        self.search = tk.StringVar(self)
        ttk.Entry(controls, textvariable=self.search, width=16).pack(side="left", padx=4)
        self.search.trace_add("write", lambda *_args: self.render())
        self.show_suggestions = tk.BooleanVar(self, value=True)
        ttk.Checkbutton(controls, text="Show suggested links", variable=self.show_suggestions,
                        command=self.render).pack(side="left", padx=4)
        ttk.Button(controls, text="Review Warnings...", command=on_warnings).pack(side="left", padx=4)
        ttk.Label(self, text="Drag cards or select both and use Link Selected. Use Owner Paid for a selected "
                  "expense the owner paid personally or an invoice paid into the owner's personal account. "
                  "Red: open/changed | "
                  "Yellow: partial | Green: matched | Gray: classified. Blue dashed links suggest "
                  "equal open amounts, or invoices paid together (same paid date and payment document) "
                  "that add up to a deposit within 7 days. Solid blue links also match a payee hint "
                  "from Bank Rules. Click a suggestion to review and confirm.",
                  style="Hint.TLabel", wraplength=1000).pack(fill="x")
        area = ttk.Frame(self)
        area.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(area, highlightthickness=0, takefocus=True)
        vertical = ttk.Scrollbar(area, orient="vertical", command=self.canvas.yview)
        horizontal = ttk.Scrollbar(area, orient="horizontal", command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        area.columnconfigure(0, weight=1)
        area.rowconfigure(0, weight=1)
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._motion)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.canvas.bind("<MouseWheel>", self._wheel)
        self.canvas.bind("<Configure>", self._resize)
        add_theme_listener(self, lambda _colors: self.render())

    def set_data(self, data):
        self.data = data
        bank_ids = {entry["id"] for entry in data["report"]["entries"]} if data else set()
        source_ids = {(card["kind"], card["id"]) for card in
                      (data["expenses"] + data["invoices"])} if data else set()
        if self.selected_bank not in bank_ids:
            self.selected_bank = None
        if self.selected_source not in source_ids:
            self.selected_source = None
        self.render()

    def select_bank(self, identity, *, reveal=False):
        self.selected_bank = identity
        self.render()
        if reveal and ("Bank", identity) in self._positions:
            y = self._positions[("Bank", identity)][1]
            region = self.canvas.bbox("all")
            if region and region[3] > 0:
                self.canvas.yview_moveto(max(0, y / region[3] - 0.1))

    def render(self):
        if not hasattr(self, "canvas"):
            return
        xview, yview = self.canvas.xview()[0], self.canvas.yview()[0]
        self.canvas.delete("all")
        self.canvas.configure(background=palette()["bg"])
        self._positions, self._cards, self._suggestions = {}, {}, {}
        if not self.data:
            self.canvas.create_text(15, 15, anchor="nw", text="Select a statement to view the board.",
                                    fill=palette()["fg"])
            return
        gaps, margin = (104, 48, 104), 12
        width = max(200, (max(self.canvas.winfo_width(), 1) - 2 * margin - sum(gaps)) // 4)
        height = 4 * self.card_font.metrics("linespace") + 12
        entries, sources = visible_records(
            self.data, self.search.get(), self.selected_bank, self.selected_source, self.show_suggestions.get(),
        )
        columns = board_columns(entries, sources)
        rows, row_count = _layout_rows(columns, entries)
        self.canvas.create_text(margin, 8, anchor="nw",
                                text="Solid line: fully matched on both sides   |   Dotted line: partial or changed",
                                fill=palette()["fg"])
        for column, (heading, items) in enumerate(columns):
            x = margin + column * width + sum(gaps[:column])
            self.canvas.create_text(x, 32, anchor="nw", text=f"{heading} ({len(items)})",
                                    fill=palette()["fg"], font=("", 10, "bold"))
            for item in items:
                y = 55 + rows[_card_key(column, item)] * (height + 4)
                self._draw_card(x, y, width, height, item, column)
        for entry in entries:
            bank = self._positions.get(("Bank", entry["id"]))
            if not bank:
                continue
            for allocation in entry["allocations"]:
                key = (allocation["source"], allocation["source_id"])
                source = self._positions.get(key)
                if not source:
                    continue
                state = link_state(entry, self._cards[key])
                color = "#b17a00" if state == "partial" else _COLORS[state]
                left, right = (source, bank) if source[0] < bank[0] else (bank, source)
                line = self.canvas.create_line(left[2], (left[1] + left[3]) / 2,
                                               right[0], (right[1] + right[3]) / 2,
                                               fill=color, width=2, dash=() if state == "matched" else (3, 4))
                self.canvas.tag_lower(line)
        if self.show_suggestions.get():
            for suggestion in self.data["suggestions"]:
                bank = self._positions.get(("Bank", suggestion["bank_id"]))
                key = (suggestion["source"], suggestion["source_id"])
                source = self._positions.get(key)
                if not bank or not source:
                    continue
                left, right = (source, bank) if source[0] < bank[0] else (bank, source)
                line = self.canvas.create_line(left[2], (left[1] + left[3]) / 2,
                                               right[0], (right[1] + right[3]) / 2,
                                               fill="#347cf4", width=2,
                                               dash=() if suggestion.get("confidence") == "strong" else (7, 3))
                self._suggestions[line] = (suggestion["bank_id"], key)
                self.canvas.tag_lower(line)
        total_height = 55 + row_count * (height + 4) + 10
        self.canvas.configure(scrollregion=(0, 0, margin * 2 + 4 * width + sum(gaps), total_height))
        self.canvas.xview_moveto(xview)
        self.canvas.yview_moveto(yview)

    def _draw_card(self, x, y, width, height, item, column):
        key = _card_key(column, item)
        state, lines = card_content(column, item)
        text = "\n".join(self._fit_line(line, width - 14) for line in lines)
        tag = f"card_{len(self._cards)}"
        selected = key == ("Bank", self.selected_bank) or key == self.selected_source
        rect = self.canvas.create_rectangle(x, y, x + width, y + height, fill=_COLORS[state],
                                            outline="#4ca6ff" if selected else _COLORS[state],
                                            width=3 if selected else 1, tags=("card", tag))
        self.canvas.create_text(x + 7, y + 6, anchor="nw", text=text,
                                fill="#161616" if state == "partial" else "#ffffff",
                                font=self.card_font, tags=("card", tag))
        self._positions[key] = (x, y, x + width, y + height)
        self._cards[key] = item
        self.canvas.addtag_withtag(tag, rect)
        self._cards[tag] = key

    def _fit_line(self, text, width):
        text = " ".join(str(text).split())
        if self.card_font.measure(text) <= width:
            return text
        low, high = 0, len(text)
        while low < high:
            middle = (low + high + 1) // 2
            if self.card_font.measure(text[:middle] + "...") <= width:
                low = middle
            else:
                high = middle - 1
        return text[:low] + "..."

    def _key_at(self, x, y):
        items = self.canvas.find_overlapping(self.canvas.canvasx(x), self.canvas.canvasy(y),
                                             self.canvas.canvasx(x), self.canvas.canvasy(y))
        for item in reversed(items):
            for tag in self.canvas.gettags(item):
                if tag in self._cards and isinstance(self._cards[tag], tuple):
                    return self._cards[tag]
        return None

    def _press(self, event):
        key = self._key_at(event.x, event.y)
        if not key:
            x, y = self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)
            for item in reversed(self.canvas.find_overlapping(x - 4, y - 4, x + 4, y + 4)):
                if item in self._suggestions:
                    bank_id, source = self._suggestions[item]
                    self.selected_bank, self.selected_source = bank_id, source
                    self.on_select_bank(bank_id)
                    self.render()
                    self.on_link(bank_id, source)
                    return
            return
        if key[0] == "Bank":
            self.selected_bank = key[1]
            self.on_select_bank(key[1])
        elif key[0] in ("Expense", "Invoice"):
            self.selected_source = key
        self._drag = (key, self.canvas.canvasx(event.x), self.canvas.canvasy(event.y))
        self.render()

    def _motion(self, event):
        if self._drag is None:
            return
        self.canvas.delete("drag_line")
        _, x, y = self._drag
        self.canvas.create_line(x, y, self.canvas.canvasx(event.x), self.canvas.canvasy(event.y),
                                fill=palette()["fg"], width=2, dash=(3, 3), tags="drag_line")

    def _release(self, event):
        drag, self._drag = self._drag, None
        self.canvas.delete("drag_line")
        if not drag:
            return
        source = self._key_at(event.x, event.y)
        first = drag[0]
        if source and source != first and "Bank" in (first[0], source[0]):
            bank = first if first[0] == "Bank" else source
            other = source if first[0] == "Bank" else first
            if other[0] in ("Expense", "Invoice"):
                self.selected_bank, self.selected_source = bank[1], other
                self.on_select_bank(bank[1])
                self.render()
                self.on_link(bank[1], other)

    def _wheel(self, event):
        self.canvas.yview_scroll(-int(event.delta / 120), "units")
        return "break"

    def _resize(self, _event):
        self.render()

    def link_selected(self):
        if self.selected_bank and self.selected_source:
            self.on_link(self.selected_bank, self.selected_source)
        else:
            from tkinter import messagebox
            messagebox.showinfo("Select Records", "Select a bank entry and an expense or invoice first.", parent=self)

    def open_selected(self):
        if self.selected_source:
            self.on_open_source(*self.selected_source)
        else:
            from tkinter import messagebox
            messagebox.showinfo("Select Source", "Select an expense or invoice first.", parent=self)
