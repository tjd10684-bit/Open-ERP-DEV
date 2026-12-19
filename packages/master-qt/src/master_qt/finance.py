"""Qt management reports and planning scenarios backed by the workspace API."""

from __future__ import annotations

import calendar
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import date
from decimal import Decimal, InvalidOperation
from getpass import getuser
from pathlib import Path
from uuid import uuid4

from erp_api.client import ApiClient, RemoteExpenseStore, RemoteFinanceStore, RemoteReconciliationStore
from expense_tracker.expense_model import ExpenseLine, Purchase, ZERO, money, number
from finance.finance_model import REVENUE_BASES, Adjustment, BudgetItem, FinanceData, Scenario, forecast
from finance.ledger_sync import PostingPreview
from finance.opening_balances import OPENING_DATE, OpeningBalancePreview
from finance.period_close import period_lock_token
from finance.reporting import Detail, details, export_details, grouped
from finance.tax import (
    DATE_WARNING, SCOPE_WARNING, TAX_CATEGORIES, UNMAPPED, TaxReport, export_report,
)
from finance.tax_estimate import (
    EXCLUDED_CATEGORIES, FEDERAL_PLANNING_BANDS, INPUT_FIELDS, OPTIONAL_FIELDS, SCOPE, WORKSHEET_WARNING, TaxInputs,
    amount as tax_amount, calculate as calculate_tax, export_estimate, planning_federal_percent, planning_tax,
    report_context,
)
from finance.reconciliation import (
    CLASSIFICATIONS, amount as bank_amount, balance_summary, digest as bank_digest, export_review, is_interim,
    parse_interim_statement, parse_statement_pair,
)
from finance.reconciliation_board_layout import CardKey, visible_records
from ledger.persistence import JournalLine
from PySide6.QtCore import QEvent, QSignalBlocker, Qt, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QGridLayout, QGroupBox, QHBoxLayout,
    QHeaderView, QInputDialog, QLabel, QLineEdit, QMenu, QMessageBox, QPlainTextEdit, QPushButton, QSpinBox,
    QTabWidget, QTableWidget, QTableWidgetItem, QToolButton,
    QScrollArea, QVBoxLayout, QWidget,
)

from qms_common.document_store import (
    copy_into_folder, ensure_folder, make_link, receipts_folder,
)
from finance.ledger_pdf import export_ledger_pdf

from .finance_overview import BreakdownChart, MonthlyChart, Overview, cash
from .flow_layout import flow_row, labelled
from .reconciliation_board import CONFIDENCE, ReconciliationBoard
from .requests import Request, api_context
from .toggle_switch import ToggleSwitch
from .widgets import PageLayout, SlideAnimation, colors_for, hint, segmented, table

MONTHS = tuple(calendar.month_name[1:])
PERIODS = ("Year to Date", "Full Year", *MONTHS)
SCENARIO_STARTS = (*MONTHS, "All Actual")


def _scroll_tab(body: QWidget) -> QScrollArea:
    # A wide hidden page (notably Reconciliation) must not set the minimum width of every tab.
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QScrollArea.Shape.NoFrame)
    area.setWidget(body)
    return area


class FinancePage(QWidget):
    """Finance P&L, source breakdowns and saved forecast scenarios."""

    def __init__(
        self, client: ApiClient | None = None, *, period_actor: str = "", can_reopen_periods: bool = True,
        open_source: Callable[[str, str], None] | None = None,
    ) -> None:
        super().__init__()
        self.client = client
        self.period_actor = period_actor
        self.can_reopen_periods = can_reopen_periods
        self.open_source_callback = open_source
        self.store = RemoteFinanceStore(client) if client is not None else None
        self.reconciliation_store = RemoteReconciliationStore(client) if client is not None else None
        self.request: Request | None = None
        self.data: FinanceData | None = None
        self.overview: Overview | None = None
        self.scenario = Scenario()
        self._original_scenario: Scenario | None = None
        self._summaries: list[dict] = []
        self._loaded = False
        self._dirty = False
        self._scenario_snapshot: tuple = ()
        self._today = date.today()
        self._build_ui()
        self._scenario_snapshot = self._scenario_fields()
        self._set_edit_enabled(client is not None)
        if client is not None:
            self.refresh()

    @property
    def busy(self) -> bool:
        return self.request is not None and self.request.running

    @property
    def dirty(self) -> bool:
        return self._dirty or self._scenario_fields() != self._scenario_snapshot

    def confirm_close(self) -> bool:
        if self.busy:
            return False
        if not self.dirty:
            return True
        return QMessageBox.warning(
            self, "Unsaved Finance Scenario", "Discard unsaved planning changes?",
            QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        ) == QMessageBox.StandardButton.Discard

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        title = QLabel("Finance")
        title.setObjectName("pageTitle")
        root.addWidget(title)
        self.year = QSpinBox()
        self.year.setRange(1900, 9998)
        self.year.setValue(self._today.year)
        self.year.setKeyboardTracking(False)
        self.period = QComboBox()
        self.period.addItems(PERIODS)
        self.period.setCurrentText("Year to Date")
        self.basis = QComboBox()
        self.basis.addItems(REVENUE_BASES)
        self.refresh_button = QPushButton("Refresh / Apply")
        self.export_button = QPushButton("Export Current Report...")
        root.addWidget(flow_row(
            labelled(QLabel("Report year"), self.year), labelled(QLabel("Period"), self.period),
            self.refresh_button, self.export_button,
        ))
        self.tabs = QTabWidget()
        self.overview_tab = _scroll_tab(QWidget())
        self.breakdown_tab = _scroll_tab(QWidget())
        self.projection_tab = QWidget()
        self.tabs.addTab(self.overview_tab, "P&&L Overview")
        self.tabs.addTab(self.breakdown_tab, "Breakdowns")
        root.addWidget(self.tabs, 1)
        self._build_overview()
        self._build_breakdown()
        self._build_projection()
        self.tax_page = FinanceTaxPage(self.client, open_source=self._open_source_record)
        self.tax_tab = _scroll_tab(self.tax_page)
        self.reconciliation_page = FinanceReconciliationPage(self.client, self)
        self.reconciliation_tab = _scroll_tab(self.reconciliation_page)
        self.reconciliation_drawer = _ReconciliationDrawer(self.reconciliation_tab.viewport(), self.reconciliation_page)
        self.ledger_page = FinanceLedgerPage(self.client, self)
        self.tabs.addTab(_scroll_tab(self.projection_tab), "Projections")
        self.tabs.addTab(self.tax_tab, "Tax Preparation")
        self.tabs.addTab(self.reconciliation_tab, "Reconciliation")
        self.ledger_tab = _scroll_tab(self.ledger_page)
        self.tabs.addTab(self.ledger_tab, "General Ledger")
        self.status = QLabel("Connect to a workspace to load Finance.")
        self.status.setWordWrap(True)
        footer = QHBoxLayout()
        footer.addWidget(self.reconciliation_page.details_button)
        footer.addWidget(self.status, 1)
        root.addLayout(footer)
        self.tabs.currentChanged.connect(self._sync_footer)
        self._sync_footer()
        self.refresh_button.clicked.connect(self.refresh)
        self.year.valueChanged.connect(self.refresh)
        self.period.currentTextChanged.connect(self.refresh)
        self.basis.currentTextChanged.connect(self.refresh)
        self.export_button.clicked.connect(self.export_current)

    def _sync_footer(self) -> None:
        self.reconciliation_page.details_button.setVisible(self.tabs.currentWidget() == self.reconciliation_tab)

    def _build_overview(self) -> None:
        layout = QVBoxLayout(self.overview_tab.widget())
        self.timing_exclusions_button = QPushButton("View Timing Exclusions...")
        self.timing_exclusions_button.setEnabled(False)
        self.timing_exclusions_button.clicked.connect(self._show_timing_exclusions)
        layout.addWidget(flow_row(
            labelled(QLabel("Revenue timing"), self.basis), self.timing_exclusions_button,
            hint("Also applies to Revenue breakdowns."),
        ))
        self.overview_summary = QLabel("No report loaded.")
        self.overview_summary.setObjectName("panelTitle")
        self.overview_summary.setWordWrap(True)
        layout.addWidget(self.overview_summary)
        self.overview_note = hint()
        layout.addWidget(self.overview_note)
        self.timing_warning = QLabel()
        self.timing_warning.setTextFormat(Qt.TextFormat.PlainText)
        self.timing_warning.setObjectName("warning")
        self.timing_warning.setWordWrap(True)
        self.timing_warning.hide()
        layout.addWidget(self.timing_warning)
        charts = QHBoxLayout()
        self.comparison_box = QGroupBox("Monthly Revenue vs Expenses")
        self.net_box = QGroupBox("Cumulative Net")
        self.comparison_chart = MonthlyChart()
        self.net_chart = MonthlyChart(cumulative=True)
        self.comparison_chart.month_clicked.connect(self._open_month)
        for box, chart in ((self.comparison_box, self.comparison_chart), (self.net_box, self.net_chart)):
            QVBoxLayout(box).addWidget(chart)
            charts.addWidget(box, 1)
        layout.addLayout(charts)
        layout.addWidget(hint("Click a monthly bar or double-click a row to see its sources in Breakdowns."))
        self.months = table([
            "Month", "Revenue", "Expenses", "Net Before Tax", "Net Margin", "Historical Order Value",
            "Records / Coverage",
        ])
        self.months.setMinimumHeight(185)
        self.months.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.months.setHorizontalScrollMode(QTableWidget.ScrollMode.ScrollPerPixel)
        self.months.cellDoubleClicked.connect(self._open_month)
        layout.addWidget(self.months, 1)
        self.receivable_summary = QLabel()
        self.receivable_summary.setObjectName("cardTitle")
        self.receivable_summary.setWordWrap(True)
        layout.addWidget(self.receivable_summary)
        self.coverage = hint()
        layout.addWidget(self.coverage)
        self.receivables_button = QPushButton("View All Outstanding Invoices")
        self.receivables_button.setEnabled(False)
        self.receivables_button.clicked.connect(self._show_receivables)
        layout.addWidget(self.receivables_button, 0, Qt.AlignmentFlag.AlignLeft)

    def _build_breakdown(self) -> None:
        layout = QVBoxLayout(self.breakdown_tab.widget())
        self.view = QComboBox()
        self.view.addItems(("Expenses", "Revenue", "Receivables", "Historical Orders"))
        self.group_by = QComboBox()
        self.show_all_button = QPushButton("Show All Detail")
        layout.addWidget(flow_row(*[
            labelled(QLabel("View"), self.view), labelled(QLabel("Group by"), self.group_by), self.show_all_button,
        ]))
        self.breakdown_hint = QLabel()
        self.breakdown_hint.setWordWrap(True)
        layout.addWidget(self.breakdown_hint)
        self.rank_chart = BreakdownChart()
        layout.addWidget(self.rank_chart)
        self.group_table = QTableWidget(0, 15)
        self.group_table.setHorizontalHeaderLabels(
            ("Group", *(calendar.month_abbr[month] for month in range(1, 13)), "Total", "% of Selected Total")
        )
        self.group_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.group_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.group_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.group_table.setHorizontalScrollMode(QTableWidget.ScrollMode.ScrollPerPixel)
        self.group_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.group_table.horizontalHeader().setStretchLastSection(True)
        self.group_table.setMinimumHeight(190)
        layout.addWidget(self.group_table, 1)
        self.group_table.itemSelectionChanged.connect(self._selected_group_changed)
        self.detail_caption = QLabel("All selected-period source records")
        layout.addWidget(self.detail_caption)
        self.detail_table = QTableWidget(0, 7)
        self.detail_table.setHorizontalHeaderLabels(
            ("Date", "Customer / Supplier", "Reference", "Description", "Amount", "Due date", "Aging")
        )
        self.detail_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.detail_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.detail_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.detail_table.setHorizontalScrollMode(QTableWidget.ScrollMode.ScrollPerPixel)
        self.detail_table.horizontalHeader().setStretchLastSection(True)
        self.detail_table.setMinimumHeight(180)
        layout.addWidget(self.detail_table, 2)
        self.detail_table.cellDoubleClicked.connect(lambda *_args: self.open_source())
        detail_actions = QHBoxLayout()
        self.open_source_button = QPushButton("Open Source Record")
        self.open_source_button.clicked.connect(self.open_source)
        detail_actions.addWidget(self.open_source_button)
        detail_actions.addStretch(1)
        layout.addLayout(detail_actions)
        self.view.currentTextChanged.connect(self._change_view)
        self.group_by.currentTextChanged.connect(self._change_group)
        self.show_all_button.clicked.connect(lambda: self._render_breakdown(show_all=True))
        self.open_source_button.setEnabled(False)
        self._selected_group = ""
        self._detail_rows: list[Detail] = []
        self._visible_detail_rows: list[Detail] = []
        self._groups: list[tuple[str, list[Detail]]] = []
        self._change_view()

    def _build_projection(self) -> None:
        layout = QVBoxLayout(self.projection_tab)
        toolbar = QHBoxLayout()
        self.scenario_choice = QComboBox()
        self.new_scenario_button = QPushButton("New Scenario...")
        self.save_scenario_button = QPushButton("Save Scenario")
        self.preview_button = QPushButton("Preview Changes")
        for control in (self.scenario_choice, self.new_scenario_button, self.save_scenario_button, self.preview_button):
            toolbar.addWidget(control)
        layout.addLayout(toolbar)
        assumptions = QGroupBox("Planning Assumptions (not actual transactions)")
        form = QFormLayout(assumptions)
        self.scenario_name = QLineEdit()
        self.scenario_year = QLineEdit()
        self.start_month = QComboBox()
        self.start_month.addItems(SCENARIO_STARTS)
        self.tax_percent = QLineEdit()
        self.monthly_revenue = QLineEdit()
        self.monthly_purchases = QLineEdit()
        self.include_schedule = QCheckBox("Include remaining priced scheduled releases by due month")
        for label, control in (
            ("Scenario name", self.scenario_name), ("Scenario year", self.scenario_year),
            ("Forecast starts", self.start_month), ("Tax reserve %", self.tax_percent),
            ("Additional revenue / month", self.monthly_revenue),
            ("Variable purchases / month", self.monthly_purchases),
        ):
            form.addRow(label, control)
        form.addRow(self.include_schedule)
        layout.addWidget(assumptions)
        actions = QHBoxLayout()
        self.add_budget_button = QPushButton("Add Budget...")
        self.edit_budget_button = QPushButton("Edit Budget...")
        self.remove_budget_button = QPushButton("Remove Budget")
        self.add_adjustment_button = QPushButton("Add Adjustment...")
        self.edit_adjustment_button = QPushButton("Edit Adjustment...")
        self.remove_adjustment_button = QPushButton("Remove Adjustment")
        for control in (
            self.add_budget_button, self.edit_budget_button, self.remove_budget_button,
            self.add_adjustment_button, self.edit_adjustment_button, self.remove_adjustment_button,
        ):
            actions.addWidget(control)
        layout.addLayout(actions)
        self.forecast_summary = QLabel("No forecast loaded.")
        self.forecast_summary.setWordWrap(True)
        layout.addWidget(self.forecast_summary)
        self.forecast_chart = MonthlyChart()
        self.forecast_chart.setMinimumHeight(155)
        self.forecast_chart.setAccessibleName("Monthly net by actual and forecast period")
        layout.addWidget(self.forecast_chart)
        self.forecast_note = QLabel()
        self.forecast_note.setWordWrap(True)
        layout.addWidget(self.forecast_note)
        self.forecast_table = QTableWidget(0, 9)
        self.forecast_table.setHorizontalHeaderLabels(
            ("Month", "Source", "Revenue", "Scheduled", "Added revenue", "Purchases", "Overhead",
             "Total Expenses", "Net")
        )
        self.forecast_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.forecast_table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.forecast_table, 1)
        self.budgets = QTableWidget(0, 8)
        self.budgets.setHorizontalHeaderLabels(
            ("Name", "Category", "Basis", "Amount / Hourly Rate", "Monthly Equivalent",
             "Hours / Weeks", "Starts", "Ends")
        )
        self.budgets.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.budgets.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.budgets.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.budgets.cellDoubleClicked.connect(lambda *_args: self.edit_budget())
        budget_box = QGroupBox("Recurring Budget (monthly equivalents; no actual expenses created)")
        budget_layout = QVBoxLayout(budget_box)
        budget_layout.addWidget(self.budgets)
        self.budget_total = QLabel()
        budget_layout.addWidget(self.budget_total)
        layout.addWidget(budget_box, 1)
        self.adjustments = QTableWidget(0, 4)
        self.adjustments.setHorizontalHeaderLabels(("Name", "Month", "Kind", "Amount"))
        self.adjustments.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.adjustments.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.adjustments.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.adjustments.cellDoubleClicked.connect(lambda *_args: self.edit_adjustment())
        adjustment_box = QGroupBox("Anticipated Revenue / One-Time Expense Adjustments")
        adjustment_layout = QVBoxLayout(adjustment_box)
        adjustment_layout.addWidget(self.adjustments)
        layout.addWidget(adjustment_box, 1)
        self.pipeline = QTableWidget(0, 7)
        self.pipeline.setHorizontalHeaderLabels(
            ("PO", "Customer", "Part / Rev", "Remaining Qty", "Due", "Value", "Forecast Treatment")
        )
        self.pipeline.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.pipeline.horizontalHeader().setStretchLastSection(True)
        pipeline_box = QGroupBox("Remaining Scheduled Work: Included and Excluded")
        pipeline_layout = QVBoxLayout(pipeline_box)
        pipeline_layout.addWidget(self.pipeline)
        layout.addWidget(pipeline_box, 1)
        self.scenario_choice.currentIndexChanged.connect(self._select_scenario)
        self.new_scenario_button.clicked.connect(self.new_scenario)
        self.save_scenario_button.clicked.connect(self.save_scenario)
        self.preview_button.clicked.connect(self.preview_scenario)
        self.add_budget_button.clicked.connect(lambda: self.edit_budget(new=True))
        self.edit_budget_button.clicked.connect(self.edit_budget)
        self.remove_budget_button.clicked.connect(self.remove_budget)
        self.add_adjustment_button.clicked.connect(lambda: self.edit_adjustment(new=True))
        self.edit_adjustment_button.clicked.connect(self.edit_adjustment)
        self.remove_adjustment_button.clicked.connect(self.remove_adjustment)
        for control in (
            self.scenario_name, self.scenario_year, self.tax_percent, self.monthly_revenue, self.monthly_purchases,
        ):
            control.textChanged.connect(self._mark_dirty)
        self.start_month.currentTextChanged.connect(self._mark_dirty)
        self.include_schedule.toggled.connect(self._mark_dirty)

    def _set_edit_enabled(self, enabled: bool) -> None:
        for control in (
            self.new_scenario_button, self.save_scenario_button, self.preview_button,
            self.scenario_name, self.scenario_year, self.start_month, self.tax_percent, self.monthly_revenue,
            self.monthly_purchases, self.include_schedule, self.add_budget_button, self.edit_budget_button,
            self.remove_budget_button, self.add_adjustment_button, self.edit_adjustment_button,
            self.remove_adjustment_button,
        ):
            control.setEnabled(enabled)

    def _run(self, action, finished) -> None:
        if self.client is None or self.busy:
            return
        self.setEnabled(False)
        def done(result):
            self.setEnabled(True)
            finished(result)
        def failed(error):
            self.setEnabled(True)
            if self.overview is not None:
                with QSignalBlocker(self.year), QSignalBlocker(self.period), QSignalBlocker(self.basis):
                    self.year.setValue(self.overview.year)
                    self.period.setCurrentText(self.overview.period)
                    self.basis.setCurrentText(self.overview.basis)
            self.status.setText(str(error))
        client = self.client
        self.request = Request(self, lambda: self._with_api(client, action), done, failed)

    @staticmethod
    def _with_api(client, action):
        with api_context(client):
            return action()

    def _period(self) -> tuple[int, list[int]]:
        period = self.period.currentText()
        if period == "Year to Date":
            year = self.year.value()
            end = self._today.month if year == self._today.year else 12 if year < self._today.year else 0
            return year, list(range(1, end + 1))
        if period == "Full Year":
            return self.year.value(), list(range(1, 13))
        if period in MONTHS:
            return self.year.value(), [MONTHS.index(period) + 1]
        raise ValueError("Choose a valid reporting period.")

    def refresh(self, *, drill_down: bool = False) -> None:
        if self.store is None or self.busy:
            return
        try:
            year, months = self._period()
        except ValueError as error:
            self.status.setText(str(error))
            return
        self.status.setText("Loading Finance report data...")
        store = self.store
        period, basis, today = self.period.currentText(), self.basis.currentText(), self._today

        def load():
            data = store.load_data()
            report = Overview(data, year, period, months, basis, today)
            summaries = store.list_scenarios()
            scenario = store.load_scenario(summaries[0]["id"]) if summaries else Scenario()
            return data, summaries, scenario, report

        self._run(load, lambda result: self._loaded_data(result, drill_down))

    def _loaded_data(self, result, drill_down: bool) -> None:
        self.data, self._summaries, scenario, report = result
        self.overview = report
        self._loaded = True
        if self._original_scenario is None or not self.dirty:
            self._set_scenario(scenario)
        self._render_overview(report)
        self._selected_group = ""
        self.group_table.clearSelection()
        if drill_down:
            view = self.view.currentText()
            if report.basis != "Invoice Date" or view == "Receivables":
                view = "Revenue"
            self._open_breakdown(view)
        else:
            self._render_breakdown()
        self._render_scenario()
        self.tax_page.refresh(report.year, self._today)
        self.tax_page.set_planning_net(report.net, report.planning_context)
        if self.tabs.currentWidget() == self.reconciliation_tab:
            self.reconciliation_page.refresh()
        else:
            self.reconciliation_page.refresh_calendar(
                report.year, report.months[-1] if report.months else self._today.month,
            )
        self.ledger_page.refresh()
        self.status.setText("Finance report data loaded from the workspace API.")

    def _render_overview(self, report: Overview) -> None:
        self.overview_summary.setText(report.summary)
        self.overview_note.setText(report.note)
        warnings = report.warnings
        self.timing_warning.setText(
            f"Timing exclusions ({len(warnings)}): " + " ".join(warnings[:2])
            + (" More exclusions available." if len(warnings) > 2 else "") if warnings else ""
        )
        self.timing_warning.setVisible(bool(warnings))
        self.timing_exclusions_button.setEnabled(bool(warnings))
        self.comparison_box.setTitle(f"Monthly {report.value_label} vs Expenses")
        self.net_box.setTitle(f"Cumulative {report.net_label}")
        self.comparison_chart.set_report(report)
        self.net_chart.set_report(report)
        self.months.horizontalHeaderItem(1).setText(report.value_label)
        self.months.horizontalHeaderItem(3).setText("Net Before Tax" if report.actual else "Value less Expenses")
        self.months.horizontalHeaderItem(4).setText("Net Margin" if report.actual else "Difference %")
        self.months.setRowCount(len(report.rows))
        for index, row in enumerate(report.rows):
            values = (
                calendar.month_name[row.month], cash(row.revenue), cash(row.expenses), cash(row.net),
                f"{row.margin:.1f}%" if row.margin is not None else "N/A",
                cash(report.historical[row.month]), report.coverage(row),
            )
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                if 1 <= col <= 5:
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.months.setItem(index, col, item)
        self.months.horizontalHeader().setStretchLastSection(False)
        self.months.resizeColumnsToContents()
        self.months.horizontalHeader().setStretchLastSection(True)
        self._color_losses()
        self.receivable_summary.setText(report.receivables)
        self.receivables_button.setEnabled(True)
        self.coverage.setText(self.data.coverage())

    def _color_losses(self) -> None:
        if self.overview is not None:
            warning = QColor(colors_for(self)["warning"])
            for index, row in enumerate(self.overview.rows):
                if row.net < 0:
                    for column in range(self.months.columnCount()):
                        self.months.item(index, column).setForeground(warning)

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.Type.PaletteChange, QEvent.Type.StyleChange) and hasattr(self, "months"):
            self._color_losses()

    def _show_timing_exclusions(self) -> None:
        if self.overview is None:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Revenue Timing Exclusions")
        layout = QVBoxLayout(dialog)
        messages = QPlainTextEdit()
        messages.setReadOnly(True)
        messages.setPlainText("\n\n".join(self.overview.warnings))
        layout.addWidget(messages)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.resize(650, 380)
        dialog.exec()

    def _open_month(self, index: int) -> None:
        if self.overview is None or not 0 <= index < len(self.overview.rows):
            return
        with QSignalBlocker(self.period):
            self.period.setCurrentText(calendar.month_name[self.overview.rows[index].month])
        self.refresh(drill_down=True)

    def _show_receivables(self) -> None:
        self._open_breakdown("Receivables")

    def _open_breakdown(self, view: str) -> None:
        with QSignalBlocker(self.view):
            self.view.setCurrentText(view)
        self._change_view()
        with QSignalBlocker(self.group_by):
            self.group_by.setCurrentText("Category" if view == "Expenses" else "Customer")
        self.group_table.clearSelection()
        self._render_breakdown(show_all=True)
        self.tabs.setCurrentWidget(self.breakdown_tab)

    def _period_detail(self) -> list[Detail]:
        if self.data is None:
            return []
        year, months = self._period()
        return details(self.data, self.view.currentText(), year, months, self._today, self.basis.currentText())

    def _change_view(self, *_args) -> None:
        options = {
            "Expenses": ("Category", "Supplier"),
            "Revenue": ("Customer",),
            "Receivables": ("Customer", "Aging"),
            "Historical Orders": ("Customer",),
        }.get(self.view.currentText(), ())
        with QSignalBlocker(self.group_by):
            self.group_by.clear()
            self.group_by.addItems(options)
        self._selected_group = ""
        self.group_table.clearSelection()
        self._render_breakdown()

    def _change_group(self, *_args) -> None:
        self._selected_group = ""
        self.group_table.clearSelection()
        self._render_breakdown()

    def _render_breakdown(self, *_args, show_all: bool = False) -> None:
        if self.data is None:
            return
        try:
            rows = self._period_detail()
            group = self.group_by.currentText()
            grouped_rows = grouped(rows, group)
        except ValueError as error:
            self.breakdown_hint.setText(str(error))
            return
        self._groups = grouped_rows
        self._detail_rows = rows
        total = sum((row.amount for row in rows), ZERO)
        self.group_table.setRowCount(len(grouped_rows))
        for index, (name, group_rows) in enumerate(self._groups):
            amount = sum((row.amount for row in group_rows), ZERO)
            monthly = ["--"] * 12 if self.view.currentText() == "Receivables" else [
                cash(sum((row.amount for row in group_rows if int(row.record_date[5:7]) == month), ZERO))
                for month in range(1, 13)
            ]
            values = (
                name, *monthly, cash(amount), f"{amount / total * 100:.1f}%" if total else "0.0%",
            )
            for col, value in enumerate(values):
                self.group_table.setItem(index, col, QTableWidgetItem(value))
        totals = [
            sum((row.amount for row in group_rows), ZERO) for _, group_rows in self._groups
        ]
        self.rank_chart.set_groups(
            list(zip((name for name, _ in self._groups), totals)),
            role="historical" if self.view.currentText() == "Historical Orders" else "charge",
        )
        view = self.view.currentText()
        if view == "Receivables":
            message = (
                f"All outstanding invoices as of {self._today}, across all invoice years; not restricted by report "
                "period. Monthly columns are intentionally blank. Due date unknown invoices remain included."
            )
        elif view == "Expenses":
            category_total = sum((
                sum((row.amount for row in items), ZERO) for _, items in grouped(rows, "Category")
            ), ZERO)
            supplier_total = sum((
                sum((row.amount for row in items), ZERO) for _, items in grouped(rows, "Supplier")
            ), ZERO)
            if supplier_total != category_total or category_total != total:
                raise ValueError("Expense breakdown totals do not reconcile.")
            message = f"Reconciled: supplier totals = category totals = recorded expenses ({cash(total)}). "
            message += "Top 8 shown in chart; all groups in table."
            if self.basis.currentText() == "Reconciled Cash":
                message += (
                    " PROVISIONAL Reconciled Cash: allocated gross payments only; category deduction allocation "
                    "not inferred. See Overview timing exclusions for coverage warnings."
                )
        elif view == "Historical Orders":
            message = (
                f"Historical order value: {cash(total)}. Source unit price x quantity; years and months follow "
                "selected PO due-date timing, otherwise received-date timing. Workbook years are reference only; "
                "not invoiced revenue, payment evidence, cash flow or a forecast. Top 8 shown in chart."
            )
        else:
            basis = self.basis.currentText()
            label = ("Confirmed cash receipts (PROVISIONAL)" if basis == "Reconciled Cash" else
                     "Invoiced revenue" if basis == "Invoice Date" else "Order/payment timing value (not actual P&L)")
            message = f"{label} in selected period: {cash(total)}. Basis: {basis}. Top 8 in chart."
        self.breakdown_hint.setText(message)
        if show_all:
            self._selected_group = ""
            self.group_table.clearSelection()
            self.group_table.setCurrentItem(None)
        visible = next(
            (items for name, items in self._groups if name == self._selected_group), rows,
        )
        self._render_details(visible)

    def _selected_group_changed(self) -> None:
        selected_rows = self.group_table.selectionModel().selectedRows()
        index = selected_rows[0].row() if selected_rows else -1
        if 0 <= index < len(self._groups):
            self._selected_group = self._groups[index][0]
            self._render_details(self._groups[index][1])

    def _render_details(self, rows: list[Detail]) -> None:
        self._visible_detail_rows = rows
        self.open_source_button.setEnabled(bool(rows))
        self.detail_table.setRowCount(len(rows))
        total = sum((row.amount for row in rows), ZERO)
        self.detail_caption.setText(
            f"{self._selected_group or 'All source records'}: {len(rows)} lines / {cash(total)}"
        )
        for index, row in enumerate(rows):
            values = (
                row.record_date, row.party, row.reference, row.description.replace("\n", " "),
                cash(row.amount), row.due_date, row.aging,
            )
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                if col == 4:
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                if col == 0:
                    item.setData(Qt.ItemDataRole.UserRole, (row.source, row.entity_id))
                self.detail_table.setItem(index, col, item)

    def open_source(self) -> None:
        index = self.detail_table.currentRow()
        if not 0 <= index < len(self._visible_detail_rows):
            QMessageBox.information(self, "Select Source", "Select a detail row first.")
            return
        row = self._visible_detail_rows[index]
        self._open_source_record(row.source, row.entity_id)

    def _open_source_record(self, source: str, identity: str) -> None:
        if self.open_source_callback is None:
            QMessageBox.information(
                self, "Open Source",
                "Open Finance through the Open ERP shell to navigate to PO Builder, Invoice Builder or Expense Tracker.",
            )
            return
        try:
            self.open_source_callback(source, identity)
        except (RuntimeError, OSError, ValueError) as error:
            QMessageBox.critical(self, "Finance Source Open Failed", str(error))

    def _scenario_fields(self) -> tuple:
        return (
            self.scenario_name.text(), self.scenario_year.text(), self.start_month.currentText(),
            self.tax_percent.text(), self.monthly_revenue.text(), self.monthly_purchases.text(),
            self.include_schedule.isChecked(),
        )

    def _set_scenario(self, scenario: Scenario) -> None:
        self.scenario = deepcopy(scenario)
        self._original_scenario = deepcopy(scenario)
        self.scenario_name.setText(scenario.name)
        self.scenario_year.setText(str(scenario.year))
        self.start_month.setCurrentIndex(scenario.start_month - 1)
        self.tax_percent.setText(str(scenario.tax_percent))
        self.monthly_revenue.setText(str(scenario.monthly_revenue))
        self.monthly_purchases.setText(str(scenario.monthly_purchases))
        self.include_schedule.setChecked(scenario.include_schedule)
        self._scenario_snapshot = self._scenario_fields()
        self._dirty = False
        self._populate_scenario_choices()

    def _populate_scenario_choices(self) -> None:
        self.scenario_choice.blockSignals(True)
        self.scenario_choice.clear()
        for row in self._summaries:
            self.scenario_choice.addItem(row["name"], row["id"])
        index = self.scenario_choice.findData(self.scenario.entity_id)
        if index >= 0:
            self.scenario_choice.setCurrentIndex(index)
        else:
            self.scenario_choice.setCurrentText(self.scenario.name)
        self.scenario_choice.blockSignals(False)

    def _mark_dirty(self, *_args) -> None:
        self._dirty = True

    def _read_scenario(self) -> Scenario:
        try:
            year = int(self.scenario_year.text())
            start = SCENARIO_STARTS.index(self.start_month.currentText()) + 1
        except ValueError as error:
            raise ValueError("Choose a valid scenario year and forecast start.") from error
        updated = replace(
            self.scenario, name=self.scenario_name.text().strip(), year=year, start_month=start,
            tax_percent=number(self.tax_percent.text(), "Tax reserve %"),
            monthly_revenue=money(self.monthly_revenue.text(), "Monthly additional revenue"),
            monthly_purchases=money(self.monthly_purchases.text(), "Monthly variable purchases"),
            include_schedule=self.include_schedule.isChecked(),
        )
        updated.validate()
        return updated

    def preview_scenario(self) -> None:
        try:
            self.scenario = self._read_scenario()
            self._dirty = True
            self._render_scenario()
            self.status.setText("Preview only; planning assumptions are not saved transactions.")
        except ValueError as error:
            self.status.setText(str(error))

    def _render_scenario(self) -> None:
        if not self._loaded or self.data is None:
            return
        try:
            self.scenario = self._read_scenario()
            result = forecast(self.data, self.scenario, self._today)
        except ValueError as error:
            self.forecast_summary.setText(str(error))
            return
        expense_total = sum((row.expenses for row in result.months), ZERO)
        revenue_total = sum((row.revenue for row in result.months), ZERO)
        self.forecast_summary.setText(
            f"{self.scenario.year} plan | Revenue: {cash(revenue_total)} | Expenses: {cash(expense_total)} | "
            f"Year-End Net: {cash(result.net)} | Reserve: {cash(result.tax_reserve)} | "
            f"After Reserve: {cash(result.net - result.tax_reserve)}"
        )
        self.forecast_chart.set_projection(result.months)
        self.forecast_note.setText("\n".join((
            "Tax reserve is a planning estimate, not a tax calculation. Negative net does not imply a refund.",
            "Forecast assumptions do not create actual transactions.",
            "Actual periods use recorded costs only. Forecast category budgets are reduced by costs already recorded "
            "in that month; additional purchases and revenue are explicitly additive. Scheduled due dates are estimates.",
            *result.warnings,
        )
        ))
        self.forecast_table.setRowCount(len(result.months))
        for index, row in enumerate(result.months):
            values = (
                calendar.month_abbr[row.month], "Forecast" if row.forecast else "Actual",
                f"${row.revenue:.2f}", f"${row.scheduled:.2f}", f"${row.added_revenue:.2f}",
                f"${row.purchases if row.forecast else row.expenses:.2f}", f"${row.overhead:.2f}",
                f"${row.expenses:.2f}", f"${row.net:.2f}",
            )
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                if col == 8 and row.net < 0:
                    item.setForeground(QColor(colors_for(self)["warning"]))
                self.forecast_table.setItem(index, col, item)
        self.pipeline.setRowCount(len(result.pipeline))
        for index, row in enumerate(result.pipeline):
            values = (
                row["po"], row["customer"], f"{row['part']} {row['revision']}".strip(), str(row["quantity"]),
                row["due"], cash(row["value"]) if row["value"] is not None else "Unpriced", row["reason"],
            )
            for col, value in enumerate(values):
                self.pipeline.setItem(index, col, QTableWidgetItem(value))
        self._render_assumptions()

    def _render_assumptions(self) -> None:
        category_names = {row["id"]: row["name"] for row in self.data.categories} if self.data else {}
        self.budgets.setRowCount(len(self.scenario.budgets))
        for index, item in enumerate(self.scenario.budgets):
            values = (
                item.name, category_names.get(item.category_id, "Unknown category"), item.basis,
                f"${item.amount:.2f}", cash(item.monthly_equivalent),
                f"{item.hours_per_week} hrs/wk x {item.weeks_per_month} wk/mo" if item.basis == "Hourly" else "",
                item.starts or "Always", item.ends or "Always",
            )
            for col, value in enumerate(values):
                cell = QTableWidgetItem(value)
                if col == 0:
                    cell.setData(Qt.ItemDataRole.UserRole, item.entity_id)
                self.budgets.setItem(index, col, cell)
        total_budget = sum((item.monthly_equivalent for item in self.scenario.budgets), ZERO)
        self.budget_total.setText(f"All budget monthly equivalents: {cash(total_budget)}")
        self.adjustments.setRowCount(len(self.scenario.adjustments))
        for index, item in enumerate(self.scenario.adjustments):
            values = (item.name, MONTHS[item.month - 1], item.kind, cash(item.amount))
            for col, value in enumerate(values):
                cell = QTableWidgetItem(value)
                if col == 0:
                    cell.setData(Qt.ItemDataRole.UserRole, item.entity_id)
                self.adjustments.setItem(index, col, cell)

    def _select_scenario(self, index: int) -> None:
        identity = self.scenario_choice.itemData(index)
        if not identity or identity == self.scenario.entity_id:
            return
        if self.dirty and QMessageBox.warning(
            self, "Unsaved Finance Scenario", "Discard unsaved planning changes?",
            QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        ) != QMessageBox.StandardButton.Discard:
            self._populate_scenario_choices()
            return
        store = self.store
        self._run(lambda: store.load_scenario(identity), self._scenario_loaded)

    def _scenario_loaded(self, scenario: Scenario) -> None:
        self._set_scenario(scenario)
        self._render_scenario()

    def new_scenario(self) -> None:
        if self.dirty and QMessageBox.warning(
            self, "Unsaved Finance Scenario", "Discard unsaved planning changes?",
            QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        ) != QMessageBox.StandardButton.Discard:
            return
        scenario = replace(
            self.scenario, entity_id=str(uuid4()), name="New Scenario",
            budgets=[replace(item, entity_id=str(uuid4())) for item in self.scenario.budgets],
            adjustments=[replace(item, entity_id=str(uuid4())) for item in self.scenario.adjustments],
        )
        self._set_scenario(scenario)
        self._dirty = True
        self._render_scenario()

    def save_scenario(self) -> None:
        if self.store is None or self.busy:
            return
        try:
            candidate = self._read_scenario()
        except ValueError as error:
            self.status.setText(str(error))
            return
        store = self.store
        original = deepcopy(self._original_scenario)

        def save():
            if original is not None and original.entity_id == candidate.entity_id:
                current = store.load_scenario(original.entity_id)
                if asdict(current) != asdict(original):
                    raise ValueError("This scenario changed on another computer. Refresh before saving.")
            return store.save_scenario(candidate)

        def saved(identity):
            candidate.entity_id = identity
            self.scenario = candidate
            self._summaries = store.list_scenarios()
            self._set_scenario(candidate)
            self._render_scenario()
            self.status.setText("Scenario assumptions saved.")

        self._run(save, saved)

    def edit_budget(self, *, new: bool = False) -> None:
        if self.data is None:
            return
        index = self.budgets.currentRow()
        if not new and not 0 <= index < len(self.scenario.budgets):
            self.status.setText("Select a budget item first.")
            return
        existing = BudgetItem() if new else deepcopy(self.scenario.budgets[index])
        values = _edit_fields(self, "Budget Item", {
            "Name": existing.name,
            "Amount": str(existing.amount),
            "Hours / week": str(existing.hours_per_week),
            "Weeks / month": str(existing.weeks_per_month),
            "Start date": existing.starts,
            "End date": existing.ends,
        })
        if values is None:
            return
        categories = self.data.categories
        bases = ("Monthly", "Annual", "Hourly")
        initial_basis = bases.index(existing.basis) if existing.basis in bases else 0
        basis, selected = QInputDialog.getItem(self, "Budget Basis", "Basis", bases, initial_basis, False)
        if not selected:
            return
        category_names = [row["name"] for row in categories]
        initial_category = next(
            (i for i, row in enumerate(categories) if row["id"] == existing.category_id), 0,
        )
        category_name, selected_category = QInputDialog.getItem(
            self, "Budget Category", "Category", category_names, initial_category, False,
        )
        if not selected_category:
            return
        category_id = next(row["id"] for row in categories if row["name"] == category_name)
        try:
            updated = BudgetItem(
                name=values[0], category_id=category_id, basis=basis, amount=money(values[1], "Budget amount"),
                hours_per_week=number(values[2], "Hours / week"), weeks_per_month=number(values[3], "Weeks / month"),
                starts=values[4], ends=values[5], entity_id=existing.entity_id,
            )
            updated.validate()
            if new:
                self.scenario.budgets.append(updated)
            else:
                self.scenario.budgets[index] = updated
            self._dirty = True
            self._render_scenario()
        except ValueError as error:
            self.status.setText(str(error))

    def _remove_assumption(
        self, widget: QTableWidget, items: list[BudgetItem] | list[Adjustment], label: str,
    ) -> None:
        index = widget.currentRow()
        if not 0 <= index < len(items):
            self.status.setText(f"Select a {label} first.")
            return
        try:
            self.scenario = self._read_scenario()
        except ValueError as error:
            self.status.setText(str(error))
            return
        if QMessageBox.question(
            self, f"Remove {label.title()}",
            f"Remove this {label}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        items.pop(index)
        self._dirty = True
        self._render_scenario()

    def remove_budget(self) -> None:
        self._remove_assumption(self.budgets, self.scenario.budgets, "budget item")

    def edit_adjustment(self, *, new: bool = False) -> None:
        index = self.adjustments.currentRow()
        if not new and not 0 <= index < len(self.scenario.adjustments):
            self.status.setText("Select an adjustment first.")
            return
        existing = Adjustment(month=min(self.scenario.start_month, 12)) if new else deepcopy(
            self.scenario.adjustments[index]
        )
        values = _edit_fields(self, "One-Time Adjustment", {
            "Description": existing.name, "Month (1-12)": str(existing.month), "Amount": str(existing.amount),
        })
        if values is None:
            return
        kind, selected = QInputDialog.getItem(
            self, "Adjustment Type", "Type", ("Revenue", "Expense"), 0, False,
        )
        if not selected:
            return
        try:
            item = Adjustment(
                name=values[0], month=int(values[1]), kind=kind, amount=money(values[2], "Adjustment amount"),
                entity_id=existing.entity_id,
            )
            item.validate()
            if item.month < self.scenario.start_month:
                raise ValueError("Adjustment month must be in the forecast period.")
            if new:
                self.scenario.adjustments.append(item)
            else:
                self.scenario.adjustments[index] = item
            self._dirty = True
            self._render_scenario()
        except ValueError as error:
            self.status.setText(str(error))

    def remove_adjustment(self) -> None:
        self._remove_assumption(self.adjustments, self.scenario.adjustments, "adjustment")

    def export_current(self) -> None:
        from PySide6.QtWidgets import QFileDialog

        if self.tabs.currentWidget() == self.tax_tab:
            self.tax_page.export()
            return
        if self.tabs.currentWidget() == self.ledger_tab:
            self.ledger_page.export_pdf()
            return
        if self.tabs.currentWidget() == self.reconciliation_tab:
            self.reconciliation_page.export_current()
            return
        if self.data is None or self.overview is None:
            self.status.setText("Connect to a workspace and load Finance data before exporting.")
            return
        rows: list[Detail]
        if self.tabs.currentWidget() == self.breakdown_tab:
            rows = self._visible_detail_rows
            path = QFileDialog.getSaveFileName(
                self, "Export Finance Details", "finance-details.csv", "CSV files (*.csv)"
            )[0]
            if path:
                try:
                    warnings = (
                        self.overview.warnings
                        if self.basis.currentText() == "Reconciled Cash" and self.overview is not None else None
                    )
                    export_details(Path(path), rows, warnings)
                except (OSError, ValueError) as error:
                    self.status.setText(f"Export failed: {error}")
        elif self.tabs.currentWidget() == self.overview_tab:
            path = QFileDialog.getSaveFileName(self, "Export Finance Overview", "finance-overview.csv",
                                               "CSV files (*.csv)")[0]
            if path:
                try:
                    self.overview.export(Path(path))
                    self.status.setText(f"Finance overview saved to {path}")
                except (OSError, ValueError) as error:
                    self.status.setText(f"Export failed: {error}")
        else:
            from finance.reporting import export_table
            path = QFileDialog.getSaveFileName(
                self, "Export Finance Projection", "finance-projection.csv", "CSV files (*.csv)"
            )[0]
            if path:
                try:
                    scenario = self._read_scenario()
                    result = forecast(self.data, scenario, self._today)
                    rows = [
                        [calendar.month_name[row.month], "Forecast" if row.forecast else "Actual",
                         str(row.revenue), str(row.scheduled), str(row.added_revenue),
                         str(row.purchases if row.forecast else row.expenses), str(row.overhead),
                         str(row.expenses), str(row.net)]
                        for row in result.months
                    ]
                    rows.extend([["WARNING", "", warning, "", "", "", "", "", ""] for warning in result.warnings])
                    export_table(Path(path), [
                        "Month", "Type", "Revenue", "Scheduled", "Added revenue", "Purchases", "Overhead",
                        "Total Expenses", "Net",
                    ], rows)
                    self.status.setText(f"Finance projection saved to {path}")
                except (OSError, ValueError) as error:
                    self.status.setText(f"Export failed: {error}")


def _edit_fields(parent, title: str, values: dict[str, str]) -> list[str] | None:
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    form = QFormLayout(dialog)
    controls = []
    for label, value in values.items():
        field = QLineEdit(value)
        form.addRow(label, field)
        controls.append(field)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    form.addRow(buttons)
    return [field.text().strip() for field in controls] if dialog.exec() else None


class _TaxAmountItem(QTableWidgetItem):
    def __init__(self, amount: Decimal | None) -> None:
        super().__init__(cash(amount) if amount is not None else "INCOMPLETE")
        self.amount = amount
        self.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

    def __lt__(self, other: QTableWidgetItem) -> bool:
        if isinstance(other, _TaxAmountItem) and self.amount is not None and other.amount is not None:
            return self.amount < other.amount
        return self.text() < other.text()


class FinanceTaxPage(QWidget):
    """API-backed tax-category review, mappings and session-only estimates."""

    def __init__(
        self, client: ApiClient | None, *, open_source: Callable[[str, str], None] | None = None,
    ) -> None:
        super().__init__()
        self.client = client
        self.open_source_callback = open_source
        self.report: TaxReport | None = None
        self.request: Request[TaxReport] | None = None
        self._report_period: tuple[int, date] | None = None
        self._reload_pending = False
        self.pnl_net: Decimal | None = None
        self.planning_context = ""
        layout = QVBoxLayout(self)
        self.summary = QLabel()
        self.summary.setObjectName("panelTitle")
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.export_button = QPushButton("Export Tax Review...")
        self.estimate_button = QPushButton("Detailed Accountant Estimate (2025 Rules Basis)...")
        layout.addWidget(flow_row(self.export_button, self.estimate_button))
        self.status = hint("Connect to a workspace to review expenses.")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        warning = QLabel(DATE_WARNING)
        warning.setObjectName("warning")
        warning.setWordWrap(True)
        layout.addWidget(warning)
        layout.addWidget(hint(SCOPE_WARNING))
        self.planning_box = self._build_planning()
        layout.addWidget(self.planning_box)
        self.totals = table(["Tax preparation category", "Gross recorded costs"])
        self.totals.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.totals.horizontalHeader().setSortIndicator(0, Qt.SortOrder.AscendingOrder)
        self.totals.setMinimumHeight(150)
        layout.addWidget(self.totals, 1)
        mapping_box = QGroupBox("Expense category mapping - all years")
        mapping = QFormLayout(mapping_box)
        mapping.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        mapping.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.category = QComboBox()
        self.category.setPlaceholderText("Choose a category...")
        self.tax_category = QComboBox()
        self.tax_category.addItems(TAX_CATEGORIES)
        for label, combo in (
            ("Shop expense category", self.category), ("Accountant preparation category", self.tax_category),
        ):
            combo.setMinimumContentsLength(14)
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.currentTextChanged.connect(combo.setToolTip)
            mapping.addRow(label, combo)
        self.save_mapping_button = QPushButton("Save Mapping")
        self.save_mapping_button.setShortcut(QKeySequence.StandardKey.Save)
        mapping.addRow(self.save_mapping_button)
        layout.addWidget(mapping_box)
        self.review_only = ToggleSwitch("Show unmapped only")
        self.open_expense_button = QPushButton("Open Expense")
        self.open_expense_button.setEnabled(False)
        layout.addWidget(flow_row(self.review_only, self.open_expense_button))
        layout.addWidget(hint(
            "Double-click a line to review the purchase in Expense Tracker. A receipt link does not verify the file. "
            "Filtering affects detail only, not totals or the exported review."
        ))
        self.details = table([
            "Assumed paid date", "Supplier", "Reference", "Expense category",
            "Tax preparation category", "Description", "Gross cost", "Receipt link recorded",
        ])
        self.details.setHorizontalScrollMode(QTableWidget.ScrollMode.ScrollPerPixel)
        self.details.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.details.horizontalHeader().setSortIndicator(0, Qt.SortOrder.AscendingOrder)
        self.details.horizontalHeader().setStretchLastSection(True)
        self.details.setMinimumHeight(220)
        layout.addWidget(self.details, 2)
        self.details.itemSelectionChanged.connect(
            lambda: self.open_expense_button.setEnabled(self.details.selectionModel().hasSelection())
        )
        self.details.cellDoubleClicked.connect(lambda *_: self.open_source())
        self.open_expense_button.clicked.connect(self.open_source)
        self.review_only.toggled.connect(self._render_details)
        self.category.currentIndexChanged.connect(self._mapping_selected)
        self.save_mapping_button.clicked.connect(self.save_mapping)
        self.export_button.clicked.connect(self.export)
        self.estimate_button.clicked.connect(self.open_estimate)
        self._set_report(None)

    def _build_planning(self) -> QGroupBox:
        box = QGroupBox("Tax estimate - business planning only")
        layout = QVBoxLayout(box)
        self.federal_percent = QLineEdit("0")
        self.state_percent = QLineEdit("3.07")
        for field, name in ((self.federal_percent, "Basic federal %"), (self.state_percent, "State %")):
            field.setAccessibleName(name)
            field.setFixedWidth(field.fontMetrics().horizontalAdvance("100.00") + 24)
            field.textChanged.connect(self.render_planning)
        bands = "; ".join(f"up to ${limit:,}: {rate}%" for limit, rate in FEDERAL_PLANNING_BANDS)
        self.federal_percent.setToolTip(
            "2025 effective planning rates including self-employment tax, single filer with no other income. "
            f"Positive displayed net: {bands}. Not marginal brackets. Resets when net changes."
        )
        self.state_percent.setToolTip(
            "PA default: 3.07% personal income tax. PA taxable profit may differ from P&L net. Local taxes excluded."
        )
        self.suggest_button = QPushButton("Use Suggested Federal %")
        self.suggest_button.clicked.connect(self.suggest_federal)
        layout.addWidget(flow_row(
            labelled(QLabel("Basic federal %"), self.federal_percent),
            labelled(QLabel("State %"), self.state_percent), self.suggest_button,
        ))
        self.net_display = QLabel("Refresh P&L")
        self.planning_estimate = QLabel("Not calculated")
        for output in (self.net_display, self.planning_estimate):
            output.setObjectName("panelTitle")
        layout.addWidget(flow_row(
            labelled(QLabel("Displayed P&L net"), self.net_display),
            labelled(QLabel("Estimated tax burden"), self.planning_estimate),
        ))
        self.planning_hint = hint()
        layout.addWidget(self.planning_hint)
        box.setEnabled(False)
        return box

    @property
    def busy(self) -> bool:
        return self.request is not None and self.request.running

    def set_planning_net(self, net: Decimal, context: str) -> None:
        changed = self.pnl_net != net
        self.pnl_net, self.planning_context = net, context
        self.planning_box.setEnabled(True)
        self.net_display.setText(cash(net))
        if changed:
            self.suggest_federal()
        else:
            self.render_planning()

    def suggest_federal(self) -> None:
        if self.pnl_net is not None:
            with QSignalBlocker(self.federal_percent):
                self.federal_percent.setText(str(planning_federal_percent(self.pnl_net)))
            self.render_planning()

    def render_planning(self) -> None:
        if self.pnl_net is None:
            return
        try:
            amount = planning_tax(self.pnl_net, self.federal_percent.text(), self.state_percent.text())
        except ValueError as error:
            self.planning_estimate.setText("Invalid percentage")
            self.planning_hint.setText(str(error))
            return
        self.planning_estimate.setText(cash(amount))
        ceiling, rate = FEDERAL_PLANNING_BANDS[-1]
        self.planning_hint.setText(
            f"{self.planning_context}. Estimate only: positive displayed net x (federal % + state %). "
            "2025-based rates, not annualized. Excludes local taxes and credits. "
            "This does not verify payments or coverage."
            + (f" Above ${ceiling:,}, the suggested {rate}% is a placeholder. Review or override it."
               if self.pnl_net > ceiling else "")
        )

    def refresh(self, year: int, today: date) -> None:
        self._report_period = year, today
        if self.busy:
            self._reload_pending = True
            return
        self._load_report()

    def _load_report(
        self, *, mapping: tuple[str, str] | None = None, export_path: Path | None = None,
        show_estimate: bool = False,
    ) -> None:
        client, period = self.client, self._report_period
        if client is None or period is None:
            self.status.setText("Connect to a workspace and refresh the tax review first.")
            return
        if self.busy:
            self.status.setText("Wait for the tax review to finish loading.")
            return
        self._reload_pending = False
        self.setEnabled(False)
        self.status.setText("Saving mapping..." if mapping else f"Loading {period[0]} tax review...")

        def load() -> TaxReport:
            with api_context(client):
                store = RemoteFinanceStore(client)
                if mapping:
                    store.save_tax_mapping(*mapping)
                report = store.tax_report(*period)
                if export_path:
                    export_report(export_path, report)
                return report

        def loaded(report: TaxReport) -> None:
            self.setEnabled(True)
            if self._reload_pending:
                self._load_report()
                return
            self._set_report(report)
            if export_path:
                self.status.setText(f"Tax review exported: {export_path}")
            elif mapping:
                self.status.setText("Category mapping saved for all years.")
            else:
                self.status.setText("Review covers the full report year through the cutoff, regardless of P&L period.")
            if show_estimate:
                dialog = TaxEstimateDialogQt(self, report)
                dialog.exec()
                dialog.deleteLater()

        def failed(error: Exception) -> None:
            self.setEnabled(True)
            if not (mapping or export_path or show_estimate):
                self._set_report(None)
            self.status.setText(f"Tax review failed: {error}")
            if self._reload_pending:
                self._load_report()

        self.request = Request(self, load, loaded, failed)

    def _set_report(self, report: TaxReport | None) -> None:
        self.report = report
        for control in (self.category, self.export_button, self.estimate_button, self.review_only):
            control.setEnabled(report is not None)
        selected = self.category.currentData()
        with QSignalBlocker(self.category):
            self.category.clear()
            if report is not None:
                for row in report.categories:
                    name = row["name"] + ("" if row["active"] else " (inactive)")
                    self.category.addItem(name, row["id"])
            self.category.setCurrentIndex(self.category.findData(selected) if selected else -1)
        self.category.setToolTip(self.category.currentText())
        self._mapping_selected()
        if report is None:
            self.summary.setText("No tax preparation report loaded.")
            self.totals.setRowCount(0)
            self.details.setRowCount(0)
            return
        totals = report.totals
        self.summary.setText(
            f"Schedule C expense review {report.year}, through {report.through} | Gross costs: "
            f"{cash(sum(totals.values(), ZERO))} | Unmapped: {cash(totals.get(UNMAPPED, ZERO))} | "
            f"{len(report.rows)} cost lines. "
            "Mappings are not deduction approval."
        )
        self.totals.setSortingEnabled(False)
        self.totals.setRowCount(len(totals))
        for index, (category, amount) in enumerate(totals.items()):
            self.totals.setItem(index, 0, QTableWidgetItem(category))
            self.totals.setItem(index, 1, _TaxAmountItem(amount))
        self.totals.setSortingEnabled(True)
        self.totals.resizeRowsToContents()
        self._render_details()

    def _mapping_selected(self) -> None:
        identity = self.category.currentData()
        selected = self.report is not None and bool(identity)
        self.tax_category.setEnabled(selected)
        self.save_mapping_button.setEnabled(selected)
        if self.report is not None and identity:
            self.tax_category.setCurrentText(self.report.mappings.get(identity, UNMAPPED))
        else:
            self.tax_category.setCurrentIndex(-1)

    def _render_details(self) -> None:
        if self.report is None:
            return
        rows = self.report.rows
        if self.review_only.isChecked():
            rows = [row for row in rows if row.tax_category == UNMAPPED]
        self.details.setSortingEnabled(False)
        self.details.setRowCount(0)
        self.details.setRowCount(len(rows))
        for index, row in enumerate(rows):
            expense = row.expense
            values = (
                expense.expense_date, expense.supplier, expense.reference, expense.category,
                row.tax_category, expense.description or expense.supplier_part, expense.amount,
                "Yes" if row.receipt else "No",
            )
            for col, value in enumerate(values):
                cell = _TaxAmountItem(value) if isinstance(value, Decimal) else QTableWidgetItem(value)
                if col == 0:
                    cell.setData(Qt.ItemDataRole.UserRole, expense.purchase_id)
                self.details.setItem(index, col, cell)
        self.details.setSortingEnabled(True)
        self.details.resizeColumnsToContents()

    def open_source(self) -> None:
        selected = self.details.selectionModel().selectedRows()
        if not selected:
            self.status.setText("Select an expense transaction first.")
        elif self.open_source_callback is None:
            self.status.setText("Open Finance through the Open ERP shell to navigate to Expense Tracker.")
        else:
            self.open_source_callback("Expense", selected[0].data(Qt.ItemDataRole.UserRole))

    def save_mapping(self) -> None:
        if self.report is None or not self.category.currentData():
            self.status.setText("Choose an expense category to map.")
            return
        self._load_report(mapping=(self.category.currentData(), self.tax_category.currentText()))

    def export(self) -> None:
        if self.busy:
            self.status.setText("Wait for the tax review to finish loading before exporting.")
            return
        if self.report is None:
            self.status.setText("Load the tax report before exporting.")
            return
        path = QFileDialog.getSaveFileName(
            self, "Export Tax Preparation Review", f"tax-review-{self.report.year}.csv", "CSV files (*.csv)"
        )[0]
        if path:
            self._load_report(export_path=Path(path))

    def open_estimate(self) -> None:
        if self.report is None:
            self.status.setText("Load the tax report before opening the estimate.")
            return
        self._load_report(show_estimate=True)


class TaxEstimateDialogQt(QDialog):
    """Explicit, non-persisted worksheet using the existing Finance estimate model."""

    def __init__(self, parent: QWidget, report: TaxReport) -> None:
        super().__init__(parent)
        self.report = report
        self.changed = False
        self.exported = False
        self.setWindowTitle(f"{report.year} Tax Estimate - 2025 Rules Basis / Single / Chippewa Township")
        area = self.screen().availableGeometry()
        self.resize(min(900, int(area.width() * .95)), min(720, int(area.height() * .9)))
        outer = QVBoxLayout(self)
        body = QWidget()
        self.scroll = _scroll_tab(body)
        outer.addWidget(self.scroll, 1)
        layout = QVBoxLayout(body)
        context = QLabel(report_context(report))
        context.setObjectName("warning")
        context.setWordWrap(True)
        layout.addWidget(context)
        for text in (SCOPE, DATE_WARNING, WORKSHEET_WARNING):
            layout.addWidget(hint(text))

        approval_box = QGroupBox("Explicit Schedule C deduction approvals")
        approval_grid = QGridLayout(approval_box)
        approval_grid.setColumnStretch(0, 1)
        self.approvals: dict[str, QLineEdit] = {}
        for index, (category, gross) in enumerate(sorted(report.totals.items())):
            label = QLabel(f"{category}\nGross recorded cost: {cash(gross)}")
            label.setWordWrap(True)
            approval_grid.addWidget(label, index, 0)
            if category in EXCLUDED_CATEGORIES:
                approval_grid.addWidget(hint("Excluded; map/review source"), index, 1)
                continue
            editor = QLineEdit("0")
            editor.setAccessibleName(f"Approved deduction: {category}")
            self.approvals[category] = editor
            approval_grid.addWidget(editor, index, 1)
        if not report.rows:
            approval_grid.addWidget(hint("No recorded costs for this report year."))
        layout.addWidget(approval_box)

        inputs_box = QGroupBox("Reviewed full-year inputs (dollars unless percent)")
        inputs_grid = QGridLayout(inputs_box)
        inputs_grid.setColumnStretch(0, 1)
        self.inputs: dict[str, QLineEdit] = {}
        for index, (key, text, default) in enumerate(INPUT_FIELDS):
            label = QLabel(text)
            label.setWordWrap(True)
            editor = QLineEdit(default)
            editor.setAccessibleName(text)
            self.inputs[key] = editor
            inputs_grid.addWidget(label, index, 0)
            inputs_grid.addWidget(editor, index, 1)
        layout.addWidget(inputs_box)
        self.confirm_scope = ToggleSwitch("I confirm the scope, inputs and approved deductions.")
        layout.addWidget(self.confirm_scope)
        self.results = table(["Calculation component", "Estimated amount"])
        self.results.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.results.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        self.results.setMinimumHeight(260)
        layout.addWidget(self.results)
        self.status = QLabel("Not calculated. Blank local inputs remain unconfirmed.")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        outer.addWidget(self.status)
        self.calculate_button = QPushButton("Calculate Estimate")
        self.calculate_button.setObjectName("primaryAction")
        self.export_button = QPushButton("Export Estimate CSV...")
        self.close_button = QPushButton("Close")
        outer.addWidget(flow_row(self.calculate_button, self.export_button, self.close_button))
        self.calculate_button.clicked.connect(self.calculate)
        self.export_button.clicked.connect(self.export)
        self.close_button.clicked.connect(self.reject)
        for editor in (*self.inputs.values(), *self.approvals.values()):
            editor.textChanged.connect(self.invalidate)
        self.confirm_scope.toggled.connect(self.invalidate)

    def invalidate(self) -> None:
        self.changed = True
        self.exported = False
        self.results.setRowCount(0)
        self.status.setText("Inputs changed. Recalculate; previous results are no longer current.")

    def values(self) -> tuple[TaxInputs, dict[str, Decimal]]:
        data: dict[str, Decimal] = {}
        for key, label, _default in INPUT_FIELDS:
            text = self.inputs[key].text().strip()
            if text or key not in OPTIONAL_FIELDS:
                data[key] = tax_amount(text, label)
        inputs = TaxInputs(**data)
        approvals = {key: tax_amount(value.text(), key) for key, value in self.approvals.items()}
        return inputs, approvals

    def calculate(self) -> bool:
        try:
            inputs, approvals = self.values()
            result = calculate_tax(self.report, inputs, approvals, confirmed=self.confirm_scope.isChecked())
        except ValueError as error:
            self.results.setRowCount(0)
            self.status.setText(f"Estimate not calculated: {error}")
            return False
        self.results.setSortingEnabled(False)
        self.results.setRowCount(len(result.components))
        for index, (name, value) in enumerate(result.components.items()):
            self.results.setItem(index, 0, QTableWidgetItem(name))
            self.results.setItem(index, 1, _TaxAmountItem(value))
        self.results.setSortingEnabled(True)
        self.results.resizeRowsToContents()
        liability = result.components["Combined baseline liability"]
        balance = result.components["Combined balance before credits"]
        if liability is None or balance is None:
            subtotal = result.components["Known tax subtotal (NOT a complete total if local inputs missing)"]
            assert subtotal is not None
            self.status.setText(
                f"INCOMPLETE. Known subtotal: {cash(subtotal)} (NOT a combined total). "
                "Confirm local taxable wages, EIT percent and applicable LST."
            )
        else:
            self.status.setText(
                f"Combined baseline liability BEFORE credits: {cash(liability)} | "
                f"Remaining balance before credits: {cash(balance)}. Not a return."
            )
        self.scroll.ensureWidgetVisible(self.results)
        return True

    def export(self) -> None:
        if not self.calculate():
            return
        path = QFileDialog.getSaveFileName(
            self, "Export Tax Estimate (2025 Rules Basis)", f"tax-estimate-{self.report.year}.csv", "CSV files (*.csv)"
        )[0]
        if not path:
            return
        try:
            inputs, approvals = self.values()
            export_estimate(Path(path), self.report, inputs, approvals, confirmed=self.confirm_scope.isChecked())
            self.exported = True
            self.status.setText(f"{self.status.text()}\nEstimate exported: {path}")
        except (ValueError, OSError) as error:
            self.status.setText(f"Export failed: {error}")

    def reject(self) -> None:
        if self.changed and not self.exported and QMessageBox.question(
            self, "Discard Tax Worksheet?",
            "This worksheet is not saved in the database. Close without exporting the current inputs and approvals?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        super().reject()


class _ReconciliationDrawer(QScrollArea):
    """Slide over the bottom of the tab without moving cards or changing the board's scroll range."""

    def __init__(self, viewport: QWidget, panel: FinanceReconciliationPage) -> None:
        super().__init__(viewport)
        self.setObjectName("reconciliationDrawer")
        self.setAccessibleName("Statement and transaction details")
        self.setFrameShape(QScrollArea.Shape.NoFrame)
        self.setWidgetResizable(True)
        self.animation = SlideAnimation(self)
        self.animation.valueChanged.connect(self._slide)
        body = QWidget()
        body.setObjectName("reconciliationDetails")
        layout = QVBoxLayout(body)
        layout.addWidget(panel.detail)
        layout.addWidget(panel.summary)
        self.setWidget(body)
        self.hide()
        self.button = panel.details_button
        self.button.toggled.connect(self._toggle)
        QShortcut(QKeySequence(Qt.Key.Key_Escape), self, lambda: self.button.setChecked(False))
        viewport.installEventFilter(self)

    def _toggle(self, expanded: bool) -> None:
        self.button.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.UpArrow)
        if expanded and self.isHidden():
            self.verticalScrollBar().setValue(0)
        self.animation.set_expanded(expanded, self.button.isVisible())

    def eventFilter(self, watched, event) -> bool:
        if (
            (event.type() == QEvent.Type.Resize and watched is self.parentWidget())
            or (event.type() == QEvent.Type.LayoutRequest and watched is self.widget())
        ):
            self._slide(self.animation.currentValue())
        return super().eventFilter(watched, event)

    def _slide(self, progress: float) -> None:
        if not progress:
            self.hide()
            return
        area = self.parentWidget().rect()
        # A scrollbar left over from longer notes can otherwise wrap the last line and keep itself visible.
        width = area.width() - self.verticalScrollBar().sizeHint().width()
        height = min(self.widget().heightForWidth(width) + self.contentsMargins().top(), area.height() // 2)
        self.setGeometry(0, area.height() - round(height * progress), area.width(), height)
        if self.isHidden():
            self.show()
            self.raise_()


class FinanceReconciliationPage(QWidget):
    """Workspace-API bank review, matching and statement workflows."""

    def __init__(self, client: ApiClient | None, finance_page: FinancePage) -> None:
        super().__init__()
        self.client = client
        self.finance_page = finance_page
        self.store = RemoteReconciliationStore(client) if client is not None else None
        self.expenses = RemoteExpenseStore(client) if client is not None else None
        self.request: Request | None = None
        self.accounts: list[dict] = []
        self.periods: list[dict] = []
        self.report: dict | None = None
        self.board_data: dict | None = None
        self.selected_bank_id: str | None = None
        self.selected_source: CardKey | None = None
        self._entry_rows: dict[str, int] = {}
        self._source_rows: dict[CardKey, int] = {}
        self._queued_transaction_id: str | None = None
        self._pending_bank_id: str | None = None
        self._linked_bank_id: str | None = None
        self._success_notice = ""
        self._calendar = (date.today().year, date.today().month)
        layout = PageLayout(self)
        self.account = QComboBox()
        self.year = QSpinBox()
        self.year.setRange(1900, 9998)
        self.year.setValue(self._calendar[0])
        self.month = QComboBox()
        self.month.addItems(MONTHS)
        self.month.setCurrentIndex(self._calendar[1] - 1)
        self.period = QComboBox()
        self.refresh_button = QPushButton("Refresh")
        self.add_account_button = QPushButton("Add Account...")
        self.bank_files_button = QPushButton("Bank Files / Import...")
        setup = QMenu("Bank Setup", self)
        setup.addAction("Rename Account...", self.rename_account)
        setup.addSeparator()
        setup.addAction("Bank Rules...", self.bank_rules)
        setup.addAction("Payee Hints...", self.payee_rules)
        statements = QMenu("Statements", self)
        statements.addAction("Add Statement...", self.add_period)
        statements.addAction("Edit Statement...", self.edit_period)
        statements.addAction("Attach Saved Originals...", self.attach_saved_import)
        layout.addWidget(flow_row(
            labelled(QLabel("Account"), self.account), self.add_account_button, self._menu_button(setup),
            labelled(QLabel("Year"), self.year), labelled(QLabel("Month"), self.month),
            labelled(QLabel("Statement"), self.period), self.refresh_button,
            self.bank_files_button, self._menu_button(statements),
        ))
        switch, self.view_group = segmented(("Board", "Tables"), self._switch_view)
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("Bank or source...")
        self.filter.setClearButtonEnabled(True)
        self.filter.setAccessibleName("Filter reconciliation records")
        self.filter.setToolTip("Find transactions and sources. Selected and connected records stay visible.")
        self.show_suggestions = ToggleSwitch("Show suggestions")
        self.show_suggestions.setChecked(True)
        self.link_button = QPushButton("Link Selected...")
        self.open_source_button = QPushButton("Open Source")
        self.transaction_menu = QMenu("Transaction", self)
        self.transaction_menu.addAction("Match Selected...", self.match_selected)
        self.transaction_menu.addAction("Classify / Clear...", self.classify_selected)
        self.transaction_menu.addAction("Create Expense...", self.create_expense)
        self.transaction_menu.addSeparator()
        self.transaction_menu.addAction("Notes / Evidence...", self.annotate_selected)
        self.transaction_menu.addAction("Attach Evidence...", self.attach_evidence)
        payments = QMenu("Payments", self)
        self.record_payment_action = payments.addAction("Record Invoice Paid...", self.record_payment)
        self.owner_paid_action = payments.addAction("Mark Source Owner Paid...", self.owner_paid)
        review = QMenu("Review", self)
        review.addAction("Review Warnings...", self.show_warnings)
        review.addAction("All Open Items...", self.open_items)
        review.addSeparator()
        review.addAction("Mark Statement Reviewed...", self.review_statement)
        reports = QMenu("Reports", self)
        reports.addAction("Export Statement Review...", self.export_statement)
        reports.addAction("Interactive Report...", self.interactive_report)
        layout.addWidget(flow_row(
            switch, labelled(QLabel("Find"), self.filter), self.show_suggestions,
            self.link_button, self.open_source_button,
            self._menu_button(self.transaction_menu), self._menu_button(payments),
            self._menu_button(review), self._menu_button(reports),
        ))
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.board = ReconciliationBoard()
        layout.addWidget(self.board, 1)
        self.entries = QTableWidget(0, 7)
        self.entries.setHorizontalHeaderLabels(
            ("Date", "Description", "Amount", "Balance", "Status", "Classification", "Notes")
        )
        self.sources = QTableWidget(0, 7)
        self.sources.setHorizontalHeaderLabels(
            ("Kind", "Date", "Reference", "Description", "Remaining", "State", "Suggestion")
        )
        for view in (self.entries, self.sources):
            view.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
            view.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
            view.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
            view.horizontalHeader().setStretchLastSection(True)
            view.setMinimumHeight(120)
        layout.addWidget(self.entries, 2)
        layout.addWidget(self.sources, 1)
        self._switch_view("Board")
        self.details_button = QToolButton()
        self.details_button.setObjectName("reconciliationToggle")
        self.details_button.setCheckable(True)
        self.details_button.setText("Details")
        self.details_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.details_button.setArrowType(Qt.ArrowType.UpArrow)
        self.details_button.setToolTip("Statement summary and selected bank transaction (Esc to close).")
        self.detail = QLabel()
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        self.detail.setWordWrap(True)
        self.summary = QLabel("Statement history stays in the selected workspace.")
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setWordWrap(True)
        self.account.currentIndexChanged.connect(self.refresh)
        self.year.valueChanged.connect(self._calendar_changed)
        self.month.currentIndexChanged.connect(self._calendar_changed)
        self.period.currentIndexChanged.connect(self.refresh)
        self.refresh_button.clicked.connect(self.refresh)
        self.add_account_button.clicked.connect(self.add_account)
        self.bank_files_button.clicked.connect(self.import_statement_pair)
        self.board.selectionRequested.connect(self._select_cards)
        self.board.linkRequested.connect(self.link_selected)
        self.board.sourceActivated.connect(self.open_selected_source)
        self.entries.itemSelectionChanged.connect(self._table_selection)
        self.sources.itemSelectionChanged.connect(self._table_selection)
        self.sources.itemDoubleClicked.connect(lambda _item: self.open_selected_source())
        self.filter.textChanged.connect(self._render_records)
        self.show_suggestions.toggled.connect(self._render_records)
        self.link_button.clicked.connect(self.link_selected)
        self.open_source_button.clicked.connect(self.open_selected_source)
        for control in (
            self.account, self.year, self.month, self.period, self.refresh_button,
            self.add_account_button, self.bank_files_button,
        ):
            control.setEnabled(client is not None)
        self._sync_selection()

    def _menu_button(self, menu: QMenu) -> QPushButton:
        button = QPushButton(menu.title())
        button.setAccessibleName(f"{menu.title()} menu")
        button.setMenu(menu)
        if self.client is None:
            button.setEnabled(False)
            for action in menu.actions():
                action.setEnabled(False)
        return button

    def _switch_view(self, choice: str) -> None:
        board = choice == "Board"
        self.board.setVisible(board)
        self.entries.setVisible(not board)
        self.sources.setVisible(not board)
        self._instructions = (
            "Drag to link or click a blue suggestion to review. Confirm to save. Double-click a source to open it."
            if board else
            "Select a bank transaction and an expense or invoice, then use Link Selected. Double-click a source to open it."
        )
        self.status.setText(self._instructions)
        if board and self.selected_bank_id:
            self.board.reveal(("Bank", self.selected_bank_id))
        elif board and self.selected_source:
            self.board.reveal(self.selected_source)

    @property
    def busy(self) -> bool:
        return self.request is not None and self.request.running

    def refresh_calendar(self, year: int, month: int) -> None:
        self._calendar = (year, month)
        self.year.blockSignals(True)
        self.month.blockSignals(True)
        self.year.setValue(year)
        self.month.setCurrentIndex(month - 1)
        self.year.blockSignals(False)
        self.month.blockSignals(False)
        self.refresh()

    def _calendar_changed(self, *_args) -> None:
        self._calendar = (self.year.value(), self.month.currentIndex() + 1)
        self.period.blockSignals(True)
        self.period.setCurrentIndex(0)
        self.period.blockSignals(False)
        self.refresh()

    def _run(self, action, finished) -> None:
        if self.client is None or self.busy:
            return
        client = self.client
        self.setEnabled(False)
        def done(result):
            self.setEnabled(True)
            finished(result)
        def failed(error):
            self.setEnabled(True)
            self.status.setText(str(error))
        self.request = Request(self, lambda: self._with_api(client, action), done, failed)

    @staticmethod
    def _with_api(client, action):
        with api_context(client):
            return action()

    def refresh(self, *_args) -> None:
        if self.store is None or self.busy:
            return
        chosen = self.account.currentData()
        chosen_period = self.period.currentData()
        year, month = self.year.value(), self.month.currentIndex() + 1
        store = self.store

        def load():
            accounts = store.accounts()
            account_id = chosen if any(row["id"] == chosen for row in accounts) else (
                accounts[0]["id"] if accounts else ""
            )
            periods = store.periods(account_id) if account_id else []
            period_id = chosen_period if any(row["id"] == chosen_period for row in periods) else ""
            data = store.load_board(period_id) if period_id else (
                store.load_board(account_id=account_id, year=year, month=month) if account_id else None
            )
            return accounts, account_id, periods, period_id, data

        self._run(load, self._loaded)

    def _loaded(self, result) -> None:
        self.accounts, account_id, self.periods, period_id, data = result
        self.account.blockSignals(True)
        self.account.clear()
        for row in self.accounts:
            self.account.addItem(f"{row['name']} ({row['kind']})", row["id"])
        self.account.setCurrentIndex(self.account.findData(account_id) if account_id else -1)
        self.account.blockSignals(False)
        self.period.blockSignals(True)
        self.period.clear()
        self.period.addItem("Calendar month", "")
        for row in self.periods:
            self.period.addItem(f"{row['starts']} – {row['ends']}", row["id"])
        self.period.setCurrentIndex(self.period.findData(period_id) if period_id else 0)
        self.period.blockSignals(False)
        self._display_board(data)

    def _display_board(self, data: dict | None) -> None:
        self.board_data = data
        self.report = report = data["report"] if data else None
        pending, self._pending_bank_id = self._pending_bank_id, None
        linked, self._linked_bank_id = self._linked_bank_id, None
        if pending:
            self.selected_bank_id, self.selected_source = pending, None
        self._render_records()
        warnings = report.get("warnings", []) if report else []
        review_notes = f"{len(warnings)} review note{'s' if len(warnings) != 1 else ''}"
        self.details_button.setText(f"Details ({review_notes})" if warnings else "Details")
        if not report:
            self.summary.setText("Add a bank account and import a statement to begin.")
            return
        statements = report.get("statements", [report])
        state = ("Changed since review" if report["changed"] else
                 "Reviewed" if report["period"]["reviewed_hash"] else "In progress")
        summary = [
            f"{self.month.currentText()} {self.year.value()} | {len(report['entries'])} bank transaction(s) | "
            f"{state} | {balance_summary(report)} | "
            f"Latest posted {report.get('latest') or '(none)'}"
        ]
        summary.extend(
            f"Statement {item['period']['starts']} through {item['period']['ends']} | "
            f"{balance_summary(item)} | "
            f"{'Changed since review' if item['changed'] else 'Reviewed' if item['period']['reviewed_hash'] else 'Not reviewed'}"
            for item in statements
        )
        if not statements:
            summary.append(
                "No statement yet. Use Bank Files to add an in-progress CSV, or a complete CSV and statement PDF."
            )
        if warnings:
            summary.append(
                f"{review_notes}; use Review > Review Warnings for the full list. "
                + " | ".join(warnings[:2])
            )
        summary.append(
            "Pending activity is excluded. Confirm every match/classification; reviewed statements remain editable "
            "and changed sources continue to show warnings."
        )
        self.summary.setText("\n".join(summary))
        self.status.setText(self._success_notice or self._instructions)
        self._success_notice = ""
        if self._queued_transaction_id:
            identity, self._queued_transaction_id = self._queued_transaction_id, None
            self.open_transaction(identity)
        elif pending or linked:
            identity = pending or linked
            if not identity or identity != self.selected_bank_id:
                self.status.setText("This bank transaction is no longer available in its statement.")
                return
            self.board.reveal(("Bank", identity))
            self.entries.scrollToItem(self.entries.item(self._entry_rows[identity], 0))
            view = self.entries if self.board.isHidden() else self.board
            self.finance_page.reconciliation_tab.ensureWidgetVisible(view, 0, 0)
            entry = self._selected_entry()
            if linked == identity and entry["status"] == "Matched" and any(
                item["source"] == "Invoice" for item in entry["allocations"]
            ):
                self.record_payment(offer=True)

    def open_transaction(self, identity: str) -> None:
        if self.store is None:
            self.status.setText("Connect to a workspace to open bank transactions.")
            return
        if self.busy:
            self._queued_transaction_id = identity
            return
        self._run(lambda: self.store.transaction(identity), self._transaction_loaded)

    def _transaction_loaded(self, transaction: dict) -> None:
        account_index = self.account.findData(transaction["account_id"])
        if account_index < 0:
            self.status.setText("This bank transaction belongs to an unavailable account.")
            return
        self.account.blockSignals(True)
        self.year.blockSignals(True)
        self.month.blockSignals(True)
        self.period.blockSignals(True)
        self.account.setCurrentIndex(account_index)
        when = date.fromisoformat(transaction["date"])
        self.year.setValue(when.year)
        self.month.setCurrentIndex(when.month - 1)
        self.period.setCurrentIndex(0)
        self.account.blockSignals(False)
        self.year.blockSignals(False)
        self.month.blockSignals(False)
        self.period.blockSignals(False)
        self._pending_bank_id = transaction["id"]
        self.refresh()

    def _render_records(self) -> None:
        data = self.board_data
        show = self.show_suggestions.isChecked()
        entries, sources = visible_records(
            data, self.filter.text(), self.selected_bank_id, self.selected_source, show,
        ) if data else ([], [])
        self.board.set_records(entries, sources, data["suggestions"] if data and show else None)
        self._entry_rows = {entry["id"]: index for index, entry in enumerate(entries)}
        self._source_rows = {
            (row["kind"], row["id"]): index for index, row in enumerate(sources) if row["kind"] != "Delivery"
        }
        with QSignalBlocker(self.entries), QSignalBlocker(self.sources):
            self.entries.setRowCount(len(entries))
            for index, entry in enumerate(entries):
                values = (
                    entry["date"], entry["description"], str(entry["amount"]), str(entry.get("balance") or ""),
                    entry.get("status", ""), entry.get("classification", ""), entry.get("notes", ""),
                )
                for col, value in enumerate(values):
                    self.entries.setItem(index, col, QTableWidgetItem(value))
                self.entries.item(index, 0).setData(Qt.ItemDataRole.UserRole, entry["id"])
            self.sources.setRowCount(len(sources))
            for index, row in enumerate(sources):
                delivery = row["kind"] == "Delivery"
                values = (
                    row["kind"], row.get("date", ""), row["reference"],
                    f"{row['customer']} | {row['part_number']}" if delivery else row["description"],
                    str(row.get("remaining", "")), row["description"] if delivery else row["state"], "",
                )
                for col, value in enumerate(values):
                    self.sources.setItem(index, col, QTableWidgetItem(value))
                if not delivery:
                    source = (row["kind"], row["id"], row["hash"])
                    self.sources.item(index, 0).setData(Qt.ItemDataRole.UserRole, source)
        self._sync_selection()

    def _table_selection(self) -> None:
        def selected(view):
            rows = view.selectionModel().selectedRows()
            return rows[0].data(Qt.ItemDataRole.UserRole) if rows else None

        source = selected(self.sources)
        self._select_cards(selected(self.entries), source[:2] if source else None)

    def _select_cards(self, bank_id: str | None, source: CardKey | None) -> None:
        self.selected_bank_id, self.selected_source = bank_id, source
        if self.filter.text().strip():
            self._render_records()
        else:
            self._sync_selection()

    def _selected_entry(self) -> dict:
        if self.report is None:
            raise ValueError("Select an account and statement first.")
        if not self.selected_bank_id:
            raise ValueError("Select a bank transaction first.")
        return next(item for item in self.report["entries"] if item["id"] == self.selected_bank_id)

    def _selected_source(self):
        if self.selected_source is None:
            raise ValueError("Select an expense or invoice source first.")
        return self.sources.item(self._source_rows[self.selected_source], 0).data(Qt.ItemDataRole.UserRole)

    def _after_mutation(self, message: str) -> None:
        self._success_notice = message
        if self.finance_page.busy:
            self.refresh()
        else:
            self.finance_page.refresh()

    def _choose_statement(self, report: dict) -> dict | None:
        choices = report.get("statements", [report])
        choices = [item for item in choices if item.get("period")]
        if not choices:
            self.status.setText("No bank statement for this month yet. Use Bank Files to add the bank's CSV.")
            return None
        if len(choices) == 1:
            selected = choices[0]
        else:
            labels = [
                f"{item['period']['starts']} – {item['period']['ends']} | "
                f"{item['period'].get('opening') or 'Unknown'} → {item['period'].get('closing') or 'Unknown'}"
                for item in choices
            ]
            label, ok = QInputDialog.getItem(self, "Choose Statement", "Statement", labels, 0, False)
            if not ok:
                return None
            selected = choices[labels.index(label)]
        identity = selected["period"]["id"]
        index = self.period.findData(identity)
        if index >= 0:
            self.period.blockSignals(True)
            self.period.setCurrentIndex(index)
            self.period.blockSignals(False)
        return selected

    def show_warnings(self) -> None:
        if self.report is None:
            self.status.setText("Select an account and statement first.")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Reconciliation Warnings")
        dialog.resize(700, 420)
        layout = QVBoxLayout(dialog)
        details = QPlainTextEdit()
        details.setReadOnly(True)
        details.setPlainText("\n\n".join(self.report.get("warnings", [])) or "No warnings for this statement.")
        layout.addWidget(details)
        close = QPushButton("Close")
        close.clicked.connect(dialog.accept)
        layout.addWidget(close)
        dialog.exec()

    def link_selected(self) -> None:
        try:
            entry = self._selected_entry()
            kind, source_id, fingerprint = self._selected_source()
        except ValueError as error:
            self.status.setText(str(error))
            return
        if kind not in ("Expense", "Invoice"):
            self.status.setText("Select an expense or invoice source.")
            return
        if entry["status"] == "Changed source":
            self.status.setText(
                "A linked source changed. Use Transaction > Match Selected to review and reconfirm all allocations."
            )
            return
        include_fees = kind == "Expense" and bank_amount(entry["amount"]) > 0 and QMessageBox.question(
            self, "Include Fee Expenses?",
            "Include only documented fee expenses withheld from this deposit, not unrelated expenses?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes
        identity, token = entry["id"], entry["token"]

        def load():
            return (
                self.store.candidates(identity, include_fees=include_fees),
                self.store.allocated_amount(identity, token),
            )

        def loaded(result):
            candidates, allocated = result
            candidate = next(
                (item for item in candidates if item["source"] == kind and item["id"] == source_id), None,
            )
            if candidate is None:
                self.status.setText("This source has no available amount or cannot be matched to this bank entry.")
                return
            if candidate["hash"] != fingerprint:
                self.status.setText("This source changed since it was displayed. Refresh and review it again.")
                return
            existing = next(
                (item for item in entry["allocations"]
                 if (item["source"], item["source_id"]) == (kind, source_id)), None,
            )
            if existing and existing["source_hash"] != candidate["hash"]:
                self.status.setText(
                    "This source changed since the prior match. "
                    "Use Transaction > Match Selected to review and reconfirm it."
                )
                return
            current = bank_amount(existing["amount"]) if existing else Decimal("0")
            available = candidate["remaining"] - current
            if available <= 0:
                self.status.setText("This source has no remaining amount to add.")
                return
            offset = kind == "Expense" and (
                (bank_amount(entry["amount"]) > 0) == (candidate["total"] >= 0)
            )
            remaining = abs(bank_amount(entry["amount"])) - allocated
            if not offset and remaining <= 0:
                self.status.setText(
                    "The bank entry is already fully allocated. Review or change its existing matches first."
                )
                return
            suggested = available if offset else min(available, remaining)
            amount_text, ok = QInputDialog.getText(
                self, "Allocation Amount",
                f"{kind} {candidate['reference']}\nBank {entry['amount']}; source available {available}.\n"
                + ("Amount to subtract as an offset:" if offset else "Additional amount to link:"),
                text=str(suggested),
            )
            if not ok:
                return
            try:
                added = bank_amount(amount_text)
                if added <= 0 or added > available:
                    raise ValueError(
                        "The additional allocation must be positive and no greater than the available amount."
                    )
            except ValueError as error:
                self.status.setText(str(error))
                return
            allocations = [
                (item["source"], item["source_id"], item["amount"], item["source_hash"])
                for item in entry["allocations"] if (item["source"], item["source_id"]) != (kind, source_id)
            ]
            allocations.append((kind, source_id, str(current + added), candidate["hash"]))
            note = " This replaces the existing classification." if entry["classification"] != "Unresolved" else ""
            if QMessageBox.question(
                self, "Confirm Link",
                f"Bank: {entry['date']} | {entry['description']} | {entry['amount']}\n"
                f"{kind}: {candidate['reference']} | {candidate['description']}\n"
                f"{'Offset' if offset else 'Additional allocation'}: {added}.{note}\n"
                "Existing links are preserved. No invoice paid dates change. Confirm?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return

            def saved(_result):
                self._linked_bank_id = identity
                self._after_mutation("Source linked to the selected bank transaction.")

            self._run(lambda: self.store.match(identity, allocations, token), saved)

        self._run(load, loaded)

    def _show_detail(self, entry: dict) -> None:
        balance_label = (
            "Statement end-of-day balance" if entry["balance_kind"] == "daily"
            else "Bank balance after posting"
        )
        outside = {item["id"]: item for item in entry.get("outside_expense_links", [])}
        lines = [
            f"{entry['date']} | {entry['description']} | {entry['amount']}",
            f"{balance_label}: {entry.get('balance') or 'not supplied - verification pending'}; "
            f"{entry.get('notes', '')}; evidence {entry.get('evidence', '')}",
        ]
        for allocation in entry.get("allocations", []):
            item = outside.get(allocation["source_id"]) if allocation["source"] == "Expense" else None
            if item:
                lines.append(
                    f"Expense outside selected period: {item['date']} | {item['supplier']} | "
                    f"{item['reference']} | allocated {allocation['amount']} [{item['id']}]"
                )
            else:
                lines.append(f"{allocation['source']} {allocation['source_id']}: {allocation['amount']}")
        self.detail.setText("\n".join(lines))

    def _sync_selection(self) -> None:
        if self.selected_bank_id not in self._entry_rows:
            self.selected_bank_id = None
        if self.selected_source not in self._source_rows:
            self.selected_source = None
        self.board.set_selection(self.selected_bank_id, self.selected_source)
        for view, rows, key in (
            (self.entries, self._entry_rows, self.selected_bank_id),
            (self.sources, self._source_rows, self.selected_source),
        ):
            with QSignalBlocker(view):
                if key is None:
                    view.setCurrentCell(-1, -1)
                elif view.currentRow() != rows[key] or not view.selectedItems():
                    view.selectRow(rows[key])
        suggestions = {
            link.source: CONFIDENCE[link.state] for link in self.board.links
            if link.bank[1] == self.selected_bank_id and link.state in CONFIDENCE
        }
        for key, row in self._source_rows.items():
            self.sources.item(row, 6).setText(suggestions.get(key, ""))
        has_entry = self.selected_bank_id is not None
        has_source = self.selected_source is not None
        self.detail.setVisible(has_entry)
        if has_entry:
            self._show_detail(self._selected_entry())
        else:
            self.detail.clear()
        for action in (*self.transaction_menu.actions(), self.record_payment_action):
            action.setEnabled(self.client is not None and has_entry)
        self.link_button.setEnabled(self.client is not None and has_entry and has_source)
        self.open_source_button.setEnabled(self.client is not None and has_source)
        self.owner_paid_action.setEnabled(self.client is not None and has_source)

    def open_selected_source(self, *_args) -> None:
        try:
            kind, identity, _fingerprint = self._selected_source()
        except ValueError as error:
            self.status.setText(str(error))
            return
        if self.finance_page.open_source_callback:
            self.finance_page._open_source_record(kind, identity)
        else:
            QMessageBox.information(
                self, "Source Record",
                f"{kind} {identity}\nOpen Finance through the suite to navigate to source editors.",
            )

    def add_account(self) -> None:
        name, ok = QInputDialog.getText(self, "New Bank Account", "Name")
        if not ok or not name.strip():
            return
        kind, ok = QInputDialog.getItem(self, "Bank Account Type", "Type", ("Checking", "Credit Card"), 0, False)
        if not ok:
            return
        self._run(
            lambda: self.store.add_account(name, kind),
            lambda _result: self._after_mutation(f"Bank account added: {name.strip()}."),
        )

    def rename_account(self) -> None:
        if self.account.currentIndex() < 0:
            self.status.setText("Select a bank account first.")
            return
        selected = next(row for row in self.accounts if row["id"] == self.account.currentData())
        name, ok = QInputDialog.getText(self, "Rename Bank Account", "Name", text=selected["name"])
        if not ok:
            return
        expected = bank_digest(selected)
        self._run(
            lambda: self.store.rename_account(selected["id"], name, expected),
            lambda _result: self._after_mutation(f"Bank account renamed: {name.strip()}."),
        )

    def add_period(self) -> None:
        if not self.account.currentData():
            self.status.setText("Add or select a bank account first.")
            return
        values = _edit_fields(self, "Add Bank Statement", {
            "Start date": date(self.year.value(), self.month.currentIndex() + 1, 1).isoformat(),
            "End date": date(self.year.value(), self.month.currentIndex() + 1,
                             calendar.monthrange(self.year.value(), self.month.currentIndex() + 1)[1]).isoformat(),
            "Opening balance": "", "Closing balance": "", "Notes": "",
        })
        if values is None:
            return
        if not values[2].strip() or not values[3].strip():
            self.status.setText("Complete statements require verified opening and closing balances. "
                                "Use Bank Files for an in-progress statement.")
            return
        account_id = self.account.currentData()
        def save():
            return self.store.save_period(account_id, *values[:4], values[4])
        self._run(save, lambda _result: self._after_mutation("Bank statement period added."))

    def edit_period(self) -> None:
        identity = self.period.currentData()
        selected = next((row for row in self.periods if row["id"] == identity), None)
        if selected is None:
            self.status.setText("Select a saved statement period first.")
            return
        interim = not selected.get("opening") and not selected.get("closing")
        values = _edit_fields(self, "Edit Bank Statement", {
            "Start date": selected["starts"], "End date": selected["ends"],
            "Opening balance": selected.get("opening") or "",
            "Closing balance": selected.get("closing") or "", "Notes": selected.get("notes") or "",
        })
        if values is None:
            return
        if interim and (values[2].strip() or values[3].strip()):
            self.status.setText("An interim statement must keep both balances unknown. Upload the complete CSV/PDF "
                                "to verify balances.")
            return
        if not interim and (not values[2].strip() or not values[3].strip()):
            self.status.setText("Complete statements require verified opening and closing balances.")
            return
        account_id = selected["account_id"]
        expected = bank_digest(selected)
        self._run(
            lambda: self.store.save_period(
                account_id, *values[:4], values[4], identity=identity, expected=expected, interim=interim,
            ),
            lambda _result: self._after_mutation("Bank statement period updated."),
        )

    def match_selected(self) -> None:
        try:
            entry = self._selected_entry()
        except ValueError as error:
            self.status.setText(str(error))
            return
        identity, token = entry["id"], entry["token"]
        include_fees = QMessageBox.question(
            self, "Include Fee Expenses?", "Include documented fee expenses as deductions from a net deposit?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes if bank_amount(entry["amount"]) > 0 else False

        def candidates_loaded(rows):
            if not rows:
                self.status.setText("No available source records. Create missing records separately.")
                return
            labels = [f"{row['source']} | {row['date']} | {row['reference']} | "
                      f"remaining {row['remaining']} | {row['description']}" for row in rows]
            selected, ok = QInputDialog.getItem(self, "Select Source", "Candidate", labels, 0, False)
            if not ok:
                return
            candidate = rows[labels.index(selected)]
            current = next((item for item in entry["allocations"]
                            if item["source"] == candidate["source"] and item["source_id"] == candidate["id"]), None)
            if current and current["source_hash"] != candidate["hash"]:
                self.status.setText(
                    "This source changed since the prior match. Refresh and review it before confirming."
                )
                return
            amount_text, ok = QInputDialog.getText(
                self, "Allocation Amount", "Additional positive allocation amount",
                text=str(candidate["remaining"] if current is None else candidate["remaining"]),
            )
            if not ok:
                return
            try:
                added = bank_amount(amount_text)
                if added <= 0 or added > candidate["remaining"]:
                    raise ValueError("Allocation must be positive and no greater than the available amount.")
            except ValueError as error:
                self.status.setText(str(error))
                return
            allocations = [
                (item["source"], item["source_id"], item["amount"], item["source_hash"])
                for item in entry["allocations"]
                if not (item["source"] == candidate["source"] and item["source_id"] == candidate["id"])
            ]
            amount_value = added + (bank_amount(current["amount"]) if current else ZERO)
            allocations.append((candidate["source"], candidate["id"], str(amount_value), candidate["hash"]))
            if QMessageBox.question(
                self, "Confirm Match",
                "Existing links will be replaced only for this source; other allocations remain. "
                "No invoice paid dates change.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return
            self._run(
                lambda: self.store.match(identity, allocations, token),
                lambda _result: self._after_mutation("Bank transaction matches updated."),
            )

        self._run(lambda: self.store.candidates(identity, include_fees=include_fees), candidates_loaded)

    def classify_selected(self) -> None:
        try:
            entry = self._selected_entry()
        except ValueError as error:
            self.status.setText(str(error))
            return
        classification, ok = QInputDialog.getItem(
            self, "Classification", "Type", CLASSIFICATIONS,
            max(0, CLASSIFICATIONS.index(entry["classification"])), False,
        )
        if not ok:
            return
        notes, ok = QInputDialog.getText(self, "Classification Explanation", "Explanation / reason")
        if not ok:
            return
        evidence, ok = QInputDialog.getText(self, "Classification Evidence", "Evidence link (optional)")
        if not ok:
            return
        if QMessageBox.question(
            self, "Confirm Classification", "This clears existing source matches. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        identity, token = entry["id"], entry["token"]
        self._run(
            lambda: self.store.classify(identity, classification, notes, evidence, token),
            lambda _result: self._after_mutation("Bank transaction classification saved."),
        )

    def annotate_selected(self) -> None:
        try:
            entry = self._selected_entry()
        except ValueError as error:
            self.status.setText(str(error))
            return
        notes, ok = QInputDialog.getText(self, "Transaction Notes", "Notes", text=entry["notes"])
        if not ok:
            return
        evidence, ok = QInputDialog.getText(self, "Evidence Link", "Evidence link", text=entry["evidence"])
        if not ok:
            return
        self._run(
            lambda: self.store.annotate(entry["id"], notes, evidence, entry["token"]),
            lambda _result: self._after_mutation("Bank transaction notes and evidence saved."),
        )

    def attach_evidence(self) -> None:
        try:
            entry = self._selected_entry()
        except ValueError as error:
            self.status.setText(str(error))
            return
        path, _ = QFileDialog.getOpenFileName(self, "Select Bank Evidence")
        if not path:
            return
        client = self.client
        identity, token = entry["id"], entry["token"]

        def attach():
            root = RemoteFinanceStore(client).document_root()
            source = Path(path).expanduser().resolve()
            folder = ensure_folder(root, receipts_folder(entry["date"]))
            copied = copy_into_folder(source, folder, f"{entry['date']} - Bank evidence - {source.name}")
            link = make_link(copied.path, root)
            self.store.annotate(identity, entry["notes"], link, token)
            return link

        self._run(attach, lambda link: self._after_mutation(f"Evidence linked: {link}"))

    def create_expense(self) -> None:
        try:
            entry = self._selected_entry()
        except ValueError as error:
            self.status.setText(str(error))
            return
        if bank_amount(entry["amount"]) >= 0:
            self.status.setText("Select a bank debit to create an expense.")
            return
        self._run(
            lambda: (
                self.expenses.supplier_choices(),
                [row for row in self.expenses.references("categories", active_only=True)
                 if row["name"] not in ("TAX", "SHIPPING")],
            ),
            lambda result: self._create_expense_with_choices(entry, *result),
        )

    def _create_expense_with_choices(self, entry: dict, supplier_choices: list[dict], categories: list[dict]) -> None:
        supplier_names = [row["name"] for row in supplier_choices]
        if not supplier_names or not categories:
            self.status.setText("Create an active supplier/payee and expense category first.")
            return
        supplier, ok = QInputDialog.getItem(self, "New Expense", "Supplier / payee", supplier_names, 0, False)
        if not ok:
            return
        category, ok = QInputDialog.getItem(
            self, "New Expense", "Category", [row["name"] for row in categories], 0, False,
        )
        if not ok:
            return
        description, ok = QInputDialog.getText(
            self, "New Expense", "Description", text=entry["description"],
        )
        if not ok:
            return
        reference, ok = QInputDialog.getText(self, "New Expense", "Reference")
        if not ok:
            return
        notes, ok = QInputDialog.getText(
            self, "New Expense", "Notes",
            text="Bank posting date is not necessarily the purchase date.",
        )
        if not ok:
            return
        category_row = next(row for row in categories if row["name"] == category)
        supplier_id = next((row["id"] for row in supplier_choices if row["name"] == supplier), "")
        purchase = Purchase(
            supplier_id=supplier_id,
            expense_date=entry["date"], reference=reference,
            notes=f"{notes}\nCreated explicitly from bank transaction {entry['id']}.",
            receipt=entry.get("evidence", ""),
            lines=[ExpenseLine(
                category_id=category_row["id"], description=description,
                pricing_mode="Flat Amount", quantity=None, price=-bank_amount(entry["amount"]),
            )],
        )
        try:
            purchase.validate()
        except ValueError as error:
            self.status.setText(f"Expense creation failed: {error}")
            return

        def find_duplicates():
            matches = [item for item in self.expenses.all_purchases() if item.total == purchase.total]
            hashes = self.store.duplicate_expense_hashes([item.entity_id for item in matches]) if matches else {}
            return matches, hashes

        self._run(
            find_duplicates,
            lambda result: self._confirm_expense_creation(entry, purchase, supplier, category, result),
        )

    def _confirm_expense_creation(
        self, entry: dict, purchase: Purchase, supplier: str, category: str, duplicate_data,
    ) -> None:
        matches, duplicate_hashes = duplicate_data
        if matches and QMessageBox.question(
            self, "Possible Duplicate Expenses",
            "These expenses have the same total:\n"
            + "\n".join(
                f"{item.expense_date} {item.reference} {item.total} [{item.entity_id}]" for item in matches
            )
            + "\nConfirm this is a DIFFERENT purchase, not a second entry for any listed expense?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        if QMessageBox.question(
            self, "Confirm Expense Creation",
            f"{supplier} / {category}\n{purchase.expense_date}: {purchase.total}\n"
            f"{purchase.lines[0].description}\nGross amount, no invented tax/shipping split. Create and match?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        self._run(
            lambda: self.store.create_expense(
                entry["id"], purchase, entry["token"], duplicate_hashes, supplier_name=supplier,
            ),
            lambda _result: self._after_mutation("Expense created and matched to the bank transaction."),
        )

    def owner_paid(self) -> None:
        try:
            kind, identity, fingerprint = self._selected_source()
        except ValueError as error:
            self.status.setText(str(error))
            return
        if kind == "Delivery" or self.board_data is None:
            self.status.setText("Select an expense or invoice card first.")
            return
        cards = self.board_data["expenses" if kind == "Expense" else "invoices"]
        card = next((item for item in cards if item["id"] == identity), None)
        if card is None:
            self.status.setText("This source is no longer available. Refresh and try again.")
            return
        if kind == "Expense":
            if card["used"]:
                self.status.setText(
                    "This expense is matched to a bank payment. Remove that match first; "
                    "an owner-paid expense has no bank payment."
                )
                return
            message = (
                f"{card['date']} | {card['reference'] or '(no reference)'} | {card['total']}\n"
                f"{card['description']}\n\nMark this expense as paid from the owner's personal funds?\n\n"
                "It leaves the board and needs no bank match. Finance counts it on its expense date as an owner "
                "contribution. If the business repaid the owner, choose No and match the expense to that repayment. "
                "Paid from can be changed back in Expense Tracker."
            )
            action = lambda: self.store.mark_owner_paid(identity, fingerprint)
        else:
            if card["used"]:
                self.status.setText(
                    "This invoice is matched to a bank deposit. Remove that match first; "
                    "an owner-paid invoice has no bank deposit."
                )
                return
            if not card["paid_date"]:
                self.status.setText(
                    "This invoice has no paid date. Record its payment in Invoice Builder or Master Schedule first."
                )
                return
            message = (
                f"{card['reference']} | {card['description']} | {card['total']} | paid {card['paid_date']}\n\n"
                "Mark this invoice as paid into the owner's personal account?\n\n"
                "It leaves the board and needs no bank deposit. Finance counts it on its paid date as income "
                "received by the owner (an owner draw). Owner contributions are not changed. The payment method "
                "can be changed back in Invoice Builder."
            )
            action = lambda: self.store.mark_paid_to_owner(identity, fingerprint)
        if QMessageBox.question(
            self, "Owner Paid", message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes:
            self._run(
                action,
                lambda _result: self._after_mutation(
                    "Source marked paid from owner funds; no bank match is needed."
                ),
            )

    def record_payment(self, *, offer: bool = False) -> None:
        try:
            entry = self._selected_entry()
        except ValueError as error:
            self.status.setText(str(error))
            return
        identity = entry["id"]

        def previewed(eligible):
            if not eligible:
                if not offer:
                    self.status.setText("Only fully matched, previously unpaid invoices can receive a paid date.")
                return
            self._run(
                lambda: self.store.candidates(identity, include_fees=True),
                lambda candidates: self._confirm_invoice_payment(entry, candidates),
            )
        self._run(lambda: self.store.invoice_payment_eligible(identity), previewed)

    def _confirm_invoice_payment(self, entry: dict, candidates: list[dict]) -> None:
        by_source = {(item["source"], item["id"]): item for item in candidates}
        preview = [
            f"{item['source']} "
            f"{by_source.get((item['source'], item['source_id']), {}).get('reference', item['source_id'])}: "
            f"{item['amount']}"
            for item in entry["allocations"]
        ]
        if QMessageBox.question(
            self, "Explicit Invoice Payment",
            "This action DOES change invoice paid dates.\n"
            f"Bank date {entry['date']}; amount {entry['amount']}.\n"
            + "\n".join(preview)
            + "\nOnly fully matched, previously unpaid invoices are eligible. "
            "Partial payments stay reconciliation allocations only.\nRecord paid?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes:
            identity, token = entry["id"], entry["token"]
            self._run(
                lambda: self.store.record_invoice_payment(identity, token),
                lambda _result: self._after_mutation("Eligible invoice payment dates recorded."),
            )

    def review_statement(self) -> None:
        if self.report is None:
            self.status.setText("Select a statement first.")
            return
        item = self._choose_statement(self.report)
        if item is None:
            return
        if is_interim(item["period"]):
            self.status.setText(
                "Balance verification pending. Add the complete CSV and statement PDF in Bank Files first."
            )
            return
        if item.get("difference") is None:
            self.status.setText("Statement balance verification is pending; import the complete CSV/PDF first.")
            return
        if bank_amount(item["difference"]) != 0:
            self.status.setText("Statement balances differ; resolve the difference before review.")
            return
        period_id, fingerprint = item["period"]["id"], item["hash"]
        if QMessageBox.question(
            self, "Mark Statement Reviewed",
            "Reviewed is not locked and is not tax approval. Exceptions remain visible.\n"
            f"Whole statement: {item['period']['starts']} through {item['period']['ends']}.\n"
            + "\n".join(item.get("warnings", [])) + "\nMark reviewed?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes:
            self._run(
                lambda: self.store.review(period_id, fingerprint),
                lambda _result: self._after_mutation("Statement marked reviewed; it remains editable."),
            )

    def open_items(self) -> None:
        self._run(self.store.open_items, self._show_open_items)

    def _show_open_items(self, rows: list[dict]) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle("All Open Items")
        dialog.resize(850, 480)
        layout = QVBoxLayout(dialog)
        table = QTableWidget(len(rows), 5)
        table.setHorizontalHeaderLabels(("Account", "Date", "Amount", "Status", "Description"))
        for index, row in enumerate(rows):
            for column, value in enumerate((
                row.get("account_name", ""), row.get("date", ""), str(row.get("amount", "")),
                row.get("status", ""), row.get("description", ""),
            )):
                cell = QTableWidgetItem(value)
                if column == 0:
                    cell.setData(Qt.ItemDataRole.UserRole, row["id"])
                table.setItem(index, column, cell)
        layout.addWidget(table)

        def open_row(item):
            identity = table.item(item.row(), 0).data(Qt.ItemDataRole.UserRole)
            dialog.accept()
            self.open_transaction(identity)

        table.itemDoubleClicked.connect(open_row)
        close = QPushButton("Close")
        close.clicked.connect(dialog.accept)
        layout.addWidget(close)
        dialog.exec()

    def export_statement(self) -> None:
        self.export_current()

    def export_current(self) -> None:
        if self.store is None or not self.account.currentData():
            self.status.setText("Select a bank account before exporting.")
            return
        account_id, period_id = self.account.currentData(), self.period.currentData()
        year, month = self.year.value(), self.month.currentIndex() + 1
        self._run(
            lambda: self.store.load_board(period_id) if period_id else
            self.store.load_board(account_id=account_id, year=year, month=month),
            self._export_current_loaded,
        )

    def _export_current_loaded(self, data: dict) -> None:
        self._display_board(data)
        path = QFileDialog.getSaveFileName(
            self, "Export Statement Review", "bank-review.csv", "CSV files (*.csv)",
        )[0]
        if not path:
            return
        try:
            export_review(Path(path), self.report)
            self.status.setText(f"Statement review exported: {path}")
        except (OSError, ValueError) as error:
            self.status.setText(f"Statement Review Export Failed: {error}")

    def interactive_report(self) -> None:
        if self.store is None or not self.account.currentData():
            self.status.setText("Select an account first.")
            return
        account_id, period_id = self.account.currentData(), self.period.currentData()
        year, month = self.year.value(), self.month.currentIndex() + 1
        self._run(
            lambda: self.store.load_board(period_id) if period_id else
            self.store.load_board(account_id=account_id, year=year, month=month),
            self._interactive_report_loaded,
        )

    def _interactive_report_loaded(self, data: dict) -> None:
        self._display_board(data)
        statement = self._choose_statement(self.report)
        if statement is None:
            return
        if QMessageBox.question(
            self, "Interactive Reconciliation Report",
            "The report folder will contain financial details and copies of linked documents. "
            "Anyone with access to the folder can read them. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        folder = QFileDialog.getExistingDirectory(self, "Choose where to save the report folder")
        if not folder:
            return
        store, client, identity = self.store, self.client, statement["period"]["id"]
        self._run(
            lambda: self._create_interactive_report(store, client, identity, folder),
            self._interactive_report_created,
        )

    @staticmethod
    def _create_interactive_report(store, client, identity: str, folder: str) -> Path:
        from finance.reconciliation_html import create_reconciliation_report

        return create_reconciliation_report(
            identity, Path(folder), snapshot=store.reconciliation_snapshot,
            document_root=RemoteFinanceStore(client).document_root,
        )

    def _interactive_report_created(self, path: Path) -> None:
        self.status.setText(f"Reconciliation report created: {path.parent}")
        if QMessageBox.question(
            self, "Report Created", f"Report and supporting documents saved in:\n{path.parent}\n\nOpen now?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes:
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
                self.status.setText(f"Report created but could not be opened: {path}")

    def import_statement_pair(self) -> None:
        if not self.account.currentData():
            self.status.setText("Add/select an account first.")
            return
        import_type, ok = QInputDialog.getItem(
            self, "Bank File Import", "Import type",
            ("Complete CSV + statement PDF", "Interim posted CSV only"), 0, False,
        )
        if not ok:
            return
        csv_path, _ = QFileDialog.getOpenFileName(self, "Select Complete Bank CSV", filter="CSV (*.csv)")
        if not csv_path:
            return
        account_id = self.account.currentData()
        if import_type == "Interim posted CSV only":
            year, month = self.year.value(), self.month.currentIndex() + 1
            starts = date(year, month, 1).isoformat()
            ends = date(year, month, calendar.monthrange(year, month)[1]).isoformat()

            def preview_interim():
                return parse_interim_statement(Path(csv_path))

            def interim_ready(value):
                target = next((row for row in self.periods if row["starts"] == starts and row["ends"] == ends), None)
                if QMessageBox.question(
                    self, "Interim Statement Import",
                    f"Import {len(value.rows)} posted transactions for {starts} through {ends}? "
                    "Opening and closing balances remain unknown until the complete statement is uploaded.",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                ) != QMessageBox.StandardButton.Yes:
                    return

                def submit():
                    return self.store.import_with_files(
                        account_id, value, Path(csv_path),
                        period_id=target["id"] if target else None,
                        expected_period=bank_digest(target) if target else None,
                        create_period=None if target else (starts, ends, "", ""),
                        saved_name=f"{year}-{month:02d} interim",
                    )

                self._run(
                    submit, lambda count: self._after_mutation(
                        f"{count} interim transaction(s) imported; statement verification remains pending."
                    ),
                )

            self._run(preview_interim, interim_ready)
            return
        pdf_path, _ = QFileDialog.getOpenFileName(self, "Select Statement PDF", filter="PDF (*.pdf)")
        if not pdf_path:
            return

        def preview():
            return parse_statement_pair(Path(csv_path), Path(pdf_path))

        def parsed(value):
            evidence = value.evidence
            if evidence is None:
                self.status.setText("The selected PDF did not produce statement evidence.")
                return
            if QMessageBox.question(
                self, "Statement Import Preview",
                f"Statement {evidence.starts} through {evidence.ends}, opening {evidence.opening}, "
                f"closing {evidence.closing}; {len(value.rows)} posted transactions. "
                "The API host will verify and copy the original files. Import?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return
            target = next((row for row in self.periods
                           if row["starts"] == evidence.starts and row["ends"] == evidence.ends), None)
            def submit():
                return self.store.import_with_files(
                    account_id, value, Path(csv_path), pdf_path=Path(pdf_path),
                    period_id=target["id"] if target else None,
                    complete_interim=bool(target and not target.get("opening") and not target.get("closing")),
                    expected_period=bank_digest(target) if target else None,
                    create_period=None if target else (
                        evidence.starts, evidence.ends, evidence.opening, evidence.closing,
                    ),
                )
            self._run(
                submit,
                lambda count: self._after_mutation(f"{count} transaction(s) imported."),
            )

        self._run(preview, parsed)

    def attach_saved_import(self) -> None:
        if not self.period.currentData():
            self.status.setText("Select a saved statement period first.")
            return
        period_id = self.period.currentData()

        def load():
            return self.store.report(period_id)

        def choose(report):
            imports = report.get("imports", [])
            if not imports:
                self.status.setText("No saved import is available for this statement.")
                return
            labels = [f"{row.get('saved_name') or row.get('id')} | {row.get('row_count', '?')} rows"
                      for row in imports]
            label, ok = QInputDialog.getItem(self, "Attach Originals", "Saved import", labels, 0, False)
            if not ok:
                return
            selected = imports[labels.index(label)]
            kind, ok = QInputDialog.getItem(
                self, "Attach Originals", "File type to attach", ("CSV", "PDF"), 0, False,
            )
            if not ok:
                return
            path, _ = QFileDialog.getOpenFileName(
                self, f"Select original {kind}", filter="CSV (*.csv)" if kind == "CSV" else "PDF (*.pdf)",
            )
            if not path:
                return
            action = {"csv_path": Path(path)} if kind == "CSV" else {"pdf_path": Path(path)}
            self._run(
                lambda: self.store.attach_import_files(selected["id"], **action),
                lambda _result: self._after_mutation(
                    "Original attached. The API host verifies it against the saved source hash."
                ),
            )

        self._run(load, choose)

    def bank_rules(self) -> None:
        self._run(
            lambda: (
                self.store.bank_rules(),
                [
                    row for row in self.store.journal_accounts()
                    if row["active"] and not row["is_group"] and row["account_type"] in ("Income", "Expense")
                ],
            ),
            lambda result: self._edit_bank_rules(*result),
        )

    def _edit_bank_rules(self, rules: list[dict], accounts: list[dict]) -> None:
        options = ["Add new..."] + [
            f"{row['match_text']} → {row['account_name']} ({'active' if row['active'] else 'inactive'})"
            for row in rules
        ]
        selection, ok = QInputDialog.getItem(self, "Bank Rules", "Rule", options, 0, False)
        if not ok:
            return
        if selection == "Add new...":
            selected = None
            text = ""
            account_id = ""
            active = True
        else:
            selected = rules[options.index(selection) - 1]
            text, account_id, active = selected["match_text"], selected["account_id"], bool(selected["active"])
            operation, ok = QInputDialog.getItem(
                self, "Bank Rule Action", "Action", ("Edit / deactivate", "Delete"), 0, False,
            )
            if not ok:
                return
            if operation == "Delete":
                if QMessageBox.question(
                    self, "Delete Bank Rule", "Delete this unposted rule?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                ) == QMessageBox.StandardButton.Yes:
                    self._run(
                        lambda: self.store.delete_bank_rule(selected["id"], selected["token"]),
                        lambda _result: self.refresh(),
                    )
                return
        text, ok = QInputDialog.getText(
            self, "Bank Rule", "Description contains (at least 3 characters)", text=text,
        )
        if not ok or not text.strip():
            return
        labels = [f"{row['account_number']} - {row['name']} ({row['account_type']})" for row in accounts]
        selected_index = next((i for i, row in enumerate(accounts) if row["id"] == account_id), 0)
        label, ok = QInputDialog.getItem(self, "Bank Rule Posting Account", "Account", labels, selected_index, False)
        if not ok:
            return
        active_text, ok = QInputDialog.getItem(
            self, "Bank Rule State", "State", ("Active", "Inactive"),
            0 if active else 1, False,
        )
        if not ok:
            return
        target_account = accounts[labels.index(label)]["id"]
        self._run(
            lambda: self.store.save_bank_rule(
                selected["id"] if selected else None, text, target_account,
                active_text == "Active", selected["token"] if selected else None,
            ),
            lambda _result: (self.status.setText(
                "Bank rule saved. Rules suggest, but never post, matches."
            ), self.refresh()),
        )
    def payee_rules(self) -> None:
        self._run(
            lambda: (self.store.payee_rules(), self.store.payee_choices()),
            lambda result: self._edit_payee_rules(*result),
        )

    def _edit_payee_rules(self, rules: list[dict], choices_result) -> None:
        options = ["Add new..."] + [
            f"{row['match_text']} → {row['party_kind']} {row['party_name']} "
            f"({'active' if row['active'] else 'inactive'})" for row in rules
        ]
        selection, ok = QInputDialog.getItem(self, "Payee Hints", "Hint", options, 0, False)
        if not ok:
            return
        if selection == "Add new...":
            selected, text, party = None, "", ""
            party_kind, active = "Supplier", True
        else:
            selected = rules[options.index(selection) - 1]
            text, party = selected["match_text"], selected["party"]
            party_kind, active = selected["party_kind"], bool(selected["active"])
            operation, ok = QInputDialog.getItem(
                self, "Payee Hint Action", "Action", ("Edit / deactivate", "Delete"), 0, False,
            )
            if not ok:
                return
            if operation == "Delete":
                self._run(
                    lambda: self.store.delete_payee_rule(selected["id"], selected["token"]),
                    lambda _result: self.status.setText("Payee hint deleted."),
                )
                return
        text, ok = QInputDialog.getText(
            self, "Payee Hint", "Description contains (at least 3 characters)", text=text,
        )
        if not ok or not text.strip():
            return
        suppliers, customers = choices_result
        kind, ok = QInputDialog.getItem(
            self, "Payee Hint Type", "Type", ("Supplier", "Customer"),
            0 if party_kind == "Supplier" else 1, False,
        )
        if not ok:
            return
        choices = suppliers if kind == "Supplier" else [(name, name) for name in customers]
        labels = [name for _identity, name in choices]
        if not labels:
            self.status.setText(f"No {'suppliers' if kind == 'Supplier' else 'customers'} are available.")
            return
        party_index = next((i for i, (identity, name) in enumerate(choices)
                            if identity == party or name == party), 0)
        label, ok = QInputDialog.getItem(self, "Payee Hint Party", "Party", labels, party_index, False)
        if not ok:
            return
        state, ok = QInputDialog.getItem(
            self, "Payee Hint State", "State", ("Active", "Inactive"), 0 if active else 1, False,
        )
        if not ok:
            return
        identity = choices[labels.index(label)][0]
        self._run(
            lambda: self.store.save_payee_rule(
                selected["id"] if selected else None, text, kind, identity,
                state == "Active", selected["token"] if selected else None,
            ),
            lambda _result: (self.status.setText("Payee hint saved."), self.refresh()),
        )


def _ledger_cents(value: int) -> str:
    formatted = f"{Decimal(abs(value)) / 100:,.2f}"
    return f"${formatted}" if value >= 0 else f"-${formatted}"


def _parse_ledger_cents(value: str) -> int:
    if not value.strip():
        return 0
    try:
        amount = Decimal(value.strip().replace(",", "").replace("$", ""))
    except InvalidOperation as error:
        raise ValueError(f"Invalid journal amount: {value!r}.") from error
    if not amount.is_finite():
        raise ValueError("Journal amounts must be finite numbers.")
    if amount < 0:
        raise ValueError("Journal amounts must be non-negative.")
    if amount > Decimal("92233720368547758.07"):
        raise ValueError("Journal amounts must fit in the ledger's integer-cent storage.")
    cents = amount * 100
    if cents != cents.to_integral_value():
        raise ValueError("Journal amounts must be non-negative values with at most two decimals.")
    return int(cents)


def _account_label(row: dict) -> str:
    return f"{row['account_number']} - {row['name']}"


def _ledger_api(client: ApiClient | None, action):
    with api_context(client):
        return action()


def _fit_dialog(dialog: QDialog, width: int, height: int) -> None:
    area = dialog.screen().availableGeometry()
    dialog.resize(min(width, int(area.width() * .95)), min(height, int(area.height() * .9)))


def _bold(label: QLabel) -> QLabel:
    font = label.font()
    font.setBold(True)
    label.setFont(font)
    return label


def _fill_ledger_table(
    widget: QTableWidget, rows: list[list[str]], numeric: set[int] = frozenset(), stretch: int | None = None,
) -> None:
    header = widget.horizontalHeader()
    for column in range(widget.columnCount()):
        header.setSectionResizeMode(
            column, QHeaderView.ResizeMode.Stretch if stretch in (None, column)
            else QHeaderView.ResizeMode.ResizeToContents,
        )
    widget.setRowCount(len(rows))
    for row_index, values in enumerate(rows):
        for column, value in enumerate(values):
            cell = QTableWidgetItem(value)
            if column in numeric:
                cell.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            widget.setItem(row_index, column, cell)


class _LedgerDialog(QDialog):
    """Ledger dialog that runs one workspace API request at a time and stays open while it runs."""

    def __init__(self, parent: QWidget, client: ApiClient | None) -> None:
        super().__init__(parent)
        self.client = client
        self.request: Request | None = None

    @property
    def busy(self) -> bool:
        return self.request is not None and self.request.running

    def _run(self, action, finished, failed) -> None:
        if self.busy:
            return
        client = self.client
        self.setEnabled(False)

        def done(result):
            self.setEnabled(True)
            finished(result)

        def error(problem):
            self.setEnabled(True)
            failed(problem)

        self.request = Request(self, lambda: _ledger_api(client, action), done, error)

    def reject(self) -> None:
        if not self.busy:
            super().reject()


class ManualJournalDialog(_LedgerDialog):
    """One balanced manual journal entry; blank line rows are skipped like the Tk dialog."""

    def __init__(self, parent: QWidget, client: ApiClient | None, store, accounts: list[dict]) -> None:
        super().__init__(parent, client)
        self.store = store
        self.accounts = accounts
        self.entry_id: str | None = None
        self.line_rows: list[tuple[QComboBox, QLineEdit, QLineEdit, QLineEdit]] = []
        self.setWindowTitle("Create Manual Journal Entry")
        _fit_dialog(self, 860, 420)
        layout = QVBoxLayout(self)
        fields = QGridLayout()
        self.entry_date = QLineEdit(date.today().isoformat())
        self.entry_date.setMaximumWidth(130)
        self.memo = QLineEdit()
        fields.addWidget(QLabel("Date"), 0, 0)
        fields.addWidget(self.entry_date, 0, 1)
        fields.addWidget(QLabel("Memo"), 0, 2)
        fields.addWidget(self.memo, 0, 3)
        fields.setColumnStretch(3, 1)
        layout.addLayout(fields)
        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        self.lines_grid = QGridLayout()
        for column, heading in enumerate(("Account", "Debit", "Credit", "Description")):
            self.lines_grid.addWidget(QLabel(heading), 0, column)
        self.lines_grid.setColumnStretch(0, 2)
        self.lines_grid.setColumnStretch(3, 3)
        body_layout.addLayout(self.lines_grid)
        body_layout.addStretch(1)
        self.lines_area = _scroll_tab(body)
        layout.addWidget(self.lines_area, 1)
        self.status = hint("Blank line rows are skipped. Debits and credits must balance.")
        layout.addWidget(self.status)
        self.add_button = QPushButton("Add Line")
        self.cancel_button = QPushButton("Cancel")
        self.post_button = QPushButton("Post Entry")
        self.post_button.setObjectName("primaryAction")
        footer = QHBoxLayout()
        footer.addWidget(self.add_button)
        footer.addStretch(1)
        footer.addWidget(self.cancel_button)
        footer.addWidget(self.post_button)
        layout.addLayout(footer)
        self.add_button.clicked.connect(self.add_line)
        self.cancel_button.clicked.connect(self.reject)
        self.post_button.clicked.connect(self.post)
        self.add_line()
        self.add_line()

    def add_line(self) -> None:
        row = len(self.line_rows) + 1
        account = QComboBox()
        account.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        account.setMinimumContentsLength(20)
        account.addItem("", None)
        for item in self.accounts:
            account.addItem(_account_label(item), item["id"])
        debit, credit, description = QLineEdit(), QLineEdit(), QLineEdit()
        for editor in (debit, credit):
            editor.setMaximumWidth(140)
        for column, (widget, name) in enumerate((
            (account, "account"), (debit, "debit"), (credit, "credit"), (description, "description"),
        )):
            widget.setAccessibleName(f"Line {row} {name}")
            self.lines_grid.addWidget(widget, row, column)
        self.line_rows.append((account, debit, credit, description))

    def journal_lines(self) -> list[JournalLine]:
        lines = []
        for account, debit, credit, description in self.line_rows:
            debit_cents = _parse_ledger_cents(debit.text())
            credit_cents = _parse_ledger_cents(credit.text())
            account_id = account.currentData()
            if account_id is None and not debit_cents and not credit_cents and not description.text().strip():
                continue
            if account_id is None:
                raise ValueError("Choose an account for each journal line.")
            lines.append(JournalLine(
                account_id, debit_cents=debit_cents, credit_cents=credit_cents,
                description=description.text().strip(),
            ))
        return lines

    def post(self) -> None:
        entry_date = self.entry_date.text().strip()
        try:
            try:
                valid = date.fromisoformat(entry_date).isoformat() == entry_date
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("Journal date must be a valid ISO date (YYYY-MM-DD).")
            lines = self.journal_lines()
        except ValueError as error:
            self.status.setText(f"Manual Journal Failed: {error}")
            return
        memo, store = self.memo.text(), self.store
        self._run(
            lambda: store.post(entry_date, memo, lines), self._posted,
            lambda error: self.status.setText(f"Manual Journal Failed: {error}"),
        )

    def _posted(self, entry_id: str) -> None:
        self.entry_id = entry_id
        self.accept()


class CashPostingDialog(_LedgerDialog):
    """Reviewed cash-basis posting preview; only the displayed snapshot can be posted."""

    def __init__(
        self, parent: QWidget, client: ApiClient | None, store, preview: PostingPreview, start: str, end: str,
    ) -> None:
        super().__init__(parent, client)
        self.store = store
        self.preview = preview
        self.start, self.end = start, end
        self.posted: PostingPreview | None = None
        self.setWindowTitle("Review Cash-Basis Postings")
        _fit_dialog(self, 1000, 640)
        layout = QVBoxLayout(self)
        summary = QLabel(
            f"{len(preview.candidates)} verified posting candidate(s); "
            f"{len(preview.issues)} item(s) need review; "
            f"{preview.already_posted} unchanged entry/entries already posted."
        )
        summary.setWordWrap(True)
        layout.addWidget(summary)
        self.tabs = QTabWidget()
        self.candidates = table(["Date", "Source", "Description", "Amount"])
        self.issues = table(["Date", "Source", "Review item"])
        self.tabs.addTab(self.candidates, f"Postable ({len(preview.candidates)})")
        self.tabs.addTab(self.issues, f"Needs Review ({len(preview.issues)})")
        layout.addWidget(self.tabs, 1)
        self.sorted_candidates = sorted(
            preview.candidates, key=lambda posting: (posting.entry_date, posting.origin_kind, posting.origin_id),
        )
        _fill_ledger_table(self.candidates, [[
            item.entry_date, item.origin_kind, item.memo,
            _ledger_cents(sum(line.debit_cents for line in item.lines)),
        ] for item in self.sorted_candidates], {3}, 2)
        _fill_ledger_table(self.issues, [[
            item.entry_date, f"{item.source_kind} {item.source_id}", item.message,
        ] for item in sorted(preview.issues, key=lambda item: (item.entry_date, item.source_kind, item.source_id))],
            stretch=2)
        self.status = hint("Double-click a postable entry to review its journal lines.")
        layout.addWidget(self.status)
        self.close_button = QPushButton("Close")
        self.post_button = QPushButton("Post Verified Entries")
        self.post_button.setObjectName("primaryAction")
        self.post_button.setEnabled(bool(preview.candidates))
        footer = QHBoxLayout()
        footer.addStretch(1)
        footer.addWidget(self.close_button)
        footer.addWidget(self.post_button)
        layout.addLayout(footer)
        self.close_button.clicked.connect(self.reject)
        self.post_button.clicked.connect(self.post)
        self.candidates.cellDoubleClicked.connect(self.show_candidate)

    def candidate_details(self, row: int) -> str:
        return "\n".join(
            f"{line.description or line.account_id}: "
            f"Debit {_ledger_cents(line.debit_cents)} / Credit {_ledger_cents(line.credit_cents)}"
            for line in self.sorted_candidates[row].lines
        )

    def show_candidate(self, row: int, _column: int = 0) -> None:
        if 0 <= row < len(self.sorted_candidates):
            QMessageBox.information(self, "Posting Details", self.candidate_details(row))

    def post(self) -> None:
        if not self.preview.candidates or QMessageBox.question(
            self, "Post Verified Cash Events",
            f"Post {len(self.preview.candidates)} balanced cash-basis entries from {self.start} through {self.end}?\n\n"
            "Receipts with unverified sources post to a separate clearing account. Review items remain unposted.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        store, start, end, signature = self.store, self.start, self.end, self.preview.signature()
        self._run(
            lambda: store.post_cash_postings(start, end, expected_signature=signature), self._posted,
            lambda error: self.status.setText(f"Cash Posting Failed: {error}"),
        )

    def _posted(self, result: PostingPreview) -> None:
        self.posted = result
        self.accept()


class PeriodCloseDialogQt(_LedgerDialog):
    """Month-end readiness, close and administrator-only reopen with audit history."""

    def __init__(self, parent: QWidget, client: ApiClient | None, store, *, actor: str, can_reopen: bool) -> None:
        super().__init__(parent, client)
        self.store = store
        self.actor = actor.strip() or getuser()
        self.can_reopen = can_reopen
        self.readiness: dict | None = None
        self._notice = ""
        self.setWindowTitle("Accounting Period Close")
        _fit_dialog(self, 760, 520)
        today = date.today()
        default = date(today.year - 1, 12, 1) if today.month == 1 else date(today.year, today.month - 1, 1)
        self.month = QComboBox()
        self.month.addItems(MONTHS)
        self.month.setCurrentIndex(default.month - 1)
        self.year = QSpinBox()
        self.year.setRange(1, 9999)
        self.year.setValue(default.year)
        self.check_button = QPushButton("Check Readiness")
        self.close_button = QPushButton("Close Period")
        self.reopen_button = QPushButton("Reopen Period...")
        self.close_button.setEnabled(False)
        self.reopen_button.setEnabled(False)
        layout = QVBoxLayout(self)
        layout.addWidget(flow_row(
            labelled(QLabel("Month"), self.month), labelled(QLabel("Year"), self.year),
            self.check_button, self.close_button, self.reopen_button,
        ))
        self.status = QLabel("Check a completed month before closing it.")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        layout.addWidget(self.details, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.check_button.clicked.connect(self.refresh)
        self.close_button.clicked.connect(self.close_period)
        self.reopen_button.clicked.connect(self.reopen_period)
        self.month.currentIndexChanged.connect(self._selection_changed)
        self.year.valueChanged.connect(self._selection_changed)
        self.refresh()

    def _selection_changed(self, *_args) -> None:
        # Close and reopen act on the month that was checked, never on an unchecked selection.
        self.readiness = None
        self.close_button.setEnabled(False)
        self.reopen_button.setEnabled(False)
        self.status.setText("Check readiness for the selected month.")

    def refresh(self, *_args) -> None:
        year, month, store = self.year.value(), self.month.currentIndex() + 1, self.store
        self._run(lambda: store.period_close_readiness(year, month), self._loaded, self._load_failed)

    def _take_notice(self, text: str) -> str:
        notice, self._notice = self._notice, ""
        return f"{notice}\n{text}" if notice else text

    def _load_failed(self, error: Exception) -> None:
        self.readiness = None
        self.close_button.setEnabled(False)
        self.reopen_button.setEnabled(False)
        self.status.setText(self._take_notice("Unable to check period readiness."))
        self.details.setPlainText(str(error))

    def _loaded(self, readiness: dict) -> None:
        self.readiness = readiness
        period = readiness["starts"][:7]
        closed = readiness["closed"]
        if closed:
            status = f"{period} is CLOSED since {closed['closed_at']} by {closed['closed_by']}."
            lines = ["This month is locked. Reopening requires administrator permission and a reason."]
        elif readiness["ready"]:
            status = f"{period} is ready to close."
            lines = [
                "Readiness checks passed:", "- Complete verified bank-statement coverage",
                "- Current statement reviews with zero balance differences",
                "- No open reconciliation exceptions",
                "- No pending cash-basis postings or posting review items",
            ]
        else:
            status = f"{period} is not ready to close."
            lines = ["Resolve these items before closing:", *[f"- {item}" for item in readiness["blockers"]]]
        self.close_button.setEnabled(not closed and bool(readiness["ready"]))
        self.reopen_button.setEnabled(bool(closed) and self.can_reopen)
        if readiness["events"]:
            lines.extend(["", "Audit history:"])
            lines.extend(
                f"{event['recorded_at']} - {event['action']} by {event['actor']}"
                + (f": {event['reason']}" if event["reason"] else "")
                for event in readiness["events"]
            )
        self.status.setText(self._take_notice(status))
        self.details.setPlainText("\n".join(lines))

    def _after_change(self, notice: str) -> None:
        self._notice = notice
        self.refresh()

    def close_period(self) -> None:
        readiness = self.readiness
        if not readiness or not readiness["ready"] or readiness["closed"]:
            self.refresh()
            return
        starts = readiness["starts"]
        if QMessageBox.question(
            self, "Close Accounting Period",
            f"Close {starts[:7]}? New postings and reconciliation changes dated in this month will be blocked.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        year, month = int(starts[:4]), int(starts[5:7])
        store, actor, snapshot = self.store, self.actor, readiness["snapshot_hash"]
        self._run(
            lambda: store.close_period(year, month, actor, expected_snapshot=snapshot),
            lambda _result: self._after_change(""),
            lambda error: self._after_change(f"Period Close Failed: {error}"),
        )

    def reopen_period(self) -> None:
        readiness = self.readiness
        if not self.can_reopen or not readiness or not readiness["closed"]:
            self.refresh()
            return
        reason, ok = QInputDialog.getText(self, "Reopen Accounting Period", "Reason for reopening this period:")
        if not ok:
            return
        if QMessageBox.question(
            self, "Confirm Reopen",
            f"Reopen {readiness['starts'][:7]}? This will allow changes to its accounting records.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        store, actor, starts = self.store, self.actor, readiness["starts"]
        token = period_lock_token(readiness["closed"])
        self._run(
            lambda: store.reopen_period(starts, actor, reason, token),
            lambda _result: self._after_change(""),
            lambda error: self._after_change(f"Period Reopen Failed: {error}"),
        )


class _AddOpeningAccountDialog(_LedgerDialog):
    def __init__(self, parent: QWidget, client: ApiClient | None, store) -> None:
        super().__init__(parent, client)
        self.store = store
        self.added: tuple[str, list[dict]] | None = None
        self.setWindowTitle("Add Opening Balance Account")
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.name = QLineEdit()
        self.name.setMaxLength(80)
        self.name.setMinimumWidth(260)
        self.kind = QComboBox()
        self.kind.addItems(("Asset", "Liability"))
        form.addRow("Account name", self.name)
        form.addRow("Type", self.kind)
        layout.addLayout(form)
        self.status = hint()
        layout.addWidget(self.status)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.add_button = buttons.addButton("Add", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.accepted.connect(self.add)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def add(self) -> None:
        name, kind, store = self.name.text(), self.kind.currentText(), self.store
        self._run(
            lambda: (store.add_opening_balance_account(name, kind), store.opening_balance_accounts()),
            self._added, lambda error: self.status.setText(f"Add Account Failed: {error}"),
        )

    def _added(self, result: tuple[str, list[dict]]) -> None:
        self.added = result
        self.accept()


class OpeningBalancesDialogQt(_LedgerDialog):
    """Preview, then explicitly authorize, the one-time verified opening balances."""

    def __init__(
        self, parent: QWidget, client: ApiClient | None, store, *, actor: str,
        accounts: list[dict], confirmed: list[dict],
    ) -> None:
        super().__init__(parent, client)
        self.store = store
        self.accounts = accounts
        self.confirmed = confirmed
        self.preview: OpeningBalancePreview | None = None
        self.posted = False
        self.entry_id: str | None = None
        self.amounts: dict[str, QLineEdit] = {}
        self.setWindowTitle("Verified Opening Balances")
        _fit_dialog(self, 920, 620)
        layout = QVBoxLayout(self)
        layout.addWidget(_bold(QLabel(f"Enter verified balances as of {OPENING_DATE}.")))
        layout.addWidget(hint(
            "Enter positive normal balances only. Leave unknown amounts blank; enter 0.00 only when records "
            "confirm the account was zero. The balancing amount goes to Opening balance equity and is shown "
            "in the preview."
        ))
        self.add_account_button = QPushButton("Add Account...")
        layout.addWidget(flow_row(self.add_account_button))
        self.account_table = table(["Account", "Type", "Normal Balance", "Opening Balance"])
        layout.addWidget(self.account_table, 1)
        self.preview_table = table(["Account", "Entered Balance", "Debit", "Credit", "State"])
        layout.addWidget(self.preview_table, 1)
        self.summary = hint("Preview balances before confirming.")
        layout.addWidget(self.summary)
        self.actor = QLineEdit(actor)
        self.actor.setMinimumWidth(200)
        self.authorized = ToggleSwitch("I am authorized and verified these amounts against source records.")
        layout.addWidget(flow_row(
            labelled(QLabel("Confirmed by (owner/accountant):"), self.actor), self.authorized,
        ))
        self.close_button = QPushButton("Close")
        self.preview_button = QPushButton("Preview")
        self.confirm_button = QPushButton("Confirm && Post Opening Entry")
        self.confirm_button.setObjectName("primaryAction")
        self.confirm_button.setEnabled(False)
        footer = QHBoxLayout()
        footer.addWidget(self.close_button)
        footer.addStretch(1)
        footer.addWidget(self.preview_button)
        footer.addWidget(self.confirm_button)
        layout.addLayout(footer)
        self.close_button.clicked.connect(self.reject)
        self.preview_button.clicked.connect(self.preview_balances)
        self.confirm_button.clicked.connect(self.confirm)
        self.add_account_button.clicked.connect(self.add_account)
        self.actor.textChanged.connect(self._update_confirm_state)
        self.authorized.toggled.connect(self._update_confirm_state)
        self._build_rows({})
        if confirmed:
            self._show_confirmed()

    def _build_rows(self, values: dict[str, str]) -> None:
        self.amounts = {}
        _fill_ledger_table(self.account_table, [
            [_account_label(row), row["account_type"], row["normal_balance"], ""] for row in self.accounts
        ], stretch=0)
        for index, row in enumerate(self.accounts):
            editor = QLineEdit(values.get(row["id"], ""))
            editor.setAccessibleName(f"Opening balance: {_account_label(row)}")
            editor.textChanged.connect(self._invalidate_preview)
            self.account_table.setCellWidget(index, 3, editor)
            self.amounts[row["id"]] = editor

    def _show_confirmed(self) -> None:
        values = {row["account_id"]: row for row in self.confirmed}
        unknown, rows = [], []
        for account in self.accounts:
            record = values.get(account["id"])
            if record:
                self.amounts[account["id"]].setText(_ledger_cents(record["balance_cents"]))
                rows.append([_account_label(account), _ledger_cents(record["balance_cents"]), "", "", "Confirmed"])
            else:
                unknown.append(account["name"])
                rows.append([_account_label(account), "Unknown", "", "", "Unknown - not entered"])
        for control in (
            *self.amounts.values(), self.actor, self.authorized, self.add_account_button, self.preview_button,
        ):
            control.setEnabled(False)
        self.authorized.setChecked(False)
        _fill_ledger_table(self.preview_table, rows, {1, 2, 3}, 0)
        self.summary.setText(
            f"Opening balances were confirmed by {self.confirmed[0]['confirmed_by']} on "
            f"{self.confirmed[0]['confirmed_at'][:10]}."
            + (" Still unknown: " + ", ".join(unknown) + "." if unknown else "")
            + " Corrections require a reversing or adjusting journal."
        )
        self.confirm_button.setText("Already Confirmed")
        self.confirm_button.setEnabled(False)

    def add_account(self) -> None:
        dialog = _AddOpeningAccountDialog(self, self.client, self.store)
        dialog.exec()
        added = dialog.added
        dialog.deleteLater()
        if added is None:
            return
        values = {identity: editor.text() for identity, editor in self.amounts.items()}
        self.accounts = added[1]
        self._invalidate_preview()
        self._build_rows(values)
        self.summary.setText("Account added. Preview balances again before confirming.")

    def balances(self) -> dict[str, int]:
        return {
            identity: _parse_ledger_cents(editor.text())
            for identity, editor in self.amounts.items() if editor.text().strip()
        }

    def preview_balances(self) -> None:
        try:
            balances = self.balances()
        except ValueError as error:
            self.summary.setText(f"Opening Balance Preview Failed: {error}")
            return
        store = self.store
        self._run(
            lambda: store.preview_opening_balances(balances), lambda preview: self._previewed(preview, balances),
            lambda error: self.summary.setText(f"Opening Balance Preview Failed: {error}"),
        )

    def _previewed(self, preview: OpeningBalancePreview, balances: dict[str, int]) -> None:
        entered = {row["id"]: row for row in preview.rows}
        posted_lines = {line.account_id: line for line in preview.lines}
        rows = []
        for account in self.accounts:
            line, row = posted_lines.get(account["id"]), entered.get(account["id"])
            if row is None:
                values = ["Unknown", "", "", "Not entered"]
            elif row["balance_cents"] == 0:
                values = ["$0.00", "", "", "Verified zero"]
            else:
                values = [
                    _ledger_cents(row["balance_cents"]),
                    _ledger_cents(line.debit_cents) if line and line.debit_cents else "",
                    _ledger_cents(line.credit_cents) if line and line.credit_cents else "",
                    "Opening journal line",
                ]
            rows.append([_account_label(account), *values])
        known = {account["id"] for account in self.accounts}
        rows.extend([
            "Opening balance equity", "Balancing amount",
            _ledger_cents(line.debit_cents) if line.debit_cents else "",
            _ledger_cents(line.credit_cents) if line.credit_cents else "",
            "Equity offset",
        ] for line in preview.lines if line.account_id not in known)
        _fill_ledger_table(self.preview_table, rows, {1, 2, 3}, 0)
        self.summary.setText(
            f"Debits {_ledger_cents(preview.debits_cents)}  |  Credits {_ledger_cents(preview.credits_cents)}  |  "
            f"{len(balances)} account(s) entered for review; nothing is saved until you confirm. "
            "Unentered balances remain unknown."
        )
        self.confirm_button.setText(
            "Confirm Balances (No Entry)" if not preview.lines else "Confirm && Post Opening Entry"
        )
        self.preview = preview
        self._update_confirm_state()

    def _invalidate_preview(self, *_args) -> None:
        if self.preview is None:
            return
        self.preview = None
        self.confirm_button.setEnabled(False)
        self.summary.setText("Balances changed; preview them again before confirming.")

    def _update_confirm_state(self, *_args) -> None:
        self.confirm_button.setEnabled(
            not self.confirmed and self.preview is not None and bool(self.actor.text().strip())
            and self.authorized.isChecked()
        )

    def confirm(self) -> None:
        preview = self.preview
        if preview is None or not self.authorized.isChecked():
            return
        entry_text = (
            "A balanced opening journal entry will be posted." if preview.lines
            else "All entered amounts are zero; confirmations will be recorded without a journal entry."
        )
        if QMessageBox.question(
            self, "Confirm Opening Balances",
            f"Confirm the balances as of {OPENING_DATE}?\n\n{entry_text}\n\n"
            "Unknown accounts will remain unrecorded and will not be treated as zero.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        balances, actor, store = self.balances(), self.actor.text(), self.store
        self._run(
            lambda: store.confirm_opening_balances(balances, actor, preview.signature), self._confirmed,
            self._confirm_failed,
        )

    def _confirmed(self, entry_id: str | None) -> None:
        self.posted = True
        self.entry_id = entry_id
        self.accept()

    def _confirm_failed(self, error: Exception) -> None:
        self._invalidate_preview()
        self.summary.setText(f"Opening Balance Confirmation Failed: {error}")


class FinanceLedgerPage(QWidget):
    """Cash-basis ledger reports, journals, verified openings and month-end close (Tk LedgerPage parity)."""

    REPORTS = ("Trial Balance", "Profit & Loss", "Balance Sheet", "Cash Flow", "Accounts Payable", "General Ledger")
    CASH_FLOW_ACTIVITIES = (
        "Operating Activities", "Investing Activities", "Financing Activities", "Unclassified Cash Activity",
    )
    AGING = (
        "Current", "1-30 days", "31-60 days", "61-90 days", "Over 90 days", "No due date",
        "Payment match needs review",
    )
    ACCOUNT_HEADERS = ("Account #", "Account", "Type", "Debits", "Credits", "Balance")

    def __init__(self, client: ApiClient | None, finance_page: FinancePage) -> None:
        super().__init__()
        self.client = client
        self.finance_page = finance_page
        self.store = RemoteFinanceStore(client) if client is not None else None
        self.request: Request | None = None
        self.account_rows: list[dict] = []
        self.headers: tuple[str, ...] = ()
        self.rows: list[list[str]] = []
        self.report_title = ""
        self.summary_text = ""
        self._report_name = ""
        self._selected_entry: str | None = None
        layout = QVBoxLayout(self)
        self.database = hint(
            "Database: ERP API" if client is not None else "Connect to a workspace to load the ledger."
        )
        self.report = QComboBox()
        self.report.addItems(self.REPORTS)
        self.account = QComboBox()
        self.account.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.account.setMinimumContentsLength(24)
        self.start = QLineEdit(OPENING_DATE)
        self.end = QLineEdit(date.today().isoformat())
        for editor in (self.start, self.end):
            editor.setMaximumWidth(120)
        self.refresh_button = QPushButton("Refresh")
        layout.addWidget(flow_row(
            self.database, labelled(QLabel("Report"), self.report), labelled(QLabel("Account"), self.account),
            labelled(QLabel("From"), self.start), labelled(QLabel("Through"), self.end), self.refresh_button,
        ))
        self.postings_button = QPushButton("Preview Cash Postings...")
        self.journal_button = QPushButton("Manual Journal...")
        self.period_button = QPushButton("Period Close...")
        self.opening_button = QPushButton("Opening Balances...")
        self.reverse_button = QPushButton("Reverse Selected Entry...")
        self.export_button = QPushButton("Export PDF...")
        layout.addWidget(flow_row(
            self.postings_button, self.journal_button, self.period_button,
            self.opening_button, self.reverse_button, self.export_button,
        ))
        self.note = hint(
            "Cash-basis source postings. Unverified receipts use a clearing account; "
            "unmatched items remain in review. This is not tax approval."
        )
        layout.addWidget(self.note)
        self.summary = _bold(QLabel())
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.table = table([])
        layout.addWidget(self.table, 1)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.report.currentIndexChanged.connect(self._report_changed)
        self.account.currentIndexChanged.connect(self.refresh)
        self.start.returnPressed.connect(self.refresh)
        self.end.returnPressed.connect(self.refresh)
        self.refresh_button.clicked.connect(self.refresh)
        self.postings_button.clicked.connect(self.preview_postings)
        self.journal_button.clicked.connect(self.manual_journal)
        self.period_button.clicked.connect(self.period_close)
        self.opening_button.clicked.connect(self.opening_balances)
        self.reverse_button.clicked.connect(self.reverse_selected)
        self.export_button.clicked.connect(self.export_pdf)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        for control in (
            self.report, self.start, self.end, self.refresh_button, self.postings_button,
            self.journal_button, self.period_button, self.opening_button, self.export_button,
        ):
            control.setEnabled(client is not None)
        self.account.setEnabled(False)
        self.reverse_button.setEnabled(False)

    @property
    def busy(self) -> bool:
        return self.request is not None and self.request.running

    def _run(self, action, finished, failed=None) -> None:
        if self.client is None or self.busy:
            return
        client = self.client
        self.setEnabled(False)

        def done(result):
            self.setEnabled(True)
            finished(result)

        def error(problem):
            self.setEnabled(True)
            if failed is None:
                self.status.setText(str(problem))
            else:
                failed(problem)

        self.request = Request(self, lambda: _ledger_api(client, action), done, error)

    @staticmethod
    def _date_range(start: str, end: str) -> tuple[str, str]:
        try:
            first, last = date.fromisoformat(start.strip()), date.fromisoformat(end.strip())
        except ValueError as error:
            raise ValueError("Choose dates in YYYY-MM-DD format.") from error
        if first.isoformat() != start.strip() or last.isoformat() != end.strip():
            raise ValueError("Choose dates in YYYY-MM-DD format.")
        if first > last:
            raise ValueError("Choose a valid date range in YYYY-MM-DD format.")
        return first.isoformat(), last.isoformat()

    def _report_changed(self, *_args) -> None:
        self.account.setEnabled(self.client is not None and self.report.currentText() == "General Ledger")
        self.refresh()

    def refresh(self, *_args) -> None:
        self._refresh()

    def _refresh(self, then: Callable[[], None] | None = None) -> None:
        if self.store is None or self.busy:
            return
        try:
            start, end = self._date_range(self.start.text(), self.end.text())
        except ValueError as error:
            self._report_failed(error)
            return
        name, selected, store = self.report.currentText(), self.account.currentData(), self.store

        def load():
            with store.reports() as reports:
                context = reports.report_accounts()
                account_id = ""
                if name == "General Ledger":
                    identities = [row["id"] for row in context["accounts"]]
                    account_id = selected if selected in identities else next(iter(identities), "")
                    if not account_id:
                        raise ValueError("Choose an account for the General Ledger report.")
                return context, account_id, reports.report(name, start, end, account_id)

        self._run(load, lambda result: self._loaded(result, name, start, end, then), self._report_failed)

    def _report_failed(self, error: Exception) -> None:
        self.headers, self.rows, self.report_title, self.summary_text, self._report_name = (), [], "", "", ""
        self.summary.clear()
        self.table.setRowCount(0)
        self.table.setColumnCount(0)
        self.status.setText(f"Ledger Report Failed: {error}")
        self._selection_changed()

    def _loaded(self, result, name: str, start: str, end: str, then: Callable[[], None] | None) -> None:
        context, account_id, raw_rows = result
        keep = account_id or self.account.currentData()
        self.account_rows = context["accounts"]
        with QSignalBlocker(self.account):
            self.account.clear()
            for row in self.account_rows:
                self.account.addItem(_account_label(row), row["id"])
            self.account.setCurrentIndex(max(self.account.findData(keep), 0))
        unknown = context.get("unknown_openings", [])
        opening = (
            "Opening balances are unverified for " + ", ".join(unknown)
            + ". Ledger reports omit those unknown starting amounts, so balances are incomplete. "
            if unknown else "Opening balances were confirmed for all active Asset and Liability accounts. "
        )
        self.note.setText(
            "Cash-basis source postings. Unverified receipts use a clearing account; "
            f"unmatched or stale items remain in review. {opening}This is not tax approval."
        )
        self.report_title, self.headers, self.rows, self.summary_text = self._format_report(
            name, start, end, raw_rows,
        )
        self._report_name = name
        self.summary.setText(self.summary_text)
        self.table.clearSelection()
        self.table.setColumnCount(len(self.headers))
        self.table.setHorizontalHeaderLabels(self.headers)
        numeric = {2} if name == "Cash Flow" else {4, 5, 6} if name == "Accounts Payable" else {3, 4, 5}
        stretch = 0 if name == "Accounts Payable" else 2 if name == "General Ledger" else 1
        _fill_ledger_table(self.table, self.rows, numeric, stretch)
        self.status.setText(f"{len(raw_rows)} report row(s).")
        self._selection_changed()
        if then is not None:
            then()

    def _format_report(
        self, name: str, start: str, end: str, rows: list[dict],
    ) -> tuple[str, tuple[str, ...], list[list[str]], str]:
        if name in ("Trial Balance", "Profit & Loss", "Balance Sheet"):
            table_rows = [[
                str(row["account_number"]), row["name"], row["account_type"], _ledger_cents(row["debits_cents"]),
                _ledger_cents(row["credits_cents"]), _ledger_cents(row["balance_cents"]),
            ] for row in rows]

            def total(kind: str) -> int:
                return sum(row["balance_cents"] for row in rows if row["account_type"] == kind)

            if name == "Trial Balance":
                return f"Trial Balance through {end}", self.ACCOUNT_HEADERS, table_rows, (
                    f"Debits {_ledger_cents(sum(row['debits_cents'] for row in rows))}  |  "
                    f"Credits {_ledger_cents(sum(row['credits_cents'] for row in rows))}"
                )
            if name == "Profit & Loss":
                income, expenses = total("Income"), total("Expense")
                return f"Cash-Basis Profit & Loss: {start} through {end}", self.ACCOUNT_HEADERS, table_rows, (
                    f"Income {_ledger_cents(income)}  |  Expenses {_ledger_cents(expenses)}  |  "
                    f"Net {_ledger_cents(income - expenses)}"
                )
            return f"Balance Sheet through {end}", self.ACCOUNT_HEADERS, table_rows, (
                f"Assets {_ledger_cents(total('Asset'))}  |  Liabilities {_ledger_cents(total('Liability'))}  |  "
                f"Equity {_ledger_cents(total('Equity'))}"
            )
        if name == "Cash Flow":
            totals: dict[str, int] = {}
            for row in rows:
                totals[row["activity"]] = totals.get(row["activity"], 0) + row["amount_cents"]
            summary = "  |  ".join(
                f"{activity.removesuffix(' Activities').removesuffix(' Cash Activity')} "
                f"{_ledger_cents(totals.get(activity, 0))}"
                for activity in self.CASH_FLOW_ACTIVITIES
            ) + f"  |  Net change {_ledger_cents(sum(totals.values()))}"
            return f"Cash Flow: {start} through {end}", ("Activity", "Account", "Net Cash Flow"), [
                [row["activity"], row["account"], _ledger_cents(row["amount_cents"])] for row in rows
            ], summary
        if name == "Accounts Payable":
            aging: dict[str, int] = {}
            for row in rows:
                aging[row["aging"]] = aging.get(row["aging"], 0) + int(row["balance"] * 100)
            summary = f"Open balance {_ledger_cents(sum(aging.values()))}  |  " + "  |  ".join(
                f"{bucket} {_ledger_cents(aging.get(bucket, 0))}" for bucket in self.AGING
            )
            return f"Accounts Payable Aging as of {end}", (
                "Supplier", "Bill Ref", "Bill Date", "Due Date", "Total", "Paid", "Balance", "Aging",
            ), [[
                row["supplier"], row["reference"], row["bill_date"], row["due_date"] or "No due date",
                _ledger_cents(int(row["total"] * 100)), _ledger_cents(int(row["paid"] * 100)),
                _ledger_cents(int(row["balance"] * 100)), row["aging"],
            ] for row in rows], summary
        ending = rows[-1]["running_balance_cents"] if rows else 0
        return f"General Ledger: {self.account.currentText()}, {start} through {end}", (
            "Date", "Entry ID", "Memo / Detail", "Debit", "Credit", "Running Balance",
        ), [[
            row["entry_date"], row["entry_id"], row["description"] or row["memo"],
            _ledger_cents(row["debit_cents"]), _ledger_cents(row["credit_cents"]),
            _ledger_cents(row["running_balance_cents"]),
        ] for row in rows], f"Ending balance for selected period: {_ledger_cents(ending)}"

    def _selection_changed(self) -> None:
        row = self.table.currentRow() if self.table.selectedItems() else -1
        self._selected_entry = (
            self.rows[row][1] if self._report_name == "General Ledger" and 0 <= row < len(self.rows) else None
        )
        self.reverse_button.setEnabled(bool(self._selected_entry) and self.client is not None)

    def _changed(self, message: str) -> None:
        self._refresh(then=lambda: self.status.setText(message))

    def preview_postings(self) -> None:
        try:
            start, end = self._date_range(self.start.text(), self.end.text())
        except ValueError as error:
            self.status.setText(f"Cash Posting Preview Failed: {error}")
            return
        store = self.store
        self._run(
            lambda: store.preview_cash_postings(start, end),
            lambda preview: self._show_preview(preview, start, end),
            lambda error: self.status.setText(f"Cash Posting Preview Failed: {error}"),
        )

    def _show_preview(self, preview: PostingPreview, start: str, end: str) -> None:
        dialog = CashPostingDialog(self, self.client, self.store, preview, start, end)
        dialog.exec()
        result = dialog.posted
        dialog.deleteLater()
        if result is not None:
            self._changed(
                f"Posted {result.posted_count} entries. {len(result.issues)} item(s) still need review."
            )

    def manual_journal(self) -> None:
        store = self.store
        self._run(
            lambda: [row for row in store.accounts() if row["active"] and not row["is_group"]],
            self._open_journal, lambda error: self.status.setText(f"Manual Journal Failed: {error}"),
        )

    def _open_journal(self, accounts: list[dict]) -> None:
        dialog = ManualJournalDialog(self, self.client, self.store, accounts)
        dialog.exec()
        entry_id = dialog.entry_id
        dialog.deleteLater()
        if entry_id:
            self._changed(f"Posted journal entry {entry_id}.")

    def reverse_selected(self) -> None:
        row = self.table.currentRow()
        if not self._selected_entry or not 0 <= row < len(self.rows):
            self.status.setText("Select a posted ledger line first.")
            return
        entry_id = self._selected_entry
        memo, ok = QInputDialog.getText(
            self, "Reverse Journal Entry", "Reason for reversal:", text=f"Reverse {self.rows[row][2]}",
        )
        if not ok:
            return
        today = date.today().isoformat()
        if QMessageBox.question(
            self, "Confirm Reversal", f"Create a reversing entry dated {today} for {entry_id}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        store = self.store
        self._run(
            lambda: store.reverse(entry_id, today, memo),
            lambda reversal_id: self._changed(f"Posted reversing entry {reversal_id}."),
            lambda error: self.status.setText(f"Journal Reversal Failed: {error}"),
        )

    def period_close(self) -> None:
        if self.store is None or self.busy:
            return
        dialog = PeriodCloseDialogQt(
            self, self.client, self.store, actor=self.finance_page.period_actor,
            can_reopen=self.finance_page.can_reopen_periods,
        )
        dialog.exec()
        dialog.deleteLater()

    def opening_balances(self) -> None:
        store = self.store
        self._run(
            lambda: (store.opening_balance_accounts(), store.confirmed_opening_balances()),
            self._open_opening_balances, lambda error: self.status.setText(f"Opening Balances Failed: {error}"),
        )

    def _open_opening_balances(self, loaded: tuple[list[dict], list[dict]]) -> None:
        accounts, confirmed = loaded
        dialog = OpeningBalancesDialogQt(
            self, self.client, self.store, actor=self.finance_page.period_actor,
            accounts=accounts, confirmed=confirmed,
        )
        dialog.exec()
        posted, entry_id = dialog.posted, dialog.entry_id
        dialog.deleteLater()
        if posted:
            self._changed("Balances were recorded. " + (
                f"Journal entry {entry_id} was posted." if entry_id
                else "All confirmed amounts were zero; no entry was needed."
            ))

    def export_pdf(self) -> None:
        if self.store is None:
            self.status.setText("Connect to a workspace before exporting the ledger.")
        elif self.busy:
            self.status.setText("Wait for the current ledger request to finish, then export again.")
        else:
            # Like Tk, export what the ledger holds now rather than an earlier on-screen snapshot.
            self._refresh(then=self._save_pdf)

    def _save_pdf(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "Export Ledger Report as PDF", str(Path.home() / f"ledger-{date.today().isoformat()}.pdf"),
            "PDF files (*.pdf)",
        )
        if not path:
            return
        try:
            export_ledger_pdf(Path(path), self.report_title, self.headers, self.rows, self.summary_text)
            self.status.setText(f"Ledger report exported: {path}")
        except (OSError, ValueError) as error:
            self.status.setText(f"Ledger PDF Export Failed: {error}")
