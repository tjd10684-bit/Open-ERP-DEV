"""Crystal Ball history, build projections, rankings and monthly demand outlook."""

from __future__ import annotations

import tkinter as tk
from calendar import month_abbr
from datetime import date
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Protocol

from qms_common.column_layout import ColumnLayout
from qms_common.database import DatabaseError
from qms_common.generated_files import show_generated_files
from qms_common.gui_helpers import center_window
from qms_common.save_shortcut import SaveButton
from qms_common.search_field import SearchField, SearchResult, matching_records
from qms_common.theme import add_theme_listener, palette, theme_menu

from .forecast_model import DemandOutlook, ForecastGroup, demand_outlook, grouped_outlooks
from .customer_comparison import CustomerComparisonFrame
from .ranking_trend import RankingTrendFrame
from .persistence import CrystalBallStore
from .pricing_gui import PricingFrame
from .revisions import PAID_INVOICE_LINES_KEPT, RevisionUsage
from .stock_label import average_text, label_title, save_stock_label
from .projection_model import (
    AVERAGE_YEARS,
    QUANTITY,
    REVENUE,
    HistoryEntry,
    PartRecord,
    filter_parts,
    part_key,
    rank_parts,
    summarize,
)
from .pricing import PricingAnalysis
from qms_common.company_profile import CompanyProfile
from quote_builder.margin import MarginLimits

_ANY = "(All)"
_YEAR_COLUMNS = 5
_TAG_SHORT = "short"
_TAG_INACTIVE = "inactive"


class CrystalBallDataStore(Protocol):
    def load_parts(self) -> list[PartRecord]: ...

    def save_part_info(
        self, customer: str, part_number: str, revision: str, treatment: str = "", notes: str = "",
    ) -> None: ...

    def set_stock(self, customer: str, part_number: str, revision: str, stock: int | None) -> None: ...

    def set_history(
        self, customer: str, part_number: str, revision: str, year: int, quantity: int, revenue: float | None,
    ) -> None: ...

    def delete_history(self, customer: str, part_number: str, revision: str, year: int) -> None: ...

    def revision_usage(self, customer: str, part_number: str) -> list[RevisionUsage]: ...

    def combine_revisions(
        self, customer: str, part_number: str, revisions: list[str], new_revision: str,
    ) -> dict[str, int]: ...

    def load_analysis(self, customer: str, part_number: str, revision: str, year: int) -> PricingAnalysis: ...

    def load_margin_limits(self) -> MarginLimits: ...

    def load_stock_label_settings(self) -> CompanyProfile: ...

    def prepare_pricing_folder(self, build_id: str) -> Path: ...

# (column id, heading, width, anchor); year columns y0..y4 get their headings from the chosen year.
_COLUMNS: tuple[tuple[str, str, int, str], ...] = (
    ("customer", "Customer", 110, tk.W),
    ("part", "Part #", 150, tk.W),
    ("rev", "Rev", 45, tk.CENTER),
    ("treatment", "Treatment", 110, tk.W),
    *((f"y{index}", "", 62, tk.E) for index in range(_YEAR_COLUMNS)),
    ("avg", f"{AVERAGE_YEARS}yr Avg", 70, tk.E),
    ("pace", "Pace", 65, tk.E),
    ("delta", "Δ", 65, tk.E),
    ("stock", "Stock", 60, tk.E),
    ("short", "Short", 60, tk.E),
    ("revenue", "Revenue", 95, tk.E),
    ("last", "Last Order", 90, tk.CENTER),
)

_RANK_COLUMNS: tuple[tuple[str, str, int, str], ...] = (
    ("rank", "Rank", 50, tk.CENTER),
    ("prev", "Prev", 50, tk.CENTER),
    ("move", "Move", 55, tk.CENTER),
    ("customer", "Customer", 130, tk.W),
    ("part", "Part #", 170, tk.W),
    ("rev", "Rev", 45, tk.CENTER),
    ("qty", "Qty", 75, tk.E),
    ("revenue", "Revenue", 110, tk.E),
    ("avg_price", "Avg Price Ea", 100, tk.E),
)


def _money(value: float | None) -> str:
    return "" if value is None else f"{value:,.2f}"


def _whole(value: float) -> str:
    return f"{round(value):,}"


def _part_iid(part: PartRecord) -> str:
    return "\x1f".join(part.key)


class CrystalBallFrame(ttk.Frame):
    # Typing in Search redraws once this long after the last keystroke, not on every key.
    SEARCH_DELAY_MS = 250

    def __init__(self, parent: tk.Misc, store: CrystalBallDataStore | None = None) -> None:
        super().__init__(parent, padding=16)
        self.store = store if store is not None else CrystalBallStore
        self._parts: list[PartRecord] = []
        self._schedule_keys: dict[tuple[str, str, str], str] = {}
        self._schedule_source = ""
        self._schedule_origin = "Master Schedule"
        self._previous_filters: tuple[str, str, bool, bool] | None = None
        self._populate_after: str | None = None
        # Detail tabs are only rebuilt while showing; others catch up when picked.
        self._stale_tabs: set[int] = set()
        self._sort_column = "short"
        self._sort_reverse = True
        self._active_editor: dict[str, object] | None = None
        self._demand_outlook: DemandOutlook | None = None
        self._forecast_groups: dict[str, ForecastGroup] = {}
        self._build_ui()
        self.refresh()

    # ==================================================
    # UI
    # ==================================================

    def _build_ui(self) -> None:
        filters = ttk.Frame(self)
        filters.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(filters, text="Search").pack(side=tk.LEFT)
        self.search_var = tk.StringVar()
        self.part_search = SearchField(
            filters, textvariable=self.search_var, width=22,
            search=self._search_parts, on_pick=self._pick_part,
        )
        self.part_search.pack(side=tk.LEFT, padx=(6, 16))
        ttk.Label(filters, text="Customer").pack(side=tk.LEFT)
        self.customer_var = tk.StringVar(value=_ANY)
        self.customer_combo = ttk.Combobox(filters, textvariable=self.customer_var, width=22, state="readonly")
        self.customer_combo.pack(side=tk.LEFT, padx=(6, 16))
        ttk.Label(filters, text="Year").pack(side=tk.LEFT)
        self.year_var = tk.StringVar(value=str(date.today().year))
        self.year_combo = ttk.Combobox(filters, textvariable=self.year_var, width=7, state="readonly")
        self.year_combo.pack(side=tk.LEFT, padx=(6, 16))
        self.show_inactive_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            filters, text="Show inactive", variable=self.show_inactive_var, command=self._populate
        ).pack(side=tk.LEFT)
        self.only_short_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            filters, text="Only parts that need building", variable=self.only_short_var, command=self._populate
        ).pack(side=tk.LEFT, padx=(12, 0))
        ttk.Button(filters, text="Refresh", command=self.refresh).pack(side=tk.RIGHT)
        self.search_var.trace_add("write", lambda *_args: self._schedule_populate())
        for variable in (self.customer_var, self.year_var):
            variable.trace_add("write", lambda *_args: self._populate())
        self.bind("<Destroy>", lambda event: self._cancel_pending_populate() if event.widget is self else None)

        self.summary_label = ttk.Label(self, text="")
        self.summary_label.pack(fill=tk.X, pady=(0, 8))
        self.schedule_banner = ttk.Frame(self)
        self.schedule_notice = ttk.Label(self.schedule_banner, text="", wraplength=680, justify=tk.LEFT)
        self.schedule_notice.pack(side=tk.LEFT)
        self.schedule_filter_button = ttk.Button(self.schedule_banner, text="Clear Schedule Filter",
                                                 command=self.clear_schedule_filter)
        self.schedule_filter_button.pack(side=tk.LEFT, padx=8)

        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill=tk.BOTH, expand=True)
        projections = ttk.Frame(self.notebook, padding=(0, 8, 0, 0))
        rankings = ttk.Frame(self.notebook, padding=(0, 8, 0, 0))
        forecasting = ttk.Frame(self.notebook, padding=(0, 8, 0, 0))
        self.notebook.add(projections, text="Projections")
        self.notebook.add(rankings, text="Rankings")
        self.notebook.add(forecasting, text="Forecasting")
        self.pricing = PricingFrame(
            self.notebook, analysis_loader=self.store.load_analysis,
            margin_limits_loader=self.store.load_margin_limits,
            pricing_folder_loader=self.store.prepare_pricing_folder,
        )
        self.notebook.add(self.pricing, text="Pricing")
        self._build_projections(projections)
        self._build_rankings(rankings)
        self._build_forecasting(forecasting)
        self.notebook.bind("<<NotebookTabChanged>>", self._fit_rankings_viewport)
        self.notebook.bind("<<NotebookTabChanged>>", lambda _event: self._render_current_tab(), add="+")

    def _schedule_populate(self) -> None:
        self._cancel_pending_populate()
        self._populate_after = self.after(self.SEARCH_DELAY_MS, self._populate)

    def _cancel_pending_populate(self) -> None:
        if self._populate_after is not None:
            self.after_cancel(self._populate_after)
            self._populate_after = None

    def _render_current_tab(self) -> None:
        index = self.notebook.index(self.notebook.select())
        if index in self._stale_tabs:
            self._stale_tabs.discard(index)
            if index == 3:
                self.pricing.load(self._selected_part(), self.year)
            else:
                (self._populate_rankings if index == 1 else self._populate_forecast)()

    def _fit_rankings_viewport(self, _event: tk.Event) -> None:
        # Tables in Rankings and Pricing scroll inside the available shell viewport.
        rankings = self.notebook.index(self.notebook.select()) in (1, 3)
        if rankings:
            self.configure(height=400, width=700)
        self.pack_propagate(not rankings)

    def _build_forecasting(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(2, weight=1)
        header = ttk.Frame(parent)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(header, text="View").pack(side=tk.LEFT)
        self.forecast_view = ttk.Combobox(
            header, values=("Demand Outlook", "Customer Outlook", "Part Demand", "Customer Comparison"),
            state="readonly", width=24,
        )
        self.forecast_view.set("Demand Outlook")
        self.forecast_view.pack(side=tk.LEFT, padx=(6, 16))
        self.forecast_view.bind("<<ComboboxSelected>>", lambda _event: self._populate_forecast())
        ttk.Label(header, text="Monthly demand by due date").pack(side=tk.LEFT)
        scope = ttk.Label(
            parent, text="Uses Year, Customer and Search above. Inactive/short-only checkboxes do not "
            "limit forecasting. Additional demand is estimated for the full selected calendar year.",
            wraplength=1000,
        )
        scope.grid(row=1, column=0, sticky="ew")
        scope.bind("<Configure>", lambda event: scope.configure(wraplength=max(event.width - 8, 100)))
        self.forecast_scope = scope
        self.customer_comparison = CustomerComparisonFrame(parent)
        self.forecast_body = ttk.Panedwindow(parent, orient=tk.HORIZONTAL)
        self.forecast_body.grid(row=2, column=0, sticky="nsew")
        self.forecast_groups_frame = ttk.Frame(self.forecast_body, padding=(0, 6, 8, 0))
        self.forecast_groups_frame.columnconfigure(0, weight=1)
        self.forecast_groups_frame.rowconfigure(1, weight=1)
        ttk.Label(
            self.forecast_groups_frame,
            text="Ranked by full-year outlook. Select a row for monthly detail.\n"
            "Each row forecasts independently; row totals may exceed the all-demand outlook.",
            wraplength=370,
        ).grid(row=0, column=0, sticky="ew", pady=(0, 6))
        group_columns = ("rank", "customer", "part", "rev", "baseline", "recorded", "additional", "outlook")
        self.forecast_group_tree = ttk.Treeview(
            self.forecast_groups_frame, columns=group_columns, show="headings", selectmode="browse",
        )
        self._forecast_group_layout = ColumnLayout(self.forecast_group_tree)
        for column, heading, width in (
            ("rank", "#", 40), ("customer", "Customer", 120), ("part", "Part #", 130),
            ("rev", "Rev", 50), ("baseline", "3yr Baseline", 100),
            ("recorded", "Recorded Due", 100), ("additional", "Est. Additional", 110),
            ("outlook", "Outlook", 100),
        ):
            self.forecast_group_tree.heading(column, text=heading)
            self.forecast_group_tree.column(
                column, width=width, minwidth=40, anchor=tk.W if column in ("customer", "part", "rev") else tk.E,
            )
        self.forecast_group_tree.grid(row=1, column=0, sticky="nsew")
        group_scroll = ttk.Scrollbar(
            self.forecast_groups_frame, orient=tk.VERTICAL, command=self.forecast_group_tree.yview,
        )
        group_scroll.grid(row=1, column=1, sticky="ns")
        group_horizontal = ttk.Scrollbar(
            self.forecast_groups_frame, orient=tk.HORIZONTAL, command=self.forecast_group_tree.xview,
        )
        group_horizontal.grid(row=2, column=0, sticky="ew")
        self.forecast_group_tree.configure(
            yscrollcommand=group_scroll.set, xscrollcommand=group_horizontal.set,
        )
        self.forecast_group_tree.bind("<<TreeviewSelect>>", lambda _event: self._select_forecast_group())
        parent = ttk.Frame(self.forecast_body)
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(4, weight=1)
        self.forecast_body.add(parent, weight=3)
        self.forecast_summary = ttk.Label(parent, text="", font=("Segoe UI", 10, "bold"))
        self.forecast_summary.grid(row=2, column=0, sticky="ew", pady=(8, 4))
        legend = ttk.Label(
            parent, text="Solid bars: recorded due demand (open + closed)   |   "
            "Hatched bars: estimated additional   |   Dashed line: 3-year same-month baseline",
            wraplength=1000,
        )
        legend.grid(row=3, column=0, sticky="ew")
        self.forecast_chart = tk.Canvas(parent, height=230, highlightthickness=1)
        self.forecast_chart.grid(row=4, column=0, sticky="nsew", pady=(6, 8))
        self.forecast_chart.bind("<Configure>", lambda _event: self._draw_forecast())
        add_theme_listener(self.forecast_chart, lambda _colors: self._draw_forecast())
        table = ttk.Frame(parent)
        table.grid(row=5, column=0, sticky="ew")
        table.columnconfigure(0, weight=1)
        columns = ("month", "h0", "h1", "h2", "baseline", "recorded", "additional", "outlook")
        self.forecast_tree = ttk.Treeview(table, columns=columns, show="headings", height=6)
        ColumnLayout(self.forecast_tree, "crystal-ball-forecast-months")
        for column in columns:
            self.forecast_tree.heading(column, text=column.title())
            self.forecast_tree.column(column, width=105, minwidth=70, anchor=tk.E)
        self.forecast_tree.column("month", anchor=tk.W)
        self.forecast_tree.grid(row=0, column=0, sticky="ew")
        scroll = ttk.Scrollbar(table, orient=tk.VERTICAL, command=self.forecast_tree.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(table, orient=tk.HORIZONTAL, command=self.forecast_tree.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        self.forecast_tree.configure(yscrollcommand=scroll.set, xscrollcommand=horizontal.set)
        self.forecast_notes = ttk.Label(parent, text="", wraplength=1000, justify=tk.LEFT)
        self.forecast_notes.grid(row=6, column=0, sticky="ew", pady=(6, 0))

        def wrap_labels(event: tk.Event) -> None:
            for label in (self.forecast_summary, legend, self.forecast_notes):
                label.configure(wraplength=max(event.width - 8, 100))

        parent.bind("<Configure>", wrap_labels)

    def _populate_forecast(self) -> None:
        if self.forecast_view.get() == "Customer Comparison":
            self.forecast_body.grid_remove()
            self.customer_comparison.grid(row=2, column=0, sticky="nsew")
            self.forecast_scope.configure(text=(
                "Monthly mode uses Year and Search; annual trend uses Fit years and Search. "
                "Choose customers using the checkboxes below; "
                "the single-customer dropdown and inactive/short-only flags do not limit comparison."
            ))
            parts = filter_parts(
                self._parts, self.year, search=self.search_var.get(), include_inactive=True,
            )
            self.customer_comparison.refresh(parts, self.year)
            return
        self.customer_comparison.grid_remove()
        self.forecast_body.grid()
        self.forecast_scope.configure(text=(
            "Uses Year, Customer and Search above. Inactive/short-only checkboxes do not "
            "limit forecasting. Additional demand is estimated for the full selected calendar year."
        ))
        parts = filter_parts(
            self._parts, self.year, customer=self._customer_filter(),
            search=self.search_var.get(), include_inactive=True,
        )
        selected = self.forecast_group_tree.selection()
        previous = self._forecast_groups.get(selected[0]) if selected else None
        self._forecast_groups = {}
        self.forecast_group_tree.delete(*self.forecast_group_tree.get_children())
        view = self.forecast_view.get()
        grouped = view != "Demand Outlook"
        has_groups = str(self.forecast_groups_frame) in tuple(str(pane) for pane in self.forecast_body.panes())
        if grouped and not has_groups:
            self.forecast_body.insert(0, self.forecast_groups_frame, weight=2)
        elif not grouped and has_groups:
            self.forecast_body.forget(self.forecast_groups_frame)
        try:
            if grouped:
                groups = grouped_outlooks(
                    parts, self.year, date.today(), by="customer" if view == "Customer Outlook" else "part",
                )
                if view == "Customer Outlook":
                    self._forecast_group_layout.show(
                        "crystal-ball-forecast-customers", ("rank", "customer", "baseline", "recorded", "additional", "outlook")
                    )
                else:
                    self._forecast_group_layout.show("crystal-ball-forecast-parts")
                for index, group in enumerate(groups, 1):
                    iid = str(index)
                    self._forecast_groups[iid] = group
                    self.forecast_group_tree.insert("", tk.END, iid=iid, values=(
                        index, group.customer or "(No customer)", group.part_number, group.revision,
                        f"{group.outlook.baseline:,.1f}", f"{group.outlook.recorded:,}",
                        f"{group.outlook.additional:,.1f}", f"{group.outlook.total:,.1f}",
                    ))
                selected_iid = next((
                    iid for iid, group in self._forecast_groups.items()
                    if previous is not None and group.key == previous.key
                ), "1" if groups else "")
                if selected_iid:
                    self.forecast_group_tree.selection_set(selected_iid)
                    self.forecast_group_tree.see(selected_iid)
                    self._select_forecast_group()
                    return
            outlook = demand_outlook(parts, self.year, date.today())
        except ValueError as error:
            self._demand_outlook = None
            self.forecast_tree.delete(*self.forecast_tree.get_children())
            self.forecast_summary.configure(text="Demand outlook unavailable")
            self.forecast_notes.configure(text=str(error))
            self._draw_forecast()
            messagebox.showerror("Demand Outlook", str(error), parent=self)
            return
        self._show_forecast(outlook, view)

    def _select_forecast_group(self) -> None:
        selected = self.forecast_group_tree.selection()
        group = self._forecast_groups.get(selected[0]) if selected else None
        if group is None:
            return
        label = group.customer or "(No customer)"
        if self.forecast_view.get() == "Part Demand":
            label += f" / {group.part_number} / Rev {group.revision or '(blank)'}"
        self._show_forecast(group.outlook, label)

    def _show_forecast(self, outlook: DemandOutlook, label: str) -> None:
        self.forecast_tree.delete(*self.forecast_tree.get_children())
        self._demand_outlook = outlook
        for index, year in enumerate(outlook.history_years):
            self.forecast_tree.heading(f"h{index}", text=str(year))
        for column, heading in (
            ("baseline", "3yr Baseline"), ("recorded", "Recorded Due"),
            ("additional", "Est. Additional"), ("outlook", "Outlook"),
        ):
            self.forecast_tree.heading(column, text=heading)
        for month in outlook.months:
            self.forecast_tree.insert("", tk.END, values=(
                month_abbr[month.month], *(f"{q:,}" for q in month.historical),
                f"{month.baseline:,.1f}", f"{month.recorded:,}",
                f"{month.additional:,.1f}", f"{month.outlook:,.1f}",
            ))
        recorded = sum(m.recorded for m in outlook.months)
        additional = sum(m.additional for m in outlook.months)
        self.forecast_summary.configure(
            text=f"{outlook.year} {label} | Recorded {recorded:,} | "
            f"Estimated additional {additional:,.1f} | Total outlook {recorded + additional:,.1f} order units",
        )
        self.forecast_notes.configure(text=(
            "Method: baseline = same-month due units in the prior 3 years / 3. "
            "Estimated additional = max(baseline - recorded, 0) for each month in the selected scope.\n"
            + "\n".join(outlook.warnings)
        ))
        self._draw_forecast()

    def _draw_forecast(self) -> None:
        canvas = self.forecast_chart
        colors = palette()
        canvas.configure(bg=colors["field"], highlightbackground=colors["border"])
        canvas.delete("all")
        outlook = self._demand_outlook
        if outlook is None:
            return
        width, height = canvas.winfo_width(), canvas.winfo_height()
        if width < 150 or height < 80:
            return
        left, right, top, bottom = 65, 15, 20, 30
        plot_height = height - top - bottom
        maximum = max((max(m.outlook, m.baseline) for m in outlook.months), default=0)
        maximum = maximum * 1.1 if maximum else 1.0

        def y_for(value: float) -> float:
            return height - bottom - value / maximum * plot_height

        for step in range(5):
            value = maximum * step / 4
            y = y_for(value)
            canvas.create_line(left, y, width - right, y, fill=colors["border"])
            tick = f"{value:,.1f}" if maximum < 10 else f"{value:,.0f}"
            canvas.create_text(left - 5, y, text=tick, anchor=tk.E,
                               fill=colors["fg"], font=("Segoe UI", 8), tags="scale")
        spacing = (width - left - right) / 12
        points = []
        for index, month in enumerate(outlook.months):
            center = left + spacing * (index + .5)
            half = spacing * .3
            if month.recorded:
                canvas.create_rectangle(center - half, y_for(month.recorded), center + half, y_for(0),
                                        fill=colors["charge"], outline=colors["charge"], tags="recorded")
            if month.additional:
                canvas.create_rectangle(
                    center - half, y_for(month.outlook), center + half, y_for(month.recorded),
                    fill=colors["historical"], outline=colors["historical"], stipple="gray50",
                    tags="additional",
                )
            points.extend((center, y_for(month.baseline)))
            canvas.create_text(center, height - 12, text=month_abbr[month.month],
                               fill=colors["fg"], font=("Segoe UI", 8))
        canvas.create_line(*points, fill=colors["purchase_stock"], width=2, dash=(5, 3), tags="baseline")

    def _build_projections(self, parent: ttk.Frame) -> None:
        panes = ttk.PanedWindow(parent, orient=tk.VERTICAL)
        panes.pack(fill=tk.BOTH, expand=True)

        table = ttk.Frame(panes)
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(
            table, columns=[column[0] for column in _COLUMNS], show="headings", selectmode="browse"
        )
        for column_id, heading, width, anchor in _COLUMNS:
            self.tree.heading(column_id, text=heading, command=lambda c=column_id: self._sort_by(c))
            self.tree.column(column_id, width=width, minwidth=40, anchor=anchor, stretch=column_id == "part")
        self.totals_tree = ttk.Treeview(
            table, columns=[column[0] for column in _COLUMNS],
            show="", height=1, selectmode="none", takefocus=False,
        )
        for column_id, _heading, width, anchor in _COLUMNS:
            self.totals_tree.column(column_id, width=width, minwidth=40, anchor=anchor, stretch=False)
        self.totals_tree.insert("", tk.END, iid="totals")
        y_scroll = ttk.Scrollbar(table, orient=tk.VERTICAL, command=self.tree.yview)
        x_scroll = ttk.Scrollbar(table, orient=tk.HORIZONTAL, command=self.tree.xview)

        def horizontal_view(first: str, last: str) -> None:
            x_scroll.set(first, last)
            self._sync_totals_columns()
            self.totals_tree.xview_moveto(first)

        self.tree.configure(yscrollcommand=y_scroll.set, xscrollcommand=horizontal_view)
        self.tree.grid(row=0, column=0, sticky="nsew")
        y_scroll.grid(row=0, column=1, sticky="ns")
        x_scroll.grid(row=1, column=0, sticky="ew")
        self.totals_tree.grid(row=2, column=0, sticky="ew")
        self.totals_tree.bind("<MouseWheel>", lambda _event: "break")
        self.tree.bind("<Configure>", lambda _event: self._sync_totals_columns(), add="+")
        self.tree.bind("<ButtonRelease-1>", lambda _event: self._sync_totals_columns(), add="+")
        self.tree.bind("<<TreeviewSelect>>", lambda _event: self._show_detail())
        self._projection_layout = ColumnLayout(self.tree, "crystal-ball-projections", footer=self.totals_tree)
        self.tree.bind("<Double-1>", self._projection_double_click)
        self.tree.bind("<Button-3>", self._show_part_menu, add="+")
        add_theme_listener(self.tree, self._apply_tree_colors)
        panes.add(table, weight=3)

        detail = ttk.Frame(panes, padding=(0, 8, 0, 0))
        detail.columnconfigure(0, weight=2)
        detail.columnconfigure(1, weight=3)
        detail.rowconfigure(1, weight=1)
        panes.add(detail, weight=2)

        self.detail_title = ttk.Label(detail, text="Select a part", font=("Segoe UI", 10, "bold"))
        self.detail_title.grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 6))

        self.chart = tk.Canvas(detail, height=180, highlightthickness=1)
        self.chart.grid(row=1, column=0, sticky="nsew", padx=(0, 8))
        self.chart.bind("<Configure>", lambda _event: self._draw_chart())
        add_theme_listener(self.chart, lambda _colors: self._draw_chart())

        orders = ttk.Frame(detail)
        orders.grid(row=1, column=1, sticky="nsew", padx=(0, 8))
        orders.columnconfigure(0, weight=1)
        orders.rowconfigure(0, weight=1)
        order_columns = (
            ("date", "PO Received", 85, tk.CENTER),
            ("due", "Due Date", 85, tk.CENTER),
            ("po", "PO #", 100, tk.W),
            ("qty", "Qty", 60, tk.E),
            ("unit", "Unit $", 75, tk.E),
            ("ext", "Ext $", 90, tk.E),
            ("invoices", "Invoices", 120, tk.W),
        )
        self.order_tree = ttk.Treeview(
            orders, columns=[column[0] for column in order_columns], show="headings", height=6, selectmode="none"
        )
        ColumnLayout(self.order_tree, "crystal-ball-orders")
        for column_id, heading, width, anchor in order_columns:
            self.order_tree.heading(column_id, text=heading)
            self.order_tree.column(column_id, width=width, minwidth=40, anchor=anchor, stretch=column_id == "invoices")
        order_scroll = ttk.Scrollbar(orders, orient=tk.VERTICAL, command=self.order_tree.yview)
        self.order_tree.configure(yscrollcommand=order_scroll.set)
        self.order_tree.grid(row=0, column=0, sticky="nsew")
        order_scroll.grid(row=0, column=1, sticky="ns")

        side = ttk.Frame(detail)
        side.grid(row=1, column=2, sticky="nsew")
        self.detail_info = ttk.Label(side, text="", justify=tk.LEFT, width=34)
        self.detail_info.pack(anchor=tk.W, pady=(0, 8))
        self.stock_button = ttk.Button(side, text="Update Stock...", command=self._update_stock)
        self.info_button = ttk.Button(side, text="Edit Part Info...", command=self._edit_part_info)
        self.history_button = ttk.Button(side, text="Edit History...", command=self._edit_history)
        self.add_button = ttk.Button(side, text="Add Part...", command=self._add_part)
        for button in (self.stock_button, self.info_button, self.history_button, self.add_button):
            button.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(
            side,
            text="Red = short (needs building)\nGray = no orders in the last 3 years",
            style="Hint.TLabel",
            justify=tk.LEFT,
        ).pack(anchor=tk.W, pady=(8, 0))
        self._show_detail()

    def _build_rankings(self, parent: ttk.Frame) -> None:
        controls = ttk.Frame(parent)
        controls.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(controls, text="Top").pack(side=tk.LEFT)
        self.top_n_var = tk.StringVar(value="20")
        ttk.Combobox(
            controls, textvariable=self.top_n_var, width=5, state="readonly", values=("10", "20", "50", "100")
        ).pack(side=tk.LEFT, padx=(6, 16))
        ttk.Label(controls, text="Rank by").pack(side=tk.LEFT)
        self.rank_by_var = tk.StringVar(value="Quantity")
        ttk.Combobox(
            controls, textvariable=self.rank_by_var, width=10, state="readonly", values=("Quantity", "Revenue")
        ).pack(side=tk.LEFT, padx=(6, 16))
        ttk.Label(
            controls,
            text="Uses the Customer and Year filters above. Prev = rank the year before.",
            style="Hint.TLabel",
        ).pack(side=tk.LEFT)
        for variable in (self.top_n_var, self.rank_by_var):
            variable.trace_add("write", lambda *_args: self._populate_rankings())

        panes = ttk.Panedwindow(parent, orient=tk.VERTICAL)
        self.ranking_panes = panes
        panes.pack(fill=tk.BOTH, expand=True)
        table = ttk.Frame(panes, height=220)
        panes.add(table, weight=1)
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        self.rank_tree = ttk.Treeview(
            table, columns=[column[0] for column in _RANK_COLUMNS], show="headings", selectmode="browse"
        )
        ColumnLayout(self.rank_tree, "crystal-ball-rankings")
        for column_id, heading, width, anchor in _RANK_COLUMNS:
            self.rank_tree.heading(column_id, text=heading)
            self.rank_tree.column(column_id, width=width, minwidth=40, anchor=anchor, stretch=column_id == "part")
        rank_scroll = ttk.Scrollbar(table, orient=tk.VERTICAL, command=self.rank_tree.yview)
        self.rank_tree.configure(yscrollcommand=rank_scroll.set)
        self.rank_tree.grid(row=0, column=0, sticky="nsew")
        rank_scroll.grid(row=0, column=1, sticky="ns")
        rank_horizontal = ttk.Scrollbar(table, orient=tk.HORIZONTAL, command=self.rank_tree.xview)
        rank_horizontal.grid(row=1, column=0, sticky="ew")
        self.rank_tree.configure(xscrollcommand=rank_horizontal.set, height=7)
        self.ranking_trend = RankingTrendFrame(panes)
        panes.add(self.ranking_trend, weight=2)
        self._ranking_split = 1 / 3
        panes.bind("<Configure>", self._resize_rankings)
        panes.bind("<ButtonRelease-1>", self._remember_ranking_split)
        self.rank_tree.bind("<<TreeviewSelect>>", lambda _event: self._select_ranked_part())
        self._ranked_parts: dict[str, PartRecord] = {}

    def _resize_rankings(self, event: tk.Event) -> None:
        if event.height > 1:
            self.ranking_panes.sashpos(0, int(event.height * self._ranking_split))

    def _remember_ranking_split(self, _event: tk.Event) -> None:
        self._ranking_split = self.ranking_panes.sashpos(0) / max(self.ranking_panes.winfo_height(), 1)

    def _apply_tree_colors(self, colors: dict[str, str]) -> None:
        self.tree.tag_configure(_TAG_SHORT, foreground=colors["warning"])
        self.tree.tag_configure(_TAG_INACTIVE, foreground=colors["disabled_fg"])

    # ==================================================
    # Data
    # ==================================================

    @property
    def year(self) -> int:
        try:
            return int(self.year_var.get())
        except ValueError:
            return date.today().year

    def show_schedule_parts(
        self, parts: list[tuple[str, str, str]], source: str, *, origin: str = "Master Schedule",
    ) -> int:
        """Limit Projections to these customer/part/revision triples; returns how many are in Crystal Ball."""
        if not parts:
            raise ValueError("Select at least one schedule line or PO.")
        if self._previous_filters is None:
            self._previous_filters = (self.search_var.get(), self.customer_var.get(),
                                      self.show_inactive_var.get(), self.only_short_var.get())
        self._schedule_keys = {
            part_key(customer, number, rev): f"{customer} / {number}" + (f" Rev {rev}" if rev else "")
            for customer, number, rev in parts
        }
        self._schedule_source = source
        self._schedule_origin = origin
        self.schedule_filter_button.configure(
            text="Clear Schedule Filter" if origin == "Master Schedule" else "Clear Filter")
        self.notebook.select(0)
        self.search_var.set("")
        self.show_inactive_var.set(True)
        self.only_short_var.set(False)
        if self.customer_var.get() != _ANY:
            self.customer_var.set(_ANY)
        self.schedule_banner.pack(before=self.notebook, fill=tk.X, pady=(0, 6))
        self.refresh()
        children = self.tree.get_children()
        if children and not self.tree.selection():
            self.tree.selection_set(children[0])
            self.tree.focus(children[0])
            self.tree.see(children[0])
            self._show_detail()
        return len(self._parts) if self._schedule_keys else 0

    def clear_schedule_filter(self) -> None:
        if self._previous_filters is None:
            return
        search, customer, inactive, only_short = self._previous_filters
        self._previous_filters = None
        self._schedule_keys.clear()
        self.schedule_banner.pack_forget()
        self.search_var.set(search)
        self.show_inactive_var.set(inactive)
        self.only_short_var.set(only_short)
        self.customer_var.set(customer)
        self.refresh()

    def refresh(self) -> None:
        try:
            self._parts = self.store.load_parts()
            if self._schedule_keys:
                self._parts = [part for part in self._parts if part.key in self._schedule_keys]
                found = {part.key for part in self._parts}
                missing = [label for key, label in self._schedule_keys.items() if key not in found]
                notice = (f"From {self._schedule_origin} ({self._schedule_source}): "
                          f"{len(found)} of {len(self._schedule_keys)} part revisions found.")
                if missing:
                    notice += " Not in Crystal Ball: " + "; ".join(missing[:3])
                    if len(missing) > 3:
                        notice += f" (+{len(missing) - 3} more)"
                self.schedule_notice.configure(text=notice)
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Crystal Ball", f"Could not load part history:\n{error}", parent=self)
            self._parts = []
            if self._schedule_keys:
                self.schedule_notice.configure(
                    text=f"From {self._schedule_origin} ({self._schedule_source}): could not load parts.")
        customers_by_key: dict[str, str] = {}
        for part in self._parts:
            if part.customer.strip():
                customers_by_key.setdefault(part.customer.strip().casefold(), part.customer.strip())
        customers = sorted(customers_by_key.values(), key=str.casefold)
        self.customer_combo.configure(values=(_ANY, *customers))
        if self.customer_var.get() not in (_ANY, *customers):
            self.customer_var.set(_ANY)
        this_year = date.today().year
        try:
            data_years = set().union(*(part.data_years() for part in self._parts)) if self._parts else set()
        except ValueError as error:
            messagebox.showerror("Crystal Ball", f"Could not load part history:\n{error}", parent=self)
            self._parts = []
            data_years = set()
        first_year = min(data_years | {this_year})
        last_year = max(data_years | {this_year + 1})
        self.year_combo.configure(values=[str(year) for year in range(last_year, first_year - 1, -1)])
        self._populate()

    def _customer_filter(self) -> str:
        customer = self.customer_var.get()
        return "" if customer == _ANY else customer

    def _visible_parts(self, today: date, *, search: str | None = None) -> list[PartRecord]:
        parts = filter_parts(
            self._parts,
            self.year,
            customer=self._customer_filter(),
            search=self.search_var.get() if search is None else search,
            include_inactive=self.show_inactive_var.get(),
            only_short=self.only_short_var.get(),
        )
        return sorted(parts, key=lambda part: self._sort_value(part, today), reverse=self._sort_reverse)

    def _sort_value(self, part: PartRecord, today: date):
        column = self._sort_column
        year = self.year
        if column.startswith("y"):
            return part.quantity(year - (_YEAR_COLUMNS - 1) + int(column[1:]))
        values = {
            "customer": lambda: part.customer.casefold(),
            "part": lambda: part.part_number.casefold(),
            "rev": lambda: part.revision.casefold(),
            "treatment": lambda: part.treatment.casefold(),
            "avg": lambda: part.average(year),
            "pace": lambda: part.pace(year, today),
            "delta": lambda: part.delta(year, today),
            "stock": lambda: -1 if part.stock is None else part.stock,
            "short": lambda: part.short(year),
            "revenue": lambda: part.revenue(year),
            "last": lambda: part.last_order_date,
        }
        return values[column]()

    def _populate(self) -> None:
        self._cancel_pending_populate()
        today = date.today()
        year = self.year
        for index in range(_YEAR_COLUMNS):
            column_year = year - (_YEAR_COLUMNS - 1) + index
            heading = f"{column_year} YTD" if column_year == today.year else str(column_year)
            self.tree.heading(f"y{index}", text=heading)
        self.tree.heading("revenue", text=f"{year} Revenue")

        selected = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        visible = self._visible_parts(today)
        for part in visible:
            tags = ()
            if part.short(year) > 0:
                tags = (_TAG_SHORT,)
            elif not part.is_active(year):
                tags = (_TAG_INACTIVE,)
            self.tree.insert("", tk.END, iid=_part_iid(part), values=self._row_values(part, year, today), tags=tags)
        if selected and self.tree.exists(selected[0]):
            self.tree.selection_set(selected[0])
            self.tree.see(selected[0])

        summary = summarize(visible, year, today)
        self.totals_tree.item("totals", values=self._totals_values(visible, year, today))
        pace_text = f"pace {_whole(summary.pace)}   |   " if year == today.year else ""
        undated = sum(not order.due_date for part in self._parts for order in part.orders)
        self.summary_label.configure(
            text=(
                f"{summary.part_count} parts   |   {year} due qty {_whole(summary.quantity)}   |   {pace_text}"
                f"{AVERAGE_YEARS}yr avg {_whole(summary.average)}   |   Revenue ${summary.revenue:,.2f}   |   "
                f"Parts short {summary.short_count}"
                + (f"   |   {undated} order lines missing due dates (excluded; Show inactive to inspect)" if undated else "")
            )
        )
        self._show_detail()
        self._stale_tabs = {1, 2, 3}
        self._render_current_tab()

    def _sync_totals_columns(self) -> None:
        for column_id, _heading, _width, _anchor in _COLUMNS:
            self.totals_tree.column(column_id, width=self.tree.column(column_id, "width"))
        self.totals_tree.xview_moveto(self.tree.xview()[0])

    @staticmethod
    def _totals_values(parts: list[PartRecord], year: int, today: date) -> tuple:
        years = [
            sum(part.quantity(year - (_YEAR_COLUMNS - 1) + index) for part in parts)
            for index in range(_YEAR_COLUMNS)
        ]
        # Sum the displayed whole-piece values so the footer agrees with the visible rows.
        average = sum(round(part.average(year)) for part in parts)
        pace = sum(round(part.pace(year, today)) for part in parts)
        delta = sum(round(part.delta(year, today)) for part in parts)
        return (
            "Totals", "", "", "",
            *(f"{quantity:,}" for quantity in years),
            f"{average:,}", f"{pace:,}", f"{delta:+,}",
            f"{sum(part.stock or 0 for part in parts):,}",
            f"{sum(part.short(year) for part in parts):,}",
            _money(sum(part.revenue(year) for part in parts)), "",
        )

    @staticmethod
    def _row_values(part: PartRecord, year: int, today: date) -> tuple:
        years = [part.quantity(year - (_YEAR_COLUMNS - 1) + index) for index in range(_YEAR_COLUMNS)]
        short = part.short(year)
        delta = part.delta(year, today)
        revenue = part.revenue(year)
        return (
            part.customer,
            part.part_number,
            part.revision,
            part.treatment,
            *(f"{quantity:,}" if quantity else "" for quantity in years),
            _whole(part.average(year)),
            _whole(part.pace(year, today)),
            f"{delta:+,.0f}",
            "" if part.stock is None else f"{part.stock:,}",
            f"{short:,}" if short else "",
            _money(revenue) if revenue else "",
            part.last_order_date,
        )

    def _populate_rankings(self) -> None:
        selected = self.rank_tree.selection()
        previous = selected[0] if selected else ""
        self.rank_tree.delete(*self.rank_tree.get_children())
        self._ranked_parts = {}
        customer = self._customer_filter()
        parts = filter_parts(self._parts, self.year, customer=customer, include_inactive=True)
        by = REVENUE if self.rank_by_var.get() == "Revenue" else QUANTITY
        year = self.year
        for ranked in rank_parts(parts, year, by=by, top_n=int(self.top_n_var.get())):
            part = ranked.part
            quantity = part.quantity(year)
            revenue = part.revenue(year)
            self.rank_tree.insert(
                "",
                tk.END,
                iid=_part_iid(part),
                values=(
                    ranked.rank,
                    "" if ranked.previous_rank is None else ranked.previous_rank,
                    ranked.movement,
                    part.customer,
                    part.part_number,
                    part.revision,
                    f"{quantity:,}",
                    _money(revenue) if revenue else "",
                    _money(revenue / quantity) if revenue and quantity else "",
                ),
            )
            self._ranked_parts[_part_iid(part)] = part
        children = self.rank_tree.get_children()
        if children:
            wanted = previous if previous in children else children[0]
            self.rank_tree.selection_set(wanted)
            self.rank_tree.focus(wanted)
        self._select_ranked_part()

    def _select_ranked_part(self) -> None:
        selection = self.rank_tree.selection()
        part = self._ranked_parts.get(selection[0]) if selection else None
        by = REVENUE if self.rank_by_var.get() == "Revenue" else QUANTITY
        self.ranking_trend.set_part(part, by, self.year)

    def _sort_by(self, column: str) -> None:
        if self._sort_column == column:
            self._sort_reverse = not self._sort_reverse
        else:
            self._sort_column = column
            self._sort_reverse = column not in ("customer", "part", "rev", "treatment")
        self._populate()

    # ==================================================
    # Detail pane
    # ==================================================

    def _search_parts(self, query: str) -> list[SearchResult]:
        return matching_records(
            query,
            [dict(id=_part_iid(part), part_number=part.part_number, customer=part.customer)
             for part in self._visible_parts(date.today(), search="")],
            value_key="part_number", label_keys=("part_number", "customer"),
        )

    def _pick_part(self, result: SearchResult) -> None:
        if not any(part.id == result.id for part in self._search_parts("")):
            raise ValueError("This part no longer matches the filters. Refresh and search again.")
        self.search_var.set(result.value)
        self._populate()
        self.tree.selection_set(result.id)
        self.tree.focus(result.id)
        self.tree.see(result.id)
        self._show_detail()

    def _selected_part(self) -> PartRecord | None:
        selection = self.tree.selection()
        if not selection:
            return None
        return next((part for part in self._parts if _part_iid(part) == selection[0]), None)

    def _show_part_menu(self, event: tk.Event) -> None:
        row = self.tree.identify_row(event.y)
        if not row:
            return
        if row not in self.tree.selection():
            self.tree.selection_set(row)
        self.tree.focus(row)
        self._show_detail()
        menu = self.part_menu()
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _projection_double_click(self, event: tk.Event) -> str | None:
        region = self.tree.identify_region(event.x, event.y)
        if region == "heading":
            return self._projection_layout.press(event)
        if region == "cell" and self.tree.identify_row(event.y):
            self._update_stock()
        return None

    def part_menu(self) -> tk.Menu:
        """Right-click actions for the selected part row."""
        enabled = tk.NORMAL if self._selected_part() is not None else tk.DISABLED
        menu = tk.Menu(self, tearoff=False)
        menu.add_command(label="Print Stock Label...", command=self._print_stock_label, state=enabled)
        menu.add_separator()
        menu.add_command(label="Update Stock...", command=self._update_stock, state=enabled)
        menu.add_command(label="Edit Part Info...", command=self._edit_part_info, state=enabled)
        menu.add_command(label="Edit History...", command=self._edit_history, state=enabled)
        theme_menu(menu)
        return menu

    def _print_stock_label(self) -> None:
        part = self._selected_part()
        if part is None:
            return
        year = self.year
        try:
            png, _pdf = save_stock_label(
                part.customer, part.part_number, part.revision, year, part.average(year),
                company=self.store.load_stock_label_settings(),
            )
        except (ValueError, RuntimeError, OSError) as error:
            messagebox.showerror("Print Stock Label", str(error), parent=self)
            return
        show_generated_files(
            self, "Stock Label Saved", png, folder=png.parent,
            erp_message="Temporary stock label; no ERP copy is kept.",
            details=f"{label_title(part.part_number, part.revision)}   {year} AVG {average_text(part.average(year))}\n"
            "A PDF is saved beside the PNG. Brother QL-800: import the PNG into P-touch Editor "
            "on the 62 mm roll, 25 mm long, at Actual Size / 100% (not Fit). "
            "The barcode is the part number.",
        )

    def _show_detail(self) -> None:
        part = self._selected_part()
        self._stale_tabs.add(3)
        if self.notebook.index(self.notebook.select()) == 3:
            self._render_current_tab()
        self.order_tree.delete(*self.order_tree.get_children())
        for button in (self.stock_button, self.info_button, self.history_button):
            button.state(["!disabled"] if part else ["disabled"])
        if part is None:
            self.detail_title.configure(text="Select a part")
            self.detail_info.configure(text="")
            self._draw_chart()
            return
        revision = f" rev {part.revision}" if part.revision else ""
        self.detail_title.configure(text=f"{part.customer} - {part.part_number}{revision}")
        for order in sorted(part.orders, key=lambda order: order.order_date, reverse=True):
            self.order_tree.insert(
                "",
                tk.END,
                values=(
                    order.order_date,
                    order.due_date or "Missing (excluded)",
                    order.display_number,
                    f"{order.quantity:,}",
                    _money(order.unit_price),
                    _money(order.extended_price),
                    ", ".join(order.invoice_numbers),
                ),
            )
        typical = part.typical_order_quantity
        interval = part.typical_interval_days
        lines = [
            f"Treatment: {part.treatment or '-'}",
            "Stock: " + ("-" if part.stock is None else f"{part.stock:,}")
            + (f" (counted {part.stock_checked})" if part.stock_checked else ""),
            f"Typical order: {'-' if typical is None else f'{typical:,}'}",
            f"Orders about every: {'-' if interval is None else f'{interval} days'}",
            f"Last order: {part.last_order_date or '-'}",
            f"Next expected: {part.next_expected_date or '-'}",
        ]
        if part.notes:
            lines.append(f"Notes: {part.notes}")
        self.detail_info.configure(text="\n".join(lines))
        self._draw_chart()

    def _draw_chart(self) -> None:
        canvas = self.chart
        colors = palette()
        canvas.delete("all")
        canvas.configure(background=colors["field"], highlightbackground=colors["border"])
        part = self._selected_part()
        width = canvas.winfo_width()
        height = canvas.winfo_height()
        if part is None or width < 50 or height < 50:
            return
        year = self.year
        today = date.today()
        first_year = min(part.data_years() | {year - (_YEAR_COLUMNS - 1)})
        years = list(range(max(first_year, year - 13), year + 1))
        values = [part.quantity(item) for item in years]
        pace = part.pace(year, today) if year == today.year else 0.0
        average = part.average(year)
        top = max([*values, pace, average, 1])

        left, right, top_margin, bottom = 8, 8, 18, 20
        plot_height = height - top_margin - bottom
        slot = (width - left - right) / len(years)
        bar_width = max(slot * 0.6, 4)

        def y_for(value: float) -> float:
            return top_margin + plot_height * (1 - value / top)

        for index, (item_year, value) in enumerate(zip(years, values)):
            x0 = left + slot * index + (slot - bar_width) / 2
            x1 = x0 + bar_width
            if item_year == year and pace > value:
                canvas.create_rectangle(x0, y_for(pace), x1, y_for(0), outline=colors["charge"], dash=(3, 2))
            if value:
                canvas.create_rectangle(x0, y_for(value), x1, y_for(0), fill=colors["charge"], outline="")
                canvas.create_text(
                    (x0 + x1) / 2, y_for(value) - 2, text=f"{value:,}", anchor=tk.S, fill=colors["fg"],
                    font=("Segoe UI", 7),
                )
            canvas.create_text(
                (x0 + x1) / 2, height - 4, text=f"'{item_year % 100:02d}", anchor=tk.S, fill=colors["hint"],
                font=("Segoe UI", 8),
            )
        if average:
            y = y_for(average)
            canvas.create_line(left, y, width - right, y, fill=colors["purchase_stock"], dash=(4, 3))
            canvas.create_text(
                width - right, y - 2, text=f"{AVERAGE_YEARS}yr avg {_whole(average)}", anchor=tk.SE,
                fill=colors["purchase_stock"], font=("Segoe UI", 8),
            )

    # ==================================================
    # Actions
    # ==================================================

    def _run(self, title: str, action) -> bool:
        try:
            action()
        except (DatabaseError, RuntimeError, OSError, ValueError) as error:
            messagebox.showerror(title, str(error), parent=self)
            return False
        self.refresh()
        return True

    # Session timeout (qms_common.session.SessionParticipant)
    session_key = "crystal_ball.part_editor"

    def _editor_values(self) -> dict[str, str]:
        editor = self._active_editor
        if editor is None:
            return {}
        return editor["dialog"].values()  # type: ignore[no-any-return, union-attr]

    def _open_editor(
        self,
        kind: str,
        title: str,
        prompt: str,
        fields: tuple[tuple[str, str], ...],
        *,
        key: tuple[str, str, str] | None = None,
        wait: bool = True,
    ) -> "_FormDialog":
        dialog = _FormDialog(self, title, prompt, fields, wait=False)
        self._active_editor = {
            "kind": kind,
            "title": title,
            "prompt": prompt,
            "key": key,
            "initial": dialog.values(),
            "dialog": dialog,
        }
        if wait:
            try:
                self.wait_window(dialog.window)
            finally:
                if self._active_editor and self._active_editor.get("dialog") is dialog:
                    self._active_editor = None
        return dialog

    def has_unsaved_changes(self) -> bool:
        return self._active_editor is not None and self._editor_values() != self._active_editor["initial"]

    def session_title(self) -> str:
        if self._active_editor is None:
            return "Crystal Ball part editor"
        return f"Crystal Ball - {self._active_editor['title']}"

    def session_save(self) -> None:
        self._save_active_editor()

    def session_draft(self) -> dict:
        if self._active_editor is None:
            return {}
        return {
            "kind": self._active_editor["kind"],
            "title": self._active_editor["title"],
            "prompt": self._active_editor["prompt"],
            "key": self._active_editor["key"],
            "fields": self._editor_values(),
        }

    def session_restore(self, draft: dict) -> None:
        if self._active_editor is not None:
            self._close_active_editor()
        kind = str(draft.get("kind") or "add")
        title = str(draft.get("title") or "Add Part")
        prompt = str(draft.get("prompt") or "Recovered Crystal Ball draft.")
        fields = tuple((str(label), str(value)) for label, value in dict(draft.get("fields", {})).items())
        key = draft.get("key")
        self._open_editor(kind, title, prompt, fields, key=tuple(key) if key else None, wait=False)
        self._active_editor["initial"] = {}  # type: ignore[index]

    def _close_active_editor(self) -> None:
        editor = self._active_editor
        self._active_editor = None
        if editor is not None:
            try:
                editor["dialog"].window.destroy()  # type: ignore[union-attr]
            except tk.TclError:
                pass

    def _save_active_editor(self) -> bool:
        editor = self._active_editor
        if editor is None:
            return False
        kind = editor["kind"]
        values = self._editor_values()
        key = tuple(editor["key"] or ())  # type: ignore[arg-type]
        title = str(editor["title"])
        if kind == "stock":
            text = values["Stock"].replace(",", "").strip()
            try:
                stock = int(text) if text else None
            except ValueError:
                messagebox.showerror(title, "Enter a whole number.", parent=self)
                return False
            ok = self._run(title, lambda: self.store.set_stock(key[0], key[1], key[2], stock))
        elif kind == "info":
            ok = self._run(
                title,
                lambda: self.store.save_part_info(key[0], key[1], key[2], values["Treatment"], values["Notes"]),
            )
        else:
            ok = self._run(
                title,
                lambda: self.store.save_part_info(
                    values["Customer"], values["Part #"], values["Rev"], values["Treatment"], values["Notes"]
                ),
            )
        if ok:
            self._close_active_editor()
        return ok

    def _update_stock(self) -> None:
        part = self._selected_part()
        if part is None:
            return
        dialog = self._open_editor(
            "stock",
            "Update Stock",
            f"Parts on the shelf for {part.part_number}.\nToday's date is recorded as the count date. "
            "Leave blank to clear.",
            (("Stock", "" if part.stock is None else str(part.stock)),),
            key=part.key,
        )
        if dialog.result is None:
            return
        text = dialog.result["Stock"].replace(",", "").strip()
        try:
            stock = int(text) if text else None
        except ValueError:
            messagebox.showerror("Update Stock", "Enter a whole number.", parent=self)
            return
        self._run(
            "Update Stock", lambda: self.store.set_stock(part.customer, part.part_number, part.revision, stock)
        )

    def _edit_part_info(self) -> None:
        part = self._selected_part()
        if part is None:
            return
        dialog = self._open_editor(
            "info",
            "Edit Part Info",
            f"{part.customer} - {part.part_number}",
            (("Treatment", part.treatment), ("Notes", part.notes)),
            key=part.key,
        )
        if dialog.result is None:
            return
        self._run(
            "Edit Part Info",
            lambda: self.store.save_part_info(
                part.customer, part.part_number, part.revision, dialog.result["Treatment"], dialog.result["Notes"]
            ),
        )

    def _add_part(self) -> None:
        customer = self._customer_filter()
        dialog = self._open_editor(
            "add",
            "Add Part",
            "Add a part with no PO Builder orders yet (e.g. to enter its history or stock).",
            (("Customer", customer), ("Part #", ""), ("Rev", ""), ("Treatment", ""), ("Notes", "")),
        )
        if dialog.result is None:
            return
        values = dialog.result
        if self._run(
            "Add Part",
            lambda: self.store.save_part_info(
                values["Customer"], values["Part #"], values["Rev"], values["Treatment"], values["Notes"]
            ),
        ):
            self.show_inactive_var.set(True)
            self._populate()
            iid = "\x1f".join(
                text.strip().casefold() for text in (values["Customer"], values["Part #"], values["Rev"])
            )
            if self.tree.exists(iid):
                self.tree.selection_set(iid)
                self.tree.see(iid)

    def _edit_history(self) -> None:
        part = self._selected_part()
        if part is None:
            return
        _HistoryDialog(self, part, self.store)
        self.refresh()

    def combine_revisions(self) -> None:
        """Crystal Ball menu: merge/rename the selected part's revisions in every module."""
        title = "Combine / Set Revision"
        part = self._selected_part()
        if part is None:
            messagebox.showinfo(title, "Select a part on the Projections tab first.", parent=self)
            return
        try:
            usages = self.store.revision_usage(part.customer, part.part_number)
        except (DatabaseError, RuntimeError, OSError) as error:
            messagebox.showerror(title, str(error), parent=self)
            return
        dialog = _CombineRevisionsDialog(self, part, usages)
        if dialog.result is None:
            return
        revisions, new_revision = dialog.result
        changed: dict[str, int] = {}

        def apply() -> None:
            changed.update(self.store.combine_revisions(part.customer, part.part_number, revisions, new_revision))

        if not self._run(title, apply):
            return
        iid = "\x1f".join(text.strip().casefold() for text in (part.customer, part.part_number, new_revision))
        if self.tree.exists(iid):
            self.tree.selection_set(iid)
            self.tree.see(iid)
        kept = changed.pop(PAID_INVOICE_LINES_KEPT, 0)
        details = "\n".join(f"  {label}: {count}" for label, count in changed.items()) or "  (no records needed changing)"
        if kept:
            details += f"\n\nLeft unchanged: {kept} line(s) on paid invoices keep the revision they were billed under."
        messagebox.showinfo(
            title,
            f"{part.part_number} is now rev {new_revision or '(blank)'}.\n\nRecords changed:\n{details}\n\n"
            "A recovery snapshot was saved first.",
            parent=self,
        )


class _CombineRevisionsDialog:
    """Pick revisions of one part to set to a single revision; ``result`` is ``(revisions, new_revision)``.

    Friction is deliberate: it rewrites records in every module, so the part number must be typed to
    enable the button, and revisions with history from previous years can't be picked at all.
    """

    def __init__(self, parent: tk.Misc, part: PartRecord, usages: list[RevisionUsage]) -> None:
        self.result: tuple[list[str], str] | None = None
        self._part = part
        self._usages = usages
        self._dialog = tk.Toplevel(parent)
        self._dialog.title("Combine / Set Revision")
        self._dialog.transient(parent)
        self._dialog.resizable(False, False)
        frame = ttk.Frame(self._dialog, padding=16)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text=f"{part.customer} - {part.part_number}", font=("Segoe UI", 11, "bold")).pack(anchor=tk.W)
        ttk.Label(
            frame,
            text=(
                "Sets the checked revisions to one revision on every record of this part: Part Builder,\n"
                "quotes, PO lines, jobs, travelers, invoice lines and Crystal Ball (stock and history are\n"
                "added together). Use it to clean up revisions entered inconsistently, or check a single\n"
                "revision to rename it. Only allowed for parts with no history from previous years."
            ),
            justify=tk.LEFT,
        ).pack(anchor=tk.W, pady=(4, 10))

        listing = ttk.LabelFrame(frame, text="Revisions found", padding=8)
        listing.pack(fill=tk.X)
        self._checks: list[tuple[RevisionUsage, tk.BooleanVar]] = []
        for row, usage in enumerate(usages):
            variable = tk.BooleanVar(value=False)
            check = ttk.Checkbutton(listing, text=f"Rev {usage.label}", variable=variable, command=self._update)
            check.grid(row=row, column=0, sticky="w", padx=(0, 12), pady=1)
            if usage.locked:
                check.state(["disabled"])
                note = "history in " + ", ".join(str(year) for year in usage.prior_years) + " - locked"
            else:
                note = usage.summary()
            ttk.Label(listing, text=note).grid(row=row, column=1, sticky="w", pady=1)
            self._checks.append((usage, variable))

        target = ttk.Frame(frame)
        target.pack(fill=tk.X, pady=(10, 0))
        ttk.Label(target, text="Set to revision").pack(side=tk.LEFT)
        self._target_var = tk.StringVar(value=part.revision)
        ttk.Combobox(
            target, textvariable=self._target_var, width=12, values=[usage.revision for usage in usages]
        ).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Label(target, text="(pick one or type a new one; blank = no revision)", foreground=palette()["hint"]).pack(
            side=tk.LEFT, padx=(8, 0)
        )

        self._preview = ttk.Label(frame, text="", justify=tk.LEFT, wraplength=660)
        self._preview.pack(anchor=tk.W, pady=(10, 0))

        confirm = ttk.Frame(frame)
        confirm.pack(fill=tk.X, pady=(10, 0))
        ttk.Label(confirm, text=f"Type the part number ({part.part_number}) to confirm").pack(side=tk.LEFT)
        self._confirm_var = tk.StringVar()
        confirm_entry = ttk.Entry(confirm, textvariable=self._confirm_var, width=20)
        confirm_entry.pack(side=tk.LEFT, padx=(8, 0))

        buttons = ttk.Frame(frame)
        buttons.pack(anchor=tk.E, pady=(14, 0))
        self._apply_button = ttk.Button(buttons, text="Combine", command=self._accept)
        self._apply_button.pack(side=tk.LEFT)
        ttk.Button(buttons, text="Cancel", command=self._dialog.destroy).pack(side=tk.LEFT, padx=(8, 0))
        self._dialog.bind("<Escape>", lambda _event: self._dialog.destroy())
        for variable in (self._target_var, self._confirm_var):
            variable.trace_add("write", lambda *_args: self._update())
        self._update()
        center_window(self._dialog, parent)
        self._dialog.grab_set()
        confirm_entry.focus_set()
        self._dialog.wait_window()

    def _plan(self) -> tuple[list[RevisionUsage], str, str]:
        """(checked revisions, target, reason the change can't be made or '')."""
        checked = [usage for usage, variable in self._checks if variable.get()]
        target = self._target_var.get().strip()
        if not checked:
            return checked, target, "Check the revision(s) to change."
        if all(usage.revision == target for usage in checked):
            return checked, target, "Nothing to change: that is already the revision."
        locked = next(
            (usage for usage in self._usages if usage.locked and usage.revision.casefold() == target.casefold()), None
        )
        if locked is not None:
            return checked, target, f"Rev {locked.label} has history from previous years, so it can't be merged into."
        return checked, target, ""

    def _update(self) -> None:
        checked, target, reason = self._plan()
        if reason:
            self._preview.configure(text=reason)
        else:
            totals: dict[str, int] = {}
            for usage in checked:
                if usage.revision == target:
                    continue
                for label, count in usage.counts.items():
                    totals[label] = totals.get(label, 0) + count
            names = ", ".join(f"rev {usage.label}" for usage in checked)
            records = ", ".join(f"{label} {count}" for label, count in totals.items())
            self._preview.configure(
                text=f"Will set {names} to rev {target or '(blank)'}, changing: {records or 'no records'}."
            )
        confirmed = self._confirm_var.get().strip().casefold() == self._part.part_number.strip().casefold()
        self._apply_button.state(["!disabled"] if confirmed and not reason else ["disabled"])

    def _accept(self) -> None:
        checked, target, reason = self._plan()
        if reason:
            return
        self.result = ([usage.revision for usage in checked], target)
        self._dialog.destroy()


class _FormDialog:
    """Labeled text fields; ``result`` is ``{label: text}`` on OK, else ``None``."""

    def __init__(
        self, parent: tk.Misc, title: str, prompt: str, fields: tuple[tuple[str, str], ...], *, wait: bool = True
    ) -> None:
        self.result: dict[str, str] | None = None
        self._dialog = tk.Toplevel(parent)
        self._dialog.title(title)
        self._dialog.transient(parent)
        self._dialog.resizable(False, False)
        frame = ttk.Frame(self._dialog, padding=16)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text=prompt, justify=tk.LEFT).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))
        self._vars: dict[str, tk.StringVar] = {}
        first_entry = None
        for row, (label, value) in enumerate(fields, start=1):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=2)
            variable = tk.StringVar(value=value)
            entry = ttk.Entry(frame, textvariable=variable, width=36)
            entry.grid(row=row, column=1, sticky="ew", pady=2)
            self._vars[label] = variable
            if first_entry is None:
                first_entry = entry
        buttons = ttk.Frame(frame)
        buttons.grid(row=len(fields) + 1, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(buttons, text="OK", command=self._accept).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Cancel", command=self._dialog.destroy).pack(side=tk.LEFT, padx=(8, 0))
        self._dialog.bind("<Return>", lambda _event: self._accept())
        self._dialog.bind("<Escape>", lambda _event: self._dialog.destroy())
        center_window(self._dialog, parent)
        if first_entry is not None:
            first_entry.focus_set()
            first_entry.select_range(0, tk.END)
        self._dialog.grab_set()
        if wait:
            self._dialog.wait_window()

    @property
    def window(self) -> tk.Toplevel:
        return self._dialog

    def values(self) -> dict[str, str]:
        return {label: variable.get() for label, variable in self._vars.items()}

    def _accept(self) -> None:
        self.result = self.values()
        self._dialog.destroy()


class _HistoryDialog:
    """Yearly totals stored for a part (years before PO Builder, or corrections), added to PO orders."""

    def __init__(
        self, parent: tk.Misc, part: PartRecord, store: CrystalBallDataStore | None = None,
    ) -> None:
        self._part = part
        self._store = store if store is not None else CrystalBallStore
        self._dialog = tk.Toplevel(parent)
        self._dialog.title("Edit History")
        self._dialog.transient(parent)
        self._dialog.resizable(False, False)
        frame = ttk.Frame(self._dialog, padding=16)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(
            frame,
            text=(
                f"{part.customer} - {part.part_number}\n"
                "Stored yearly totals. These are ADDED to the PO Builder orders for the same year,\n"
                "so only enter quantities that aren't already on a PO."
            ),
            justify=tk.LEFT,
        ).pack(anchor=tk.W, pady=(0, 8))

        self._tree = ttk.Treeview(frame, columns=("year", "qty", "revenue", "orders"), show="headings", height=10)
        ColumnLayout(self._tree, "crystal-ball-history")
        for column_id, heading, width in (
            ("year", "Year", 70),
            ("qty", "History Qty", 100),
            ("revenue", "History Revenue", 120),
            ("orders", "PO Qty", 90),
        ):
            self._tree.heading(column_id, text=heading)
            self._tree.column(column_id, width=width, anchor=tk.E if column_id != "year" else tk.CENTER)
        self._tree.pack(fill=tk.BOTH, expand=True)
        self._tree.bind("<<TreeviewSelect>>", lambda _event: self._load_selected())

        editor = ttk.Frame(frame)
        editor.pack(fill=tk.X, pady=(8, 0))
        self._year_var = tk.StringVar(value=str(date.today().year - 1))
        self._qty_var = tk.StringVar()
        self._revenue_var = tk.StringVar()
        for label, variable, width in (
            ("Year", self._year_var, 7),
            ("Qty", self._qty_var, 10),
            ("Revenue $", self._revenue_var, 12),
        ):
            ttk.Label(editor, text=label).pack(side=tk.LEFT)
            ttk.Entry(editor, textvariable=variable, width=width).pack(side=tk.LEFT, padx=(4, 12))
        SaveButton(editor, text="Save Year", command=self._save).pack(side=tk.LEFT)
        ttk.Button(editor, text="Delete Year", command=self._delete).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(frame, text="Close", command=self._dialog.destroy).pack(anchor=tk.E, pady=(12, 0))
        self._dialog.bind("<Escape>", lambda _event: self._dialog.destroy())
        self._populate()
        center_window(self._dialog, parent)
        self._dialog.grab_set()
        self._dialog.wait_window()

    def _populate(self) -> None:
        self._tree.delete(*self._tree.get_children())
        years = set(self._part.history) | {order.year for order in self._part.orders if order.year is not None}
        for year in sorted(years, reverse=True):
            entry = self._part.history.get(year)
            ordered = sum(order.quantity for order in self._part.orders_in(year))
            self._tree.insert(
                "",
                tk.END,
                iid=str(year),
                values=(
                    year,
                    "" if entry is None else f"{entry.quantity:,}",
                    "" if entry is None else _money(entry.revenue),
                    f"{ordered:,}" if ordered else "",
                ),
            )

    def _load_selected(self) -> None:
        selection = self._tree.selection()
        if not selection:
            return
        year = int(selection[0])
        entry = self._part.history.get(year)
        self._year_var.set(str(year))
        self._qty_var.set("" if entry is None else str(entry.quantity))
        self._revenue_var.set("" if entry is None or entry.revenue is None else f"{entry.revenue:.2f}")

    def _save(self) -> None:
        try:
            year = int(self._year_var.get().strip())
            quantity = int(self._qty_var.get().replace(",", "").strip())
            revenue_text = self._revenue_var.get().replace(",", "").replace("$", "").strip()
            revenue = float(revenue_text) if revenue_text else None
        except ValueError:
            messagebox.showerror("Edit History", "Enter a year, a whole-number quantity and an optional revenue.",
                                 parent=self._dialog)
            return
        part = self._part
        try:
            self._store.set_history(part.customer, part.part_number, part.revision, year, quantity, revenue)
        except (DatabaseError, RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Edit History", str(error), parent=self._dialog)
            return
        part.history[year] = HistoryEntry(year, quantity, revenue)
        self._populate()

    def _delete(self) -> None:
        try:
            year = int(self._year_var.get().strip())
        except ValueError:
            return
        part = self._part
        if year not in part.history:
            return
        if not messagebox.askyesno("Edit History", f"Delete the stored {year} history?", parent=self._dialog):
            return
        try:
            self._store.delete_history(part.customer, part.part_number, part.revision, year)
        except (DatabaseError, RuntimeError, OSError) as error:
            messagebox.showerror("Edit History", str(error), parent=self._dialog)
            return
        del part.history[year]
        self._populate()
