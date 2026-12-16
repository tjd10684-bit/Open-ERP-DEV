"""Read-only pricing report with a local what-if selling price."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import date
from pathlib import Path
import tkinter as tk
from tkinter import font as tkfont
from tkinter import messagebox, ttk

from qms_common.cpi_updates import on_cpi_updated
from qms_common.database import DatabaseError
from qms_common.document_store import DocumentStoreError
from qms_common.generated_files import show_generated_files
from qms_common.pill_switch import PillSwitch
from qms_common.theme import add_theme_listener, palette
from quote_builder.margin import DEFAULT_LIMITS, MarginLimits, load_margin_limits
from quote_builder.margin_settings import add_margin_limits_listener

from .pricing import (
    CHART_NOTE, CHART_TITLE, MARGIN_FILLS, NO_CHART_DATA, SCOPE_NOTES, STEP_COLUMNS,
    PricingAnalysis, adjust_for_inflation, chart_layout, chart_note, cpi_note, current_heading, dollar_basis,
    load_analysis, margin, margin_band, margin_text, money, price_text, profit_per_part, proposed_heading, proposed_price,
    save_analysis, step_table,
)
from .projection_model import PartRecord
from .ranking_trend import CPI_ADJUSTED, DOLLAR_OPTIONS, NOMINAL


def _blend(color: str, background: str) -> str:
    """Halfway between two ``#rrggbb`` colors (the faded stored-history bars)."""
    first, second = (tuple(int(value[index:index + 2], 16) for index in (1, 3, 5)) for value in (color, background))
    return "#" + "".join(f"{(a + b) // 2:02x}" for a, b in zip(first, second))


class PricingFrame(ttk.Frame):
    def __init__(
        self, parent: tk.Misc, analysis_loader: Callable[[str, str, str, int], PricingAnalysis] = load_analysis,
        margin_limits_loader: Callable[[], MarginLimits] = load_margin_limits,
        pricing_folder_loader: Callable[[str], Path] | None = None,
    ) -> None:
        super().__init__(parent, padding=(0, 8, 0, 0))
        self._analysis_loader = analysis_loader
        self._margin_limits_loader = margin_limits_loader
        self._pricing_folder_loader = pricing_folder_loader
        self.analysis: PricingAnalysis | None = None
        self._loaded: PricingAnalysis | None = None  # as charged; self.analysis is it in the chosen dollars
        self._scope: tuple[tuple[str, str, str], int] | None = None
        self.margin_limits = DEFAULT_LIMITS
        self.columnconfigure(0, weight=1)
        self.rowconfigure(3, weight=1)
        self.title = ttk.Label(self, text="Select a part on Projections, then open Pricing.")
        self.title.grid(row=0, column=0, sticky="w")
        self.dollars_var = tk.StringVar(self, value=NOMINAL)
        self.dollars_switch = PillSwitch(self, self.dollars_var, DOLLAR_OPTIONS)
        self.dollars_switch.grid(row=0, column=0, sticky="e")
        self.dollars_var.trace_add("write", lambda *_: self._show_dollars())
        self.basis = ttk.Label(
            self, text="PO lines due in the selected year. Selling price per line: invoiced, else imported, "
                       "else PO Unit $. Cost: current saved Part Builder build.",
        )
        self.basis.grid(row=1, column=0, sticky="w", pady=(2, 8))
        summary = ttk.Frame(self)
        summary.grid(row=2, column=0, sticky="ew")
        for column in range(3):
            summary.columnconfigure(column, weight=1)
        quantities = ttk.LabelFrame(summary, text="Quantity", padding=8)
        self.current_frame = current = ttk.LabelFrame(summary, text="Current pricing", padding=8)
        self.proposed_frame = proposed = ttk.LabelFrame(summary, text="Proposed pricing", padding=8)
        for column, panel in enumerate((quantities, current, proposed)):
            panel.grid(row=0, column=column, sticky="nsew", padx=(0, 8))
        self.quantity_label = ttk.Label(quantities, text="Total: -\nPOs: -\nAverage order: -")
        self.quantity_label.pack(anchor="w")
        self.cost_label = ttk.Label(current, text="Total build cost: -")
        self.cost_label.pack(anchor="w")
        self.price_label = ttk.Label(current, text="Weighted price: -")
        self.price_label.pack(anchor="w")
        self.current_profit = ttk.Label(current, text="Profit per part: -")
        self.current_profit.pack(anchor="w")
        self.current_margin = tk.Label(current, text="Margin: unavailable", padx=8, pady=4)
        self.current_margin.pack(fill=tk.X, pady=(4, 0))
        self.proposed_cost = ttk.Label(proposed, text="Total build cost: -")
        self.proposed_cost.pack(anchor="w")
        entry_row = ttk.Frame(proposed)
        entry_row.pack(fill=tk.X)
        ttk.Label(entry_row, text="Proposed price $ ").pack(side=tk.LEFT)
        self.proposed_var = tk.StringVar(self)
        self.proposed_entry = ttk.Entry(entry_row, textvariable=self.proposed_var, width=14, state="disabled")
        self.proposed_entry.pack(side=tk.LEFT)
        self.proposed_profit = ttk.Label(proposed, text="Profit per part: -")
        self.proposed_profit.pack(anchor="w")
        self.proposed_margin = tk.Label(proposed, text="Margin: unavailable", padx=8, pady=4)
        self.proposed_margin.pack(fill=tk.X, pady=(4, 0))
        self.proposed_var.trace_add("write", lambda *_args: self._update_proposed())

        body = ttk.Panedwindow(self, orient=tk.VERTICAL)
        body.grid(row=3, column=0, sticky="nsew", pady=8)
        cost_frame = ttk.LabelFrame(body, text="Build steps (traveler order)", padding=4)
        lower = ttk.Frame(body)
        lower.columnconfigure(1, weight=1)
        lower.rowconfigure(0, weight=1)
        body.add(cost_frame, weight=3)
        body.add(lower, weight=2)
        widths = (45, 150, 420, 60, 90)
        anchors = (tk.CENTER, tk.W, tk.W, tk.E, tk.E)
        self.cost_tree = self._table(cost_frame, [
            (f"c{index}", title, width, anchor)
            for index, (title, width, anchor) in enumerate(zip(STEP_COLUMNS, widths, anchors))
        ])
        self._bold = tkfont.nametofont("TkDefaultFont", root=self).copy()
        self._bold.configure(weight="bold")
        for tag in ("component", "total"):
            self.cost_tree.tag_configure(tag, font=self._bold)
        add_theme_listener(self.cost_tree, self._apply_tree_colors)
        self.order_frame = ttk.LabelFrame(lower, text="Customer PO lines due in selected year", padding=4)
        self.order_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        self.order_tree = self._table(self.order_frame, [
            ("po", "PO", 110, tk.W), ("qty", "Qty", 60, tk.E), ("price", "Unit price", 90, tk.E),
            ("extended", "Extended price", 105, tk.E),
        ])
        self.chart_frame = ttk.LabelFrame(lower, text=CHART_TITLE, padding=4)
        self.chart_frame.grid(row=0, column=1, sticky="nsew")
        self.chart_frame.columnconfigure(0, weight=1)
        self.chart_frame.rowconfigure(0, weight=1)
        self.chart = tk.Canvas(self.chart_frame, height=140, width=300, highlightthickness=1)
        self.chart.grid(row=0, column=0, sticky="nsew")
        self.chart.bind("<Configure>", lambda _event: self._draw_chart())
        self.chart_note = ttk.Label(self.chart_frame, text=CHART_NOTE, style="Hint.TLabel", wraplength=500,
                                    justify=tk.LEFT)
        self.chart_note.grid(row=1, column=0, sticky="ew", pady=(2, 0))
        self.chart_note.grid_remove()
        add_theme_listener(self.chart, lambda _colors: self._draw_chart())
        self.notice = ttk.Label(self, text="", wraplength=950, justify=tk.LEFT, style="Warning.TLabel")
        self.notice.grid(row=4, column=0, sticky="ew")
        self.scope = ttk.Label(self, text=" ".join(SCOPE_NOTES), wraplength=950, justify=tk.LEFT,
                               style="Hint.TLabel")
        self.scope.grid(row=5, column=0, sticky="ew", pady=(2, 0))
        self.bind("<Configure>", self._wrap_notes, add="+")
        actions = ttk.Frame(self)
        actions.grid(row=6, column=0, sticky="ew", pady=(6, 0))
        ttk.Label(actions, text="Margin").pack(side=tk.LEFT, padx=(0, 6))
        self.key_chips = [tk.Label(actions, bg=MARGIN_FILLS[band], fg="#111827", padx=8)
                          for band, _text in self.margin_limits.key]
        for chip in self.key_chips:
            chip.pack(side=tk.LEFT, padx=(0, 4))
        self._show_key()
        self.save_button = ttk.Button(actions, text="Save PDF + JSON", command=self._save, state="disabled")
        self.save_button.pack(side=tk.RIGHT)
        on_cpi_updated(self, self._show_dollars)
        add_margin_limits_listener(self, self._reload_margin_limits)

    @staticmethod
    def _table(parent, columns):
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)
        tree = ttk.Treeview(parent, columns=[item[0] for item in columns], show="headings", height=5)
        for key, title, width, anchor in columns:
            tree.heading(key, text=title)
            tree.column(key, width=width, minwidth=40, anchor=anchor)
        tree.grid(row=0, column=0, sticky="nsew")
        vertical = ttk.Scrollbar(parent, orient=tk.VERTICAL, command=tree.yview)
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(parent, orient=tk.HORIZONTAL, command=tree.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        return tree

    def _apply_tree_colors(self, colors: dict[str, str]) -> None:
        self.cost_tree.tag_configure("note", foreground=colors["hint"])

    def _wrap_notes(self, event: tk.Event) -> None:
        for label in (self.notice, self.scope):
            label.configure(wraplength=max(event.width - 16, 200))

    def _show_key(self) -> None:
        for chip, (_band, text) in zip(self.key_chips, self.margin_limits.key):
            chip.configure(text=text)

    def _reload_margin_limits(self) -> None:
        """An administrator saved new Margin Colors: recolor what is shown, keeping the chosen dollars."""
        try:
            self.margin_limits = self._margin_limits_loader()
        except (DatabaseError, OSError, RuntimeError, ValueError) as error:
            self.notice.configure(text=f"Could not reload shared margin limits: {error}")
            return
        self._show_key()
        if self._loaded is not None:
            self._loaded = replace(self._loaded, margin_limits=self.margin_limits)
            self._show_dollars()

    def load(self, part: PartRecord | None, year: int) -> None:
        scope = (part.key, year) if part else None
        if scope != self._scope:
            self.proposed_var.set("")
        self._scope = scope
        self.analysis = None
        self._loaded = None
        self.proposed_entry.state(["disabled"])
        self.save_button.state(["disabled"])
        for tree in (self.cost_tree, self.order_tree):
            tree.delete(*tree.get_children())
        self.quantity_label.configure(text="Total: -\nPOs: -\nAverage order: -")
        self.cost_label.configure(text="Total build cost: unavailable")
        self.proposed_cost.configure(text="Total build cost: unavailable")
        self.price_label.configure(text="Weighted price: unavailable")
        self.current_profit.configure(text="Profit per part: Unavailable")
        self.proposed_profit.configure(text="Profit per part: Unavailable")
        self.current_frame.configure(text="Current pricing")
        self.proposed_frame.configure(text="Proposed pricing")
        self._color(self.current_margin, None)
        self._color(self.proposed_margin, None)
        self.chart_frame.configure(text=CHART_TITLE)
        self.scope.configure(text=" ".join(SCOPE_NOTES))
        self._draw_chart()
        self.title.configure(text=(
            f"{part.customer} - {part.part_number} REV {part.revision} - {year} PRICING ANALYSIS"
            if part else "Select a part on Projections, then open Pricing."
        ))
        self.notice.configure(text="")
        if part is None:
            return
        try:
            analysis = self._analysis_loader(part.customer, part.part_number, part.revision, year)
        except (DatabaseError, OSError, RuntimeError, ValueError) as error:
            self.notice.configure(text=f"Pricing analysis unavailable: {error}")
            return
        self.analysis = self._loaded = analysis
        self.margin_limits = analysis.margin_limits
        self._show_key()
        average = f"{analysis.average_quantity:.2f}" if analysis.average_quantity is not None else "unavailable"
        self.quantity_label.configure(
            text=f"Total: {analysis.quantity}\nPOs: {analysis.order_count}\nAverage order: {average}",
        )
        cost = "unavailable" if analysis.build_cost is None else money(analysis.build_cost)
        self.cost_label.configure(text=f"Total build cost: {cost}")
        for kind, values in step_table(analysis):
            self.cost_tree.insert("", tk.END, values=values, tags=(kind,))
        for row in analysis.orders:
            self.order_tree.insert("", tk.END, values=(
                row.po_number, row.quantity, money(row.unit_price), money(row.extended),
            ))
        if analysis.build_cost is not None:
            self.proposed_entry.state(["!disabled"])
        self._show_dollars()

    def _show_dollars(self) -> None:
        """Show the loaded analysis as charged, or CPI-adjusted when the pill says so.

        The weighted price, current profit/margin and chart change, and Proposed pricing adds the
        planning inflation to its build cost; the PO lines and build steps stay as charged and costed.
        """
        if self._loaded is None:
            return
        analysis = self._loaded
        if self.dollars_var.get() == CPI_ADJUSTED:
            try:
                analysis = adjust_for_inflation(analysis, date.today())
            except ValueError as error:
                analysis = replace(analysis, warnings=(
                    *analysis.warnings, f"Inflation adjustment unavailable; showing nominal dollars: {error}",
                ))
        self.analysis = analysis
        self.price_label.configure(text=price_text(analysis))
        self.current_profit.configure(
            text=f"Profit per part: {money(profit_per_part(analysis.adjusted_price, analysis.build_cost))}")
        self._color(self.current_margin, margin(analysis.adjusted_price, analysis.build_cost))
        self.current_frame.configure(text=current_heading(analysis))
        self.proposed_frame.configure(text=proposed_heading(analysis))
        self.proposed_cost.configure(text="Total build cost: " + (
            "unavailable" if analysis.proposed_build_cost is None else money(analysis.proposed_build_cost)))
        self.chart_frame.configure(text=f"{CHART_TITLE} | {dollar_basis(analysis)}")
        self.scope.configure(text=" ".join(
            (*SCOPE_NOTES, *(() if analysis.base_year is None else (cpi_note(analysis.base_year),)))
        ))
        self._draw_chart()
        self._update_proposed()

    def _draw_chart(self) -> None:
        canvas = self.chart
        colors = palette()
        canvas.configure(background=colors["field"], highlightbackground=colors["border"])
        canvas.delete("all")
        years = self.analysis.years if self.analysis is not None else ()
        width, height = canvas.winfo_width(), canvas.winfo_height()
        layout = chart_layout(years, width, height, self.analysis.build_cost if self.analysis is not None else None)
        note = chart_note(self.analysis) if self.analysis is not None else ""
        if note:
            self.chart_note.configure(text=note, wraplength=max(width, 200))
            self.chart_note.grid()
        else:
            self.chart_note.grid_remove()
        if years and not layout["bars"] and width >= 80:
            canvas.create_text(width / 2, height / 2, text=NO_CHART_DATA, fill=colors["hint"],
                               font=("Segoe UI", 9))
            return
        stored = _blend(colors["charge"], colors["field"])
        for x0, y0, x1, y1, kind in layout["bars"]:
            canvas.create_rectangle(x0, y0, x1, y1, fill=colors["charge"] if kind == "po" else stored,
                                    outline="", tags=("bar", kind))
        for x, y, text in layout["quantities"]:
            canvas.create_text(x, y, text=text, anchor=tk.S, fill=colors["fg"], font=("Segoe UI", 7))
        for x, y, text, selected in layout["years"]:
            canvas.create_text(x, y, text=text, anchor=tk.S, fill=colors["fg"] if selected else colors["hint"],
                               font=("Segoe UI", 8, "bold") if selected else ("Segoe UI", 8), tags="year")
        for x0, y0, x1, y1 in layout["zero"]:
            canvas.create_line(x0, y0, x1, y1, fill=colors["hint"], dash=(4, 3), tags="zero_line")
            canvas.create_text(x0 - 3, y0, text="$0", anchor=tk.E, fill=colors["hint"], font=("Segoe UI", 7),
                               tags="zero_label")
        series = {"price": colors["purchase_stock"], "profit": colors["historical"]}
        for kind, segments, points, anchor, offset in (
            ("price", layout["segments"], layout["points"], tk.S, -5),
            ("profit", layout["profit_segments"], layout["profit_points"], tk.N, 5),
        ):
            color = series[kind]
            for segment in segments:
                canvas.create_line(*segment, fill=color, width=2, tags=f"{kind}_line")
            for x, y, text in points:
                canvas.create_oval(x - 3, y - 3, x + 3, y + 3, fill=color, outline=color, tags=f"{kind}_point")
                if text:
                    canvas.create_text(x, y + offset, text=text, anchor=anchor, fill=color, font=("Segoe UI", 7),
                                       tags=f"{kind}_label")
        for x, y, kind, text in layout["legend"]:
            color = series[kind]
            canvas.create_line(x, y, x + 12, y, fill=color, width=2, tags="legend_key")
            canvas.create_oval(x + 3, y - 3, x + 9, y + 3, fill=color, outline=color, tags="legend_key")
            canvas.create_text(x + 16, y, text=text, anchor=tk.W, fill=color, font=("Segoe UI", 7), tags="legend")

    def _color(self, label: tk.Label, value) -> None:
        label.configure(text=f"Margin: {margin_text(value)}", bg=MARGIN_FILLS[margin_band(value, self.margin_limits)],
                        fg="#111827")

    def _update_proposed(self) -> None:
        self.proposed_profit.configure(text="Profit per part: Unavailable")
        if self.analysis is None:
            return
        if self.analysis.build_cost is None:
            self._color(self.proposed_margin, None)
            self.notice.configure(text="\n".join(self.analysis.warnings))
            self.save_button.state(["disabled"])
            return
        try:
            price = proposed_price(self.proposed_var.get())
        except ValueError as error:
            self._color(self.proposed_margin, None)
            self.notice.configure(text=str(error))
            self.save_button.state(["disabled"])
            return
        self.proposed_profit.configure(
            text=f"Profit per part: {money(profit_per_part(price, self.analysis.proposed_build_cost))}")
        self._color(self.proposed_margin, margin(price, self.analysis.proposed_build_cost))
        self.notice.configure(text="\n".join(self.analysis.warnings))
        self.save_button.state(["!disabled"])

    def _save(self) -> None:
        if self.analysis is None:
            return
        try:
            snapshot = replace(
                self.analysis, proposed=proposed_price(self.proposed_var.get()),
            )
            part_folder = (
                self._pricing_folder_loader(snapshot.build_id)
                if self._pricing_folder_loader is not None and snapshot.build_id is not None
                else None
            )
            pdf, sidecar = save_analysis(snapshot, part_folder=part_folder)
        except (DatabaseError, DocumentStoreError, OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Save Pricing Analysis", str(error), parent=self)
            return
        show_generated_files(
            self, "Pricing Analysis Saved", pdf, folder=pdf.parent,
            erp_message="Dated PDF and JSON saved in this part revision's PRICING ANALYSIS folder.",
            details=f"{pdf.name}\n{sidecar.name}\nNo prices or build processes were changed.",
        )
