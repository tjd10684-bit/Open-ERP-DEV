"""Read-only customer comparison using the shared demand outlook model."""

from __future__ import annotations

from calendar import month_abbr
from datetime import date
import tkinter as tk
from tkinter import messagebox, ttk

from qms_common.column_layout import ColumnLayout
from qms_common.theme import add_theme_listener, palette

from .forecast_model import ForecastGroup, comparison_values, grouped_outlooks
from .projection_model import PartRecord
from .trend_model import AnnualTrend, annual_trend


class CustomerComparisonFrame(ttk.Frame):
    def __init__(self, parent: tk.Misc) -> None:
        super().__init__(parent)
        self._groups: dict[str, ForecastGroup] = {}
        self._selected: set[tuple[str, ...]] = set()
        self._initialized = False
        self._year = date.today().year
        self._parts: list[PartRecord] = []
        self._trends: dict[tuple[str, ...], AnnualTrend] = {}
        self._excluded_years: set[int] = set()
        self._range_initialized = False
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        controls = ttk.Frame(self)
        controls.grid(row=0, column=0, sticky="ew", pady=(6, 4))
        self.view = ttk.Combobox(
            controls, values=("Monthly Outlook", "Multi-Year Trend"), state="readonly", width=18,
        )
        self.view.set("Monthly Outlook")
        self.view.pack(side=tk.LEFT)
        self.view.bind("<<ComboboxSelected>>", lambda _event: self._change_view())
        self.mode = ttk.Combobox(
            controls, values=("Order units", "% of annual outlook"), state="readonly", width=23,
        )
        self.mode.set("Order units")
        self.mode.pack(side=tk.LEFT, padx=8)
        self.mode.bind("<<ComboboxSelected>>", lambda _event: self._render())
        ttk.Button(controls, text="Clear selection", command=self._clear).pack(side=tk.LEFT)
        self.trend_controls = ttk.Frame(self)
        ttk.Label(self.trend_controls, text="Fit years").pack(side=tk.LEFT)
        self.start_year = ttk.Combobox(self.trend_controls, state="readonly", width=6)
        self.end_year = ttk.Combobox(self.trend_controls, state="readonly", width=6)
        self.start_year.pack(side=tk.LEFT, padx=4)
        ttk.Label(self.trend_controls, text="through").pack(side=tk.LEFT)
        self.end_year.pack(side=tk.LEFT, padx=4)
        ttk.Button(self.trend_controls, text="Exclude years...", command=self._choose_exclusions).pack(side=tk.LEFT)
        ttk.Label(self.trend_controls, text="Project").pack(side=tk.LEFT, padx=(12, 4))
        self.horizon = ttk.Combobox(self.trend_controls, values=("1", "2", "3"), state="readonly", width=3)
        self.horizon.set("3")
        self.horizon.pack(side=tk.LEFT)
        ttk.Label(self.trend_controls, text="years").pack(side=tk.LEFT, padx=4)
        for combo in (self.start_year, self.end_year, self.horizon):
            combo.bind("<<ComboboxSelected>>", lambda _event: self._render())
        panes = ttk.Panedwindow(self, orient=tk.HORIZONTAL)
        panes.grid(row=2, column=0, sticky="nsew")
        self.rowconfigure(1, weight=0)
        self.rowconfigure(2, weight=1)
        customers = ttk.Frame(panes, padding=(0, 0, 8, 0), width=250, height=450)
        customers.grid_propagate(False)
        customers.columnconfigure(0, weight=1)
        customers.rowconfigure(1, weight=1)
        ttk.Label(customers, text="Click a customer or press Space to toggle.").grid(
            row=0, column=0, sticky="w", pady=(0, 4),
        )
        self.customers = ttk.Treeview(
            customers, columns=("checked", "customer"), show="headings", selectmode="browse",
        )
        self.customers.heading("checked", text="Use")
        ColumnLayout(self.customers, "crystal-ball-comparison-customers")
        self.customers.heading("customer", text="Customer")
        self.customers.column("checked", width=40, stretch=False, anchor=tk.CENTER)
        self.customers.column("customer", width=180, minwidth=100)
        self.customers.grid(row=1, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(customers, orient=tk.VERTICAL, command=self.customers.yview)
        scroll.grid(row=1, column=1, sticky="ns")
        self.customers.configure(yscrollcommand=scroll.set)
        self.customers.bind("<ButtonRelease-1>", self._click, add="+")
        self.customers.bind("<space>", self._space)
        panes.add(customers, weight=1)
        detail = ttk.Frame(panes, width=700, height=450)
        detail.grid_propagate(False)
        detail.columnconfigure(0, weight=1)
        detail.rowconfigure(1, weight=1)
        self.summary = ttk.Label(detail, wraplength=700)
        self.summary.grid(row=0, column=0, sticky="ew")
        self.chart = tk.Canvas(detail, height=240, highlightthickness=1)
        self.chart.grid(row=1, column=0, sticky="nsew", pady=6)
        self.chart.bind("<Configure>", lambda _event: self._draw())
        self.legend = tk.Text(detail, height=2, wrap=tk.WORD, state=tk.DISABLED)
        self.legend.grid(row=2, column=0, sticky="ew")
        legend_scroll = ttk.Scrollbar(detail, orient=tk.VERTICAL, command=self.legend.yview)
        legend_scroll.grid(row=2, column=1, sticky="ns")
        self.legend.configure(yscrollcommand=legend_scroll.set)
        table = ttk.Frame(detail)
        table.columnconfigure(0, weight=1)
        table.grid(row=3, column=0, sticky="ew")
        columns = ("customer", "baseline", "recorded", "additional", "outlook",
                   *(f"m{month}" for month in range(1, 13)))
        self.totals = ttk.Treeview(table, show="headings", height=4)
        self._totals_layout = ColumnLayout(self.totals)
        self._monthly_columns = columns
        self._total_columns("monthly", columns)
        for column, heading in zip(columns, (
            "Customer", "3yr Baseline", "Recorded Due", "Est. Additional", "Annual Outlook",
            *month_abbr[1:],
        )):
            self.totals.heading(column, text=heading)
        self.totals.grid(row=0, column=0, sticky="ew")
        vertical = ttk.Scrollbar(table, orient=tk.VERTICAL, command=self.totals.yview)
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(table, orient=tk.HORIZONTAL, command=self.totals.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        self.totals.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.notes = tk.Text(detail, height=5, wrap=tk.WORD, state=tk.DISABLED)
        self.notes.grid(row=4, column=0, sticky="ew", pady=(6, 0))
        note_scroll = ttk.Scrollbar(detail, orient=tk.VERTICAL, command=self.notes.yview)
        note_scroll.grid(row=4, column=1, sticky="ns")
        self.notes.configure(yscrollcommand=note_scroll.set)
        def resize_detail(event: tk.Event) -> None:
            self.summary.configure(wraplength=max(event.width - 8, 100))
            compact = event.height < 360
            self.totals.configure(height=1 if compact else 4)
            self.notes.configure(height=2 if compact else 5)
            self.legend.configure(height=1 if compact else 2)

        detail.bind("<Configure>", resize_detail)
        panes.add(detail, weight=3)
        add_theme_listener(self.chart, lambda _colors: self._draw())

    def refresh(self, parts: list[PartRecord], year: int) -> None:
        self._year = year
        self._parts = parts
        self._groups = {}
        self.customers.delete(*self.customers.get_children())
        try:
            groups = grouped_outlooks(parts, year, date.today(), by="customer")
            data_years = set().union(*(part.data_years() for part in parts)) if parts else set()
        except ValueError as error:
            self._render()
            self.summary.configure(text="Customer comparison unavailable")
            self._notes(str(error))
            messagebox.showerror("Customer Comparison", str(error), parent=self)
            return
        last_complete = date.today().year - 1
        first = min(data_years | {last_complete - 4})
        year_values = tuple(str(y) for y in range(first, max(data_years | {date.today().year}) + 1))
        for combo in (self.start_year, self.end_year):
            combo.configure(values=year_values)
        if not self._range_initialized:
            self.start_year.set(str(first))
            self.end_year.set(str(last_complete))
            self._range_initialized = True
        if not self._initialized and groups:
            self._selected = {group.key for group in groups[:2]}
            self._initialized = True
        for index, group in enumerate(groups):
            iid = str(index)
            self._groups[iid] = group
            self.customers.insert("", tk.END, iid=iid, values=(
                "[x]" if group.key in self._selected else "[ ]", group.customer or "(No customer)",
            ))
        self._render()

    def _click(self, event: tk.Event) -> None:
        iid = self.customers.identify_row(event.y)
        if iid:
            self._toggle(iid)

    def _space(self, _event: tk.Event) -> str:
        iid = self.customers.focus()
        if iid:
            self._toggle(iid)
        return "break"

    def _toggle(self, iid: str) -> None:
        key = self._groups[iid].key
        if key in self._selected:
            self._selected.remove(key)
        else:
            self._selected.add(key)
        self.customers.set(iid, "checked", "[x]" if key in self._selected else "[ ]")
        self._render()

    def _clear(self) -> None:
        self._selected.clear()
        for iid in self._groups:
            self.customers.set(iid, "checked", "[ ]")
        self._render()

    def _visible_selected(self) -> list[ForecastGroup]:
        return [group for group in self._groups.values() if group.key in self._selected]

    def _notes(self, text: str) -> None:
        self.notes.configure(state=tk.NORMAL)
        self.notes.delete("1.0", tk.END)
        self.notes.insert("1.0", text)
        self.notes.configure(state=tk.DISABLED)

    def _change_view(self) -> None:
        trend = self.view.get() == "Multi-Year Trend"
        self.mode.configure(values=("Order units", "Indexed growth (first year = 100)") if trend else
                            ("Order units", "% of annual outlook"))
        self.mode.set("Order units")
        if trend:
            self.trend_controls.grid(row=1, column=0, sticky="ew", pady=4)
        else:
            self.trend_controls.grid_remove()
        self._render()

    def _choose_exclusions(self) -> None:
        try:
            start, end = int(self.start_year.get()), int(self.end_year.get())
        except ValueError:
            messagebox.showerror("Trend years", "Choose a start and end year.", parent=self)
            return
        if start > end:
            messagebox.showerror("Trend years", "Start year must not be after end year.", parent=self)
            return
        dialog = tk.Toplevel(self)
        dialog.title("Exclude incomplete years from trend")
        ttk.Label(dialog, text="Checked years are excluded from the fit and historical display.").pack(padx=12, pady=8)
        canvas = tk.Canvas(dialog, height=240, width=350)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll = ttk.Scrollbar(dialog, orient=tk.VERTICAL, command=canvas.yview)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        canvas.configure(yscrollcommand=scroll.set)
        content = ttk.Frame(canvas, padding=12)
        canvas.create_window(0, 0, window=content, anchor=tk.NW)
        content.bind("<Configure>", lambda _event: canvas.configure(scrollregion=canvas.bbox("all")))
        flags = {}
        for year in range(start, end + 1):
            flag = tk.BooleanVar(value=year in self._excluded_years)
            flags[year] = flag
            ttk.Checkbutton(content, text=str(year), variable=flag).pack(anchor=tk.W)

        def apply() -> None:
            self._excluded_years.difference_update(flags)
            self._excluded_years.update(year for year, flag in flags.items() if flag.get())
            dialog.destroy()
            self._render()

        ttk.Button(content, text="Apply", command=apply).pack(pady=8)
        dialog.transient(self.winfo_toplevel())
        dialog.grab_set()

    def _total_columns(self, view: str, columns: tuple[str, ...]) -> None:
        if self.totals["columns"] != columns:
            self.totals.configure(columns=columns, displaycolumns="#all")
            for column in columns:
                self.totals.column(column, width=110 if view == "monthly" else 115,
                                   minwidth=70 if view == "monthly" else 75,
                                   anchor=tk.W if column == "customer" else tk.E)
        self._totals_layout.show(f"crystal-ball-comparison-{view}", columns)

    def _render(self) -> None:
        if self.view.get() == "Multi-Year Trend":
            self._render_trends()
            return
        self._total_columns("monthly", self._monthly_columns)
        for column, heading in zip(self._monthly_columns[:5], (
            "Customer", "3yr Baseline", "Recorded Due", "Est. Additional", "Annual Outlook",
        )):
            self.totals.heading(column, text=heading)
        groups = self._visible_selected()
        percent = self.mode.get() == "% of annual outlook"
        self.totals.delete(*self.totals.get_children())
        for month in range(1, 13):
            self.totals.heading(f"m{month}", text=month_abbr[month] + (" %" if percent else " Units"))
        for group in groups:
            outlook = group.outlook
            monthly = comparison_values(outlook, percent=percent)
            self.totals.insert("", tk.END, values=(
                group.customer or "(No customer)", f"{outlook.baseline:,.1f}", f"{outlook.recorded:,}",
                f"{outlook.additional:,.1f}", f"{outlook.total:,.1f}",
                *(f"{value:,.1f}" + ("%" if percent else "") for value in monthly),
            ))
        prompt = "Select at least two customers to compare." if len(groups) < 2 else ""
        self.summary.configure(text=(
            f"{self._year} | {len(groups)} customers selected | {self.mode.get()}. {prompt}\n"
            "Lines show recorded + estimated additional demand. Annual table totals remain order units."
        ))
        notes = [
            "Uses Year and Search above; ignores the single-customer dropdown and inactive/short-only flags. "
            "Selections are retained during this session, including customers temporarily hidden by Search.",
            "Baseline = same-month due units in the prior 3 years / 3. Additional = max(baseline - "
            "recorded, 0) per customer/month. Customers forecast independently; totals may exceed the "
            "combined Demand Outlook. Percentage mode divides each month by that customer's annual outlook. "
            "Zero annual outlook is shown as 0% (no seasonal pattern available).",
        ]
        for group in groups:
            notes.append(f"\n{group.customer or '(No customer)'}:\n" + "\n".join(group.outlook.warnings))
        self._notes("\n".join(notes))
        self._draw()

    def _render_trends(self) -> None:
        groups = self._visible_selected()
        self._trends = {}
        self.totals.delete(*self.totals.get_children())
        try:
            start, end = int(self.start_year.get()), int(self.end_year.get())
            years = tuple(year for year in range(start, end + 1) if year not in self._excluded_years)
            horizon = int(self.horizon.get())
            # Validate even when no customers are selected.
            annual_trend([], years, horizon, date.today())
            for group in groups:
                members = [part for part in self._parts if part.key[:1] == group.key]
                self._trends[group.key] = annual_trend(members, years, horizon, date.today())
        except ValueError as error:
            self._trends = {}
            self.summary.configure(text=f"Trend unavailable: {error}")
            self._notes(str(error))
            self._draw()
            return
        future = tuple(range(years[-1] + 1, years[-1] + horizon + 1))
        columns = ("customer", "change", *(f"a{y}" for y in years),
                   *(f"p{y}" for y in future), *(f"r{y}" for y in future))
        self._total_columns("trend", columns)
        for column in columns:
            heading = {"customer": "Customer", "change": "Units / Year"}.get(column)
            if heading is None:
                heading = {"a": "Actual ", "p": "Projected ", "r": "Recorded Due "}[column[0]] + column[1:]
            self.totals.heading(column, text=heading)
        for group in groups:
            trend = self._trends[group.key]
            self.totals.insert("", tk.END, values=(
                group.customer or "(No customer)", "N/A" if trend.slope is None else f"{trend.slope:+,.1f}",
                *(f"{q:,}" for q in trend.actual),
                *((f"{q:,.1f}" for q in trend.projected) if trend.projected else ("N/A",) * horizon),
                *(f"{q:,}" for q in trend.recorded),
            ))
        self.summary.configure(text=(
            f"Annual trend {years[0]}-{years[-1]} | {len(groups)} customers | {self.mode.get()}"
        ))
        notes = ["Solid: recorded annual totals. Dotted: fitted trend. Dashed: projection. "
                 "Squares: recorded due orders in projection years (not added). Table stays in order units.",
                 "Selected fit years: " + ", ".join(map(str, years)) +
                 ". Current/unfinished year excluded by default. Use Exclude years for known partial history.",
                 "Year above does not limit this annual view: use Fit years. Search still applies; "
                 "the single-customer dropdown does not. Indexed growth uses the first selected year = 100."]
        if not groups:
            notes.append("Select customers to display their annual trends.")
        for group in groups:
            notes.append(f"\n{group.customer or '(No customer)'}:\n" + "\n".join(self._trends[group.key].warnings))
        self._notes("\n".join(notes))
        self._draw()

    def _draw(self) -> None:
        colors = palette()
        self.chart.configure(bg=colors["field"], highlightbackground=colors["border"])
        self.notes.configure(bg=colors["field"], fg=colors["fg"])
        self.legend.configure(bg=colors["field"], fg=colors["fg"], state=tk.NORMAL)
        self.legend.delete("1.0", tk.END)
        self.chart.delete("all")
        width, height = self.chart.winfo_width(), self.chart.winfo_height()
        groups = self._visible_selected()
        roles = ("charge", "historical", "success", "purchase_stock", "warning", "select_bg")
        for index, group in enumerate(groups):
            tag = f"series-{index}"
            color = colors[roles[index % len(roles)]]
            self.legend.tag_configure(tag, foreground=color)
            self.legend.insert(tk.END, f"{index + 1}: {group.customer or '(No customer)'}    ", tag)
        self.legend.configure(state=tk.DISABLED)
        if width < 150 or height < 80:
            return
        if not groups:
            self.chart.create_text(
                width / 2, height / 2, text="Select customers to display their comparison.",
                fill=colors["fg"], width=max(width - 30, 100),
            )
            return
        if self.view.get() == "Multi-Year Trend":
            self._draw_trends(groups, width, height, colors)
            return
        percent = self.mode.get() == "% of annual outlook"
        series = [comparison_values(group.outlook, percent=percent) for group in groups]
        maximum = max((max(values) for values in series), default=0) or 1
        maximum *= 1.1
        left, right, top, bottom = 65, 15, 16, 32
        plot_height = height - top - bottom
        for step in range(5):
            value = maximum * step / 4
            y = height - bottom - value / maximum * plot_height
            self.chart.create_line(left, y, width - right, y, fill=colors["border"])
            self.chart.create_text(left - 4, y, anchor=tk.E, fill=colors["fg"],
                                   text=f"{value:,.1f}" + ("%" if percent else ""))
        spacing = (width - left - right) / 12
        for month in range(12):
            self.chart.create_text(left + spacing * (month + .5), height - 12,
                                   text=month_abbr[month + 1], fill=colors["fg"])
        dashes = ((), (6, 3), (2, 3), (8, 3, 2, 3))
        for index, (group, values) in enumerate(zip(groups, series)):
            color = colors[roles[index % len(roles)]]
            dash = dashes[(index // len(roles)) % len(dashes)]
            points = []
            for month, value in enumerate(values):
                x = left + spacing * (month + .5)
                y = height - bottom - value / maximum * plot_height
                points.extend((x, y))
            self.chart.create_line(*points, fill=color, width=2, dash=dash, tags="customer-line")
            self.chart.create_text(points[-2], points[-1] - 8, text=str(index + 1), fill=color)
            for x, y in zip(points[::2], points[1::2]):
                self.chart.create_oval(x - 2, y - 2, x + 2, y + 2, fill=color, outline=color)
            iid = self.totals.get_children()[index]
            self.totals.item(iid, tags=(f"series-{index}",))
            self.totals.tag_configure(f"series-{index}", foreground=color)

    def _draw_trends(self, groups: list[ForecastGroup], width: int, height: int, colors: dict[str, str]) -> None:
        indexed = self.mode.get() != "Order units"
        trends = [self._trends[group.key] for group in groups if group.key in self._trends]
        if not trends:
            return
        first, last = trends[0].years[0], trends[0].future_years[-1]
        values = [
            value for trend in trends
            for data in (trend.actual, trend.fitted, trend.projected, trend.recorded)
            for value in trend.scaled(data, indexed=indexed)
        ]
        low = min([0.0, *values])
        high = max([1.0, *values])
        span = (high - low) * 1.1
        left, right, top, bottom = 65, 20, 16, 32

        def x_for(year: int) -> float:
            return left + (year - first) / (last - first) * (width - left - right)

        def y_for(value: float) -> float:
            return height - bottom - (value - low) / span * (height - top - bottom)

        for step in range(5):
            value = low + span * step / 4
            y = y_for(value)
            self.chart.create_line(left, y, width - right, y, fill=colors["border"])
            self.chart.create_text(left - 4, y, text=f"{value:,.1f}", anchor=tk.E, fill=colors["fg"])
        stride = max(1, (last - first + 1) // max(2, (width - left - right) // 55))
        for year in range(first, last + 1):
            if (year - first) % stride == 0 or year == last:
                self.chart.create_text(x_for(year), height - 12, text=str(year), fill=colors["fg"])
        roles = ("charge", "historical", "success", "purchase_stock", "warning", "select_bg")
        for index, group in enumerate(groups):
            trend = self._trends.get(group.key)
            if trend is None:
                continue
            color = colors[roles[index % len(roles)]]
            for years, data, dash, tag in (
                (trend.years, trend.actual, (), "annual-actual"),
                (trend.years, trend.fitted, (2, 3), "annual-fit"),
                ((trend.years[-1], *trend.future_years),
                 (trend.fitted[-1], *trend.projected) if trend.fitted else (), (7, 4), "annual-projected"),
            ):
                scaled = trend.scaled(data, indexed=indexed)
                points = [coordinate for year, value in zip(years, scaled)
                          for coordinate in (x_for(year), y_for(value))]
                if len(points) >= 4:
                    self.chart.create_line(*points, fill=color, width=2, dash=dash, tags=tag)
                if tag == "annual-actual":
                    for year, value in zip(years, scaled):
                        x, y = x_for(year), y_for(value)
                        self.chart.create_oval(x - 3, y - 3, x + 3, y + 3, fill=color, outline=color, tags=tag)
            for year, value in zip(trend.future_years, trend.scaled(trend.recorded, indexed=indexed)):
                x, y = x_for(year), y_for(value)
                self.chart.create_rectangle(x - 3, y - 3, x + 3, y + 3, outline=color, tags="annual-recorded")
            rows = self.totals.get_children()
            if index < len(rows):
                self.totals.item(rows[index], tags=(f"series-{index}",))
                self.totals.tag_configure(f"series-{index}", foreground=color)
            endpoint = trend.scaled(trend.projected, indexed=indexed)
            if endpoint:
                self.chart.create_text(
                    x_for(trend.future_years[-1]), y_for(endpoint[-1]) - 8,
                    text=str(index + 1), fill=color,
                )
