"""Selected ranked part's annual history and three-year planning trend."""

from datetime import date
from math import isclose
import tkinter as tk
from tkinter import messagebox, ttk

from qms_common.theme import add_theme_listener, palette
from qms_common.cpi_updates import on_cpi_updated
from qms_common.pill_switch import PillSwitch

from .inflation import dollar_base_year, inflation_factor
from .projection_model import QUANTITY, REVENUE, PartRecord, year_fraction_elapsed
from .trend_model import AVERAGE_PRICE, AnnualTrend, annual_trend


CHART_METRICS = {"Order quantity": QUANTITY, "Total sales dollars": REVENUE,
                 "Average price / part": AVERAGE_PRICE}
NOMINAL = "Nominal"
CPI_ADJUSTED = "CPI-adjusted"
DOLLAR_OPTIONS = (NOMINAL, CPI_ADJUSTED)  # the Rankings and Pricing dollar-basis pill


class RankingTrendFrame(ttk.Frame):
    def __init__(self, parent: tk.Misc) -> None:
        super().__init__(parent, padding=(0, 8, 0, 0))
        self.part: PartRecord | None = None
        self.trend: AnnualTrend | None = None
        self.by = QUANTITY
        self._ranking_by = QUANTITY
        self._initialized = False
        self._excluded: set[int] = set()
        self._hover_points: list[tuple[float, float, int, float, str]] = []
        self._notes_text = ""
        self.y_limits = (0.0, 1.0)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(3, weight=1)
        controls = ttk.Frame(self)
        controls.grid(row=0, column=0, sticky="ew")
        ttk.Label(controls, text="Fit years").pack(side=tk.LEFT)
        self.start_year = ttk.Combobox(controls, width=7, state="readonly")
        self.end_year = ttk.Combobox(controls, width=7, state="readonly")
        self.start_year.pack(side=tk.LEFT, padx=6)
        ttk.Label(controls, text="to").pack(side=tk.LEFT)
        self.end_year.pack(side=tk.LEFT, padx=6)
        for combo in (self.start_year, self.end_year):
            combo.bind("<<ComboboxSelected>>", lambda _event: self.render())
        ttk.Button(controls, text="Exclude years...", command=self.choose_exclusions).pack(side=tk.LEFT, padx=6)
        ttk.Button(controls, text="Chart notes...", command=self.show_notes).pack(side=tk.LEFT, padx=6)
        metrics = ttk.Frame(self)
        metrics.grid(row=1, column=0, sticky="ew", pady=(4, 0))
        ttk.Label(metrics, text="Chart metric").pack(side=tk.LEFT)
        self.metric_var = tk.StringVar(value="Order quantity")
        self.metric_combo = ttk.Combobox(
            metrics, textvariable=self.metric_var, values=tuple(CHART_METRICS),
            width=22, state="readonly",
        )
        self.metric_combo.pack(side=tk.LEFT, padx=6)
        self.metric_combo.bind("<<ComboboxSelected>>", lambda _event: self._change_metric())
        self.dollars_var = tk.StringVar(self, value=NOMINAL)
        self.dollars_switch = PillSwitch(metrics, self.dollars_var, DOLLAR_OPTIONS)
        self.dollars_switch.enabled = False
        self.dollars_switch.pack(side=tk.LEFT, padx=6)
        self.dollars_var.trace_add("write", lambda *_: self.render())
        self.title = ttk.Label(self, text="Select a ranked part to display its trend.", wraplength=900)
        self.title.grid(row=2, column=0, sticky="ew", pady=4)
        self.chart = tk.Canvas(self, height=240, highlightthickness=1)
        self.chart.grid(row=3, column=0, sticky="nsew")
        self.chart.bind("<Configure>", lambda _event: self.draw())
        self.chart.bind("<Motion>", self._hover)
        self.chart.bind("<Leave>", lambda _event: self.chart.delete("tooltip"))
        self.bind("<Configure>", self._resize)
        add_theme_listener(self.chart, lambda _colors: self.draw())
        on_cpi_updated(self, self.render)

    @property
    def adjusted(self) -> bool:
        return self.dollars_var.get() == CPI_ADJUSTED

    def _resize(self, event: tk.Event) -> None:
        if event.widget is self:
            self.title.configure(wraplength=max(event.width - 8, 100))

    def _notes(self, text: str) -> None:
        self._notes_text = text

    def show_notes(self) -> None:
        dialog = tk.Toplevel(self)
        dialog.title("Part trend - chart notes")
        dialog.geometry("700x350")
        dialog.transient(self.winfo_toplevel())
        text = tk.Text(dialog, wrap=tk.WORD, padx=8, pady=8)
        scroll = ttk.Scrollbar(dialog, orient=tk.VERTICAL, command=text.yview)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        text.pack(fill=tk.BOTH, expand=True)
        text.configure(yscrollcommand=scroll.set)
        text.insert("1.0", self._notes_text)
        text.configure(state=tk.DISABLED)
        add_theme_listener(text, lambda colors: text.configure(bg=colors["field"], fg=colors["fg"]))

    def set_part(self, part: PartRecord | None, by: str, ranking_year: int) -> None:
        self.part = part
        if by != self._ranking_by:
            self.metric_var.set(next(label for label, metric in CHART_METRICS.items() if metric == by))
        self._ranking_by = by
        self.by = CHART_METRICS[self.metric_var.get()]
        self.dollars_switch.enabled = self.by != QUANTITY
        today = date.today()
        last_complete = min(ranking_year, today.year - 1)
        data_years = part.data_years() if part else set()
        first = min(data_years | {last_complete - 4})
        choices = tuple(str(year) for year in range(first, max(data_years | {today.year}) + 1))
        for combo in (self.start_year, self.end_year):
            combo.configure(values=choices)
        if part and not self._initialized:
            self.start_year.set(str(first))
            self.end_year.set(str(last_complete))
            self._initialized = True
        self.render()

    def _change_metric(self) -> None:
        self.by = CHART_METRICS[self.metric_var.get()]
        self.dollars_switch.enabled = self.by != QUANTITY
        self.render()

    def choose_exclusions(self) -> None:
        try:
            years = self._years(include_excluded=True)
        except ValueError as error:
            messagebox.showerror("Part trend", str(error), parent=self)
            return
        dialog = tk.Toplevel(self)
        dialog.title("Exclude incomplete years")
        ttk.Label(dialog, text="Checked years are excluded from the chart and fit.").pack(padx=12, pady=8)
        canvas = tk.Canvas(dialog, height=220, width=330)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll = ttk.Scrollbar(dialog, orient=tk.VERTICAL, command=canvas.yview)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        canvas.configure(yscrollcommand=scroll.set)
        content = ttk.Frame(canvas, padding=8)
        canvas.create_window(0, 0, window=content, anchor=tk.NW)
        content.bind("<Configure>", lambda _event: canvas.configure(scrollregion=canvas.bbox("all")))
        flags = {}
        for year in years:
            flags[year] = tk.BooleanVar(value=year in self._excluded)
            ttk.Checkbutton(content, text=str(year), variable=flags[year]).pack(anchor=tk.W)

        def apply() -> None:
            self._excluded.difference_update(years)
            self._excluded.update(year for year, flag in flags.items() if flag.get())
            dialog.destroy()
            self.render()

        ttk.Button(content, text="Apply", command=apply).pack(pady=8)
        dialog.transient(self.winfo_toplevel())
        dialog.grab_set()

    def _years(self, *, include_excluded: bool = False) -> tuple[int, ...]:
        try:
            start, end = int(self.start_year.get()), int(self.end_year.get())
        except ValueError as error:
            raise ValueError("Choose start and end fit years.") from error
        if not 1 <= start <= end <= 9996:
            raise ValueError("Choose ordered fit years between 1 and 9996.")
        return tuple(year for year in range(start, end + 1) if include_excluded or year not in self._excluded)

    def render(self) -> None:
        self.trend = None
        if self.part is None:
            self.title.configure(text="Select a ranked part to display its trend.")
            self._notes("")
            self.draw()
            return
        try:
            years = self._years()
            # Three future calendar years, not three years from an old historical selection.
            start = max(date.today().year, years[-1] if years else 0) + 1
            self.trend = annual_trend([self.part], years, 3, date.today(), by=self.by,
                                      projection_start_year=start,
                                      inflation_adjusted=self.by != QUANTITY and self.adjusted)
        except ValueError as error:
            self.title.configure(text=f"Trend unavailable: {error}")
            self._notes(str(error))
            self.draw()
            return
        trend = self.trend
        metric = self.metric_var.get()
        if self.by != QUANTITY:
            metric += (f" | {dollar_base_year(date.today())} dollars (CPI-U)"
                       if self.adjusted else " | Nominal dollars")
        direction = "Insufficient history" if trend.slope is None else (
            "Flat" if isclose(trend.slope, 0, abs_tol=1e-9)
            else "Growing" if trend.slope > 0 else "Declining"
        )
        change = "" if trend.slope is None else f" ({self._value(trend.slope, signed=True)}/year)"
        projections = ", ".join(f"{year}: {self._value(value)}"
                                for year, value in zip(trend.future_years, trend.projected))
        self.title.configure(text=(
            f"{self.part.customer} | {self.part.part_number} | Rev {self.part.revision or '-'}"
            f" | {metric} | {direction}{change}\n"
            f"Projection {projections or 'unavailable: at least two years with recorded evidence required.'}"
        ))
        self._notes(
            "Solid: recorded history. Dotted: fitted trend. Dashed: three-year projection. "
            "Dotted current-year point: annualized pace from current-year-to-date data; "
            "the average-price point is the weighted average of known current-year prices. "
            "Current-year dollar values are nominal and are not CPI-adjusted. "
            + ("Squares: recorded due orders, not added to the projection. " if trend.recorded else "")
            + "Hover over points for values; historical dollars show nominal and CPI-adjusted values. "
            "The Y-axis fits visible data with padding and need not start at zero. "
            "Years without evidence have no history point. "
            "Chart metric/dollar basis do not change ranking order. "
            f"Fit years: {', '.join(map(str, years))}. Linear least-squares fit; not guaranteed orders.\n"
            + "\n".join(trend.warnings)
        )
        self.draw()

    def _value(self, value: float, *, signed: bool = False) -> str:
        precision = 1 if self.by == QUANTITY else 2
        text = format(value, f"{'+' if signed else ''},.{precision}f")
        return f"${text}" if self.by != QUANTITY else text

    def _has_evidence(self, year: int) -> bool:
        if self.part is None:
            return False
        entry = self.part.history.get(year)
        if entry is not None and (
            self.by == QUANTITY or entry.revenue is not None
            and (self.by != AVERAGE_PRICE or entry.quantity > 0)
        ):
            return True
        return any(order.year == year and (
            self.by == QUANTITY or order.unit_price is not None
            and (self.by != AVERAGE_PRICE or order.quantity > 0)
        ) for order in self.part.orders)

    def _current_value(self, today: date) -> float:
        if self.part is None:
            return 0.0
        if self.by == QUANTITY:
            return self.part.pace(today.year, today)
        if self.by == REVENUE:
            return self.part.revenue(today.year) / year_fraction_elapsed(today)

        quantity = 0
        revenue = 0.0
        entry = self.part.history.get(today.year)
        if entry is not None and entry.revenue is not None and entry.quantity > 0:
            quantity += entry.quantity
            revenue += entry.revenue
        for order in self.part.orders_in(today.year):
            if order.unit_price is not None and order.quantity > 0:
                quantity += order.quantity
                revenue += order.unit_price * order.quantity
        return revenue / quantity if quantity else 0.0

    def _hover(self, event: tk.Event) -> None:
        self.chart.delete("tooltip")
        if not self._hover_points:
            return
        point = min(self._hover_points, key=lambda item: (item[0] - event.x) ** 2 + (item[1] - event.y) ** 2)
        x, y, year, value, label = point
        if (x - event.x) ** 2 + (y - event.y) ** 2 > 12 ** 2:
            return
        text = f"{year} | {label}\n{self.metric_var.get()}: {self._value(value)}"
        if self.by != QUANTITY:
            if label == "Recorded history":
                try:
                    base = dollar_base_year(date.today())
                    factor = inflation_factor(year, base)
                except ValueError as error:
                    text += f"\nInflation adjustment unavailable: {error}"
                else:
                    nominal = value / factor if self.adjusted else value
                    text = (f"{year} | {label} | {self.metric_var.get()}\n"
                            f"Nominal: {self._value(nominal)}\n"
                            f"Inflation-adjusted ({base} dollars): {self._value(nominal * factor)}")
            elif label == "Current-year pace":
                text = (f"{year} | Current-year pace | {self.metric_var.get()}\n"
                        f"Nominal (not CPI-adjusted): {self._value(value)}")
            else:
                text += (f"\nConstant {dollar_base_year(date.today())} dollars"
                         if self.adjusted else "\nNominal dollars")
        colors = palette()
        item = self.chart.create_text(0, 0, text=text, anchor=tk.NW, width=max(100, min(380,
                                      self.chart.winfo_width() - 24)), fill=colors["fg"], tags="tooltip")
        bounds = self.chart.bbox(item)
        if bounds is None:
            return
        box_width, box_height = bounds[2] - bounds[0], bounds[3] - bounds[1]
        left = max(8, min(event.x + 14, self.chart.winfo_width() - box_width - 12))
        top = max(8, min(event.y + 14, self.chart.winfo_height() - box_height - 12))
        self.chart.move(item, left - bounds[0], top - bounds[1])
        bounds = self.chart.bbox(item)
        background = self.chart.create_rectangle(
            bounds[0] - 5, bounds[1] - 5, bounds[2] + 5, bounds[3] + 5,
            fill=colors["field"], outline=colors["border"], tags="tooltip",
        )
        self.chart.tag_lower(background, item)

    def draw(self) -> None:
        colors = palette()
        self.chart.configure(bg=colors["field"], highlightbackground=colors["border"])
        self.chart.delete("all")
        self._hover_points = []
        width, height = self.chart.winfo_width(), self.chart.winfo_height()
        if width < 200 or height < 90:
            return
        trend = self.trend
        if trend is None:
            self.chart.create_text(width / 2, height / 2, text=self.title.cget("text"),
                                   fill=colors["fg"], width=max(width - 30, 100))
            return
        recorded = [
            (year, value) for year, value in zip(trend.future_years, trend.recorded)
            if self.part is not None and any(
                order.year == year and (self.by == QUANTITY or order.unit_price is not None)
                and (self.by != AVERAGE_PRICE or order.quantity > 0)
                for order in self.part.orders
            )
        ]
        today = date.today()
        current_year = today.year
        current_value = self._current_value(today) if self._has_evidence(current_year) else None
        current_point = (current_year, current_value) if current_value is not None else None
        actual = [(year, value) for year, value in zip(trend.years, trend.actual)
                  if year < current_year and self._has_evidence(year)]
        values = (*(value for _, value in actual), *trend.fitted, *trend.projected,
                  *(value for _, value in recorded),
                  *((current_value,) if current_value is not None else ()))
        if not values:
            self.chart.create_text(width / 2, height / 2, text="No recorded evidence in selected fit years.",
                                   fill=colors["fg"], width=max(width - 30, 100))
            return
        low, high = min(values), max(values)
        padding = max((high - low) * .1, abs(high) * .02, .01 if self.by != QUANTITY else 1.0)
        low = max(0.0, low - padding) if low >= 0 else low - padding
        high += padding
        self.y_limits = (low, high)
        span = high - low
        left, right, top, bottom = min(110, width * .25), 24, 20, 30
        first, last = min(trend.years[0], current_year), trend.future_years[-1]

        def x_for(year):
            return left + (year - first) / (last - first) * (width - left - right)

        def y_for(value):
            return height - bottom - (value - low) / span * (height - top - bottom)

        for step in range(5):
            value = low + span * step / 4
            y = y_for(value)
            self.chart.create_line(left, y, width - right, y, fill=colors["border"])
            self.chart.create_text(left - 5, y, anchor=tk.E, text=self._value(value), fill=colors["fg"])
        stride = max(1, (last - first + 1) // max(int((width - left - right) / 55), 1))
        for year in range(first, last + 1):
            if (year - first) % stride == 0 or year == last:
                self.chart.create_text(x_for(year), height - 12, text=str(year), fill=colors["fg"])

        def series(years, data, color, tag, label, dash=()):
            points = [coordinate for year, value in zip(years, data) for coordinate in (x_for(year), y_for(value))]
            if len(points) >= 4:
                self.chart.create_line(*points, fill=color, width=2, dash=dash, tags=tag)
            for x, y in zip(points[::2], points[1::2]):
                self.chart.create_oval(x - 3, y - 3, x + 3, y + 3, fill=color, outline=color, tags=tag)
            self._hover_points.extend((x_for(year), y_for(value), year, value, label)
                                      for year, value in zip(years, data))

        series(tuple(year for year, _ in actual), tuple(value for _, value in actual),
               colors["charge"], "actual", "Recorded history")
        previous_actual = [(year, value) for year, value in actual if year < current_year]
        if current_point is not None:
            current_series = (
                (*previous_actual[-1:], current_point)
                if previous_actual else (current_point,)
            )
            series(tuple(year for year, _ in current_series), tuple(value for _, value in current_series),
                   colors["charge"], "current", "Current-year pace", (2, 4))
        if trend.fitted:
            series(trend.years, trend.fitted, colors["historical"], "fit", "Fitted trend", (2, 4))
            series((trend.years[-1], *trend.future_years),
                   (max(trend.fitted[-1], 0.0), *trend.projected),
                   colors["success"], "projected", "Projection", (7, 4))
        for year, value in recorded:
            x, y = x_for(year), y_for(value)
            self.chart.create_rectangle(x - 4, y - 4, x + 4, y + 4, outline=colors["warning"],
                                        width=2, tags="recorded")
            self._hover_points.append((x, y, year, value, "Recorded due orders"))
