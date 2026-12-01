"""Read-only quote history with nominal and CPI-adjusted unit-price charts."""

from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

from qms_common.database import DatabaseError
from qms_common.cpi_updates import on_cpi_updated
from qms_common.gui_helpers import center_window
from qms_common.inflation import CPI_SOURCE, CPI_SOURCE_URL
from qms_common.record_picker import RecordList
from qms_common.theme import palette

from .history import PricePoint, list_history, price_series


class QuoteHistoryDialog:
    def __init__(self, parent: tk.Misc, part_number: str) -> None:
        self.dialog = tk.Toplevel(parent)
        self.dialog.title("Quote History (Read Only)")
        self.dialog.transient(parent.winfo_toplevel())
        self.dialog.geometry(
            f"{min(1100, self.dialog.winfo_screenwidth() - 80)}x"
            f"{min(760, self.dialog.winfo_screenheight() - 100)}"
        )
        self.dialog.minsize(720, 640)
        self.rows: list[dict[str, object]] = []
        self.hover_points: list[tuple[float, float, PricePoint]] = []
        self.series: dict[tuple[str, str, int], list[PricePoint]] = {}
        self.base_year: int | None = None
        body = ttk.Frame(self.dialog, padding=12)
        body.pack(fill=tk.BOTH, expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(3, weight=1)
        lookup = ttk.Frame(body)
        lookup.grid(row=0, column=0, sticky=tk.EW, pady=(0, 8))
        ttk.Label(lookup, text="Part #").pack(side=tk.LEFT)
        self.part_var = tk.StringVar(self.dialog, value=part_number)
        entry = ttk.Entry(lookup, textvariable=self.part_var, width=30)
        entry.pack(side=tk.LEFT, padx=8)
        entry.bind("<Return>", lambda _event: self.load())
        ttk.Button(lookup, text="Load / Refresh", command=self.load).pack(side=tk.LEFT)
        instructions = ttk.Label(
            body, text="All customers and revisions by default. Part matching ignores case and outer spaces only.\n"
            "Imported blank revisions mean unknown. Open ERP dates are record creation dates, not requested dates.",
            style="Hint.TLabel",
        )
        instructions.grid(row=1, column=0, sticky=tk.W, pady=(0, 8))
        filters = ttk.Frame(body)
        filters.grid(row=2, column=0, sticky=tk.EW, pady=(0, 8))
        self.customer_var = tk.StringVar(self.dialog, value="All")
        self.revision_var = tk.StringVar(self.dialog, value="All")
        self.quantity_var = tk.StringVar(self.dialog, value="All")
        self.filter_boxes = []
        for index, (label, variable) in enumerate(
            (("Customer", self.customer_var), ("Revision", self.revision_var), ("Quantity", self.quantity_var))
        ):
            filters.columnconfigure(index * 2 + 1, weight=1)
            ttk.Label(filters, text=label).grid(row=0, column=index * 2, sticky=tk.W, padx=(0, 4))
            combo = ttk.Combobox(filters, textvariable=variable, state="readonly", width=16)
            combo.grid(row=0, column=index * 2 + 1, sticky=tk.EW, padx=(0, 12))
            combo.bind("<<ComboboxSelected>>", lambda _event: self.refresh())
            self.filter_boxes.append(combo)
        panes = ttk.Panedwindow(body, orient=tk.VERTICAL)
        panes.grid(row=3, column=0, sticky=tk.NSEW)
        table_frame = ttk.Frame(panes)
        self.listing = RecordList(table_frame, [], (
            ("quoted_on", "Quote / Created Date", 125), ("quote_number", "Quote #", 125),
            ("customer", "Customer", 145), ("revision_display", "Rev", 75),
            ("quantity", "Qty", 70), ("price_display", "Unit Price", 100),
            ("extension_display", "Line Total", 100), ("source", "Source", 110),
            ("notes", "Notes", 230), ("source_sheet", "Sheet", 90), ("source_row", "Row", 65),
            ("source_file", "Source File", 300),
        ))
        self.listing.sort_column = "quoted_on"
        self.listing.sort_reverse = True
        self.listing.pack(fill=tk.BOTH, expand=True)
        self.listing.search_var.trace_add("write", lambda *_: self.draw())
        panes.add(table_frame, weight=1)
        chart_frame = ttk.Frame(panes)
        graph_controls = ttk.Frame(chart_frame)
        graph_controls.pack(fill=tk.X, pady=(8, 4))
        self.adjusted_var = tk.BooleanVar(self.dialog)
        ttk.Checkbutton(
            graph_controls, text="Inflation-adjusted (CPI-U)", variable=self.adjusted_var,
            command=self.draw,
        ).pack(side=tk.LEFT)
        self.graph_title = ttk.Label(graph_controls, text="Unit price over time")
        self.graph_title.pack(side=tk.LEFT, padx=12)
        self.canvas = tk.Canvas(chart_frame, height=230, highlightthickness=1)
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self.canvas.bind("<Configure>", lambda _event: self.draw())
        self.canvas.bind("<Motion>", self.hover)
        self.canvas.bind("<Leave>", lambda _event: self.canvas.delete("tooltip"))
        panes.add(chart_frame, weight=1)

        def set_initial_split(_event):
            panes.unbind("<Map>")
            panes.after_idle(lambda: panes.sashpos(0, int(panes.winfo_height() * .45)))

        panes.bind("<Map>", set_initial_split)
        self.status = ttk.Label(body, wraplength=1000, style="Hint.TLabel")
        self.status.grid(row=4, column=0, sticky=tk.W, pady=(8, 0))
        provenance = ttk.Label(
            body, text="Lines connect only matching customer, revision and quantity; no averaging or forecasts.\n"
            f"CPI measures consumer purchasing power, not manufacturing costs. {CPI_SOURCE}\n{CPI_SOURCE_URL}",
            wraplength=1000, style="Hint.TLabel",
        )
        provenance.grid(row=5, column=0, sticky=tk.W, pady=(4, 8))
        self.close_button = ttk.Button(body, text="Close", command=self.dialog.destroy)
        self.close_button.grid(row=6, column=0, sticky=tk.E)
        def wrap_labels(event):
            for label in (instructions, self.status, provenance):
                label.configure(wraplength=max(300, event.width - 24))

        body.bind("<Configure>", wrap_labels)
        self.dialog.bind("<Escape>", lambda _event: self.dialog.destroy())
        on_cpi_updated(self.dialog, self.draw)
        center_window(self.dialog, parent)
        if self.load():
            self.dialog.grab_set()
            entry.focus_set()
            self.dialog.wait_window()
        else:
            self.dialog.destroy()

    def load(self) -> bool:
        try:
            rows = list_history(self.part_var.get())
        except (DatabaseError, OSError, ValueError) as error:
            messagebox.showerror("Quote History", str(error), parent=self.dialog)
            return False
        self.rows = rows
        self.customer_choices = {"All": None}
        self.customer_choices.update({f"{name} (customer)": name for name in sorted(
            {str(row["customer"]) for row in rows}
        )})
        self.revision_choices = {"All": None}
        self.revision_choices.update({f"{rev or '(unknown)'} (rev)": rev for rev in sorted(
            {str(row["revision"]) for row in rows}
        )})
        self.quantity_choices = {"All": None}
        self.quantity_choices.update({str(qty): qty for qty in sorted(
            {int(row["quantity"]) for row in rows}
        )})
        for combo, variable, choices in zip(
            self.filter_boxes, (self.customer_var, self.revision_var, self.quantity_var),
            (self.customer_choices, self.revision_choices, self.quantity_choices),
        ):
            combo.configure(values=list(choices))
            variable.set("All")
        self.listing.search_var.set("")
        self.refresh()
        return True

    def refresh(self) -> None:
        customer = self.customer_choices[self.customer_var.get()]
        revision = self.revision_choices[self.revision_var.get()]
        quantity = self.quantity_choices[self.quantity_var.get()]
        self.listing.records = [
            {**row, "revision_display": row["revision"] or "(unknown)",
             "price_display": f'${row["price_each"]:,.2f}',
             "extension_display": f'${row["extended_price"]:,.2f}'}
            for row in self.rows
            if (customer is None or row["customer"] == customer)
            and (revision is None or row["revision"] == revision)
            and (quantity is None or row["quantity"] == quantity)
        ]
        self.listing.refresh()
        self.draw()

    def draw(self) -> None:
        colors = palette()
        self.canvas.configure(bg=colors["field"], highlightbackground=colors["border"])
        self.canvas.delete("all")
        self.hover_points = []
        rows = [dict(row) for row in self.listing.filtered_records()]
        try:
            self.series, excluded, self.base_year = price_series(rows, adjusted=self.adjusted_var.get())
        except ValueError as error:
            self.series = {}
            self.graph_title.configure(text="Inflation adjustment unavailable")
            self.status.configure(text=str(error))
            return
        basis = f"Constant {self.base_year} dollars" if self.adjusted_var.get() else "Nominal dollars"
        unadjusted_count = sum(point.unadjusted for group in self.series.values() for point in group)
        if unadjusted_count:
            basis += " + unadjusted current year"
        self.graph_title.configure(text=f"Unit price over time | {basis}")
        exclusion = (
            f" {len(excluded)} point(s) excluded from graph: "
            + "; ".join(list(dict.fromkeys(excluded))[:2]) + ". Table rows retained."
            if excluded else ""
        )
        self.status.configure(
            text=f"{len(rows)} history lines; {sum(map(len, self.series.values()))} plotted points."
            + exclusion
            + (f" {unadjusted_count} current-year point(s) unadjusted; dotted connections indicate nominal prices."
               if unadjusted_count else "")
            + " Hover over points for quantity, customer, revision, price and source."
        )
        width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
        if width < 200 or height < 90:
            return
        points = [point for group in self.series.values() for point in group]
        if not points:
            self.canvas.create_text(
                width / 2, height / 2, text="No price points for these filters / dollar basis.",
                fill=colors["fg"], width=width - 30,
            )
            return
        first, last = min(p.day.toordinal() for p in points), max(p.day.toordinal() for p in points)
        low, high = min(p.value for p in points), max(p.value for p in points)
        padding = max((high - low) * .1, high * .02, .01)
        low, high = max(0, low - padding), high + padding
        left, right, top, bottom = min(100, width * .25), width - 22, 38, height - 30

        def x_for(point):
            return (left + right) / 2 if last == first else (
                left + (point.day.toordinal() - first) / (last - first) * (right - left)
            )

        def y_for(point):
            return bottom - (point.value - low) / (high - low) * (bottom - top)

        for step in range(5):
            value = low + (high - low) * step / 4
            y = bottom - step / 4 * (bottom - top)
            self.canvas.create_line(left, y, right, y, fill=colors["border"])
            self.canvas.create_text(left - 6, y, anchor=tk.E, text=f"${value:,.2f}", fill=colors["fg"])
        for day, x, anchor in ((min(p.day for p in points), left, tk.W),
                               (max(p.day for p in points), right, tk.E)):
            self.canvas.create_text(x, height - 12, text=day.isoformat(), anchor=anchor, fill=colors["fg"])
        roles = ("charge", "historical", "success", "purchase_stock", "warning")
        quantities = sorted({key[2] for key in self.series})
        legend_limit = max(1, int((right - left) / 100) - 1)
        for index, quantity in enumerate(quantities[:legend_limit]):
            self.canvas.create_text(
                left + index * 100, 12, anchor=tk.W, text=f"Qty {quantity}",
                fill=colors[roles[index % len(roles)]],
            )
        if len(quantities) > legend_limit:
            self.canvas.create_text(
                right, 12, anchor=tk.E, text=f"+{len(quantities) - legend_limit} (filter Qty)",
                fill=colors["fg"],
            )
        for key, group in sorted(self.series.items()):
            color = colors[roles[quantities.index(key[2]) % len(roles)]]
            for previous, point in zip(group, group[1:]):
                dotted = previous.unadjusted or point.unadjusted
                self.canvas.create_line(
                    x_for(previous), y_for(previous), x_for(point), y_for(point),
                    fill=color, width=2, dash=(2, 4) if dotted else (),
                    tags="unadjusted_connection" if dotted else "adjusted_connection",
                )
            for point in group:
                x, y = x_for(point), y_for(point)
                self.canvas.create_oval(x - 4, y - 4, x + 4, y + 4, fill=color, outline=color)
                self.hover_points.append((x, y, point))

    def hover(self, event: tk.Event) -> None:
        self.canvas.delete("tooltip")
        if not self.hover_points:
            return
        x, y, point = min(self.hover_points, key=lambda item: (item[0] - event.x)**2 + (item[1] - event.y)**2)
        if (x - event.x)**2 + (y - event.y)**2 > 144:
            return
        row = point.row
        text = (f'{point.day} | {row["customer"]} | Rev {row["revision"] or "(unknown)"} | Qty {row["quantity"]}\n'
                f'Quote {row["quote_number"] or "(not recorded)"} | Nominal ${point.nominal:,.2f}\n'
                f'{row["source"]} | {row["source_sheet"]} row {row["source_row"] or "-"}')
        if self.base_year is not None:
            if point.unadjusted:
                text += f"\nUnadjusted: ${point.nominal:,.2f} (current-year annual CPI unavailable)"
            else:
                text += f"\nCPI-adjusted ({self.base_year} dollars): ${point.value:,.2f}"
        colors = palette()
        item = self.canvas.create_text(0, 0, anchor=tk.NW, text=text, width=420,
                                       fill=colors["fg"], tags="tooltip")
        bounds = self.canvas.bbox(item)
        if bounds is None:
            return
        left = max(8, min(event.x + 12, self.canvas.winfo_width() - (bounds[2] - bounds[0]) - 8))
        top = max(8, min(event.y + 12, self.canvas.winfo_height() - (bounds[3] - bounds[1]) - 8))
        self.canvas.move(item, left - bounds[0], top - bounds[1])
        bounds = self.canvas.bbox(item)
        background = self.canvas.create_rectangle(
            bounds[0] - 4, bounds[1] - 4, bounds[2] + 4, bounds[3] + 4,
            fill=colors["field"], outline=colors["border"], tags="tooltip",
        )
        self.canvas.tag_lower(background, item)
