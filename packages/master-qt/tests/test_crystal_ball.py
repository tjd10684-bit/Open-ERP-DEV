import json
import os
import threading
import time
from datetime import date

import fitz
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QLineEdit, QMessageBox

from crystal_ball import stock_label
from crystal_ball.persistence import CrystalBallStore
from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from erp_api.client import ApiClient
from erp_api.local import LocalApiServer
from master_front_end.access import ADMIN_PERMISSION, FULL_ACCESS, Access
from master_qt import cpi, crystal_ball, crystal_ball_pricing
from master_qt.connection import WorkspaceSession
from master_qt.crystal_ball import CUSTOMER_COMPARISON, FORECASTING, PRICING, RANKINGS, CrystalBallPage
from master_qt.generated_files import GeneratedFilesDialog
from master_qt.requests import Request
from master_qt.shell import MasterQtShell
from master_qt.toggle_switch import ToggleSwitch
from part_builder.operation_rates import OperationRate, OperationRates
from part_builder.part_model import OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database, desktop_api, document_store, inflation
from qms_common.company_profile import CompanyProfile

YEAR = date.today().year


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "shop.sqlite3"))
    for name, code in (("Acme", "AC"), ("Example", "EX")):
        CustomerStore.save(Customer(name=name, customer_code=code))
    OperationRates().save(60, [OperationRate("Mill", 2)])
    build = PartBuild(
        customer="Example", part_number="P-1", revision="A",
        operation_lines=[OperationLine(op_type="Mill", description="Mill the profile", total_minutes=5)],
    )
    PartBuildStore.save(build)
    order = PurchaseOrder(po_number="PO-1", customer="Example")
    order.add_line_item("P-1", "A", 5, f"{YEAR - 1}-03-01", build.entity_id, unit_price=10)
    order.add_line_item("P-1", "A", 9, f"{YEAR}-06-01", build.entity_id, unit_price=12)
    PurchaseOrderStore.save(order)
    other = PurchaseOrder(po_number="PO-2", customer="Acme")
    other.add_line_item("BRKT", "B", 20, f"{YEAR}-02-01", unit_price=2.5)
    other.add_line_item("BRKT", "B", 30, f"{YEAR - 2}-05-01", unit_price=2.5)
    PurchaseOrderStore.save(other)
    CrystalBallStore.set_stock("Example", "P-1", "A", 2, date(YEAR, 1, 15))


def wait_for(app, condition):
    deadline = time.monotonic() + 10
    while not condition():
        app.processEvents()
        if time.monotonic() > deadline:
            pytest.fail("Crystal Ball request did not finish")
        time.sleep(0.01)
    app.processEvents()


def open_page(app, server) -> CrystalBallPage:
    page = CrystalBallPage(ApiClient(server.base_url, server.token))
    wait_for(app, lambda: page.loaded and not page.busy)
    return page


def select(page: CrystalBallPage, part_number: str) -> None:
    for index in range(page.table.topLevelItemCount()):
        item = page.table.topLevelItem(index)
        if item.text(1) == part_number:
            page.table.setCurrentItem(item)
            return
    pytest.fail(f"{part_number} is not listed")


def test_projections_load_filter_totals_and_update_stock(app, shop, monkeypatch):
    with LocalApiServer() as server:
        page = open_page(app, server)
        try:
            assert sorted(page.table.topLevelItem(i).text(1) for i in range(2)) == ["BRKT", "P-1"]
            current = next(i for i in range(page.table.columnCount())
                           if page.table.headerItem().text(i) == f"{YEAR} YTD")
            assert page.totals.topLevelItem(0).text(current) == "29"

            page.search.setText("brkt")
            wait_for(app, lambda: page.table.topLevelItemCount() == 1)
            assert page.totals.topLevelItem(0).text(current) == "20"
            page.search.clear()
            wait_for(app, lambda: page.table.topLevelItemCount() == 2)

            select(page, "P-1")
            monkeypatch.setattr(page, "ask", lambda *_args: {"Stock": "1,234"})
            page.update_stock()
            wait_for(app, lambda: "Stock: 1,234 (counted" in page.detail_info.text())
            assert page.selected_part().part_number == "P-1"
        finally:
            page.close()


def test_stock_label_context_menu_saves_selected_snapshot_with_workspace_settings(app, shop, tmp_path, monkeypatch):
    downloads = tmp_path / "Downloads"
    monkeypatch.setattr(stock_label, "downloads_folder", lambda: downloads)
    dialogs = []
    monkeypatch.setattr(GeneratedFilesDialog, "show", lambda dialog: dialogs.append(dialog))
    errors = []
    monkeypatch.setattr(QMessageBox, "critical", lambda _parent, title, text: errors.append((title, text)))
    menus = []
    started, release = threading.Event(), threading.Event()
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        client.save_company_profile(CompanyProfile(packing_label_mode="Color", report_color="#D71920"))
        page = open_page(app, server)
        page.resize(1000, 700)
        page.show()
        try:
            page.table.clearSelection()
            assert not page.part_menu().actions()[0].isEnabled()
            select(page, "BRKT")
            page.year_box.setCurrentText(str(YEAR + 1))
            item = next(page.table.topLevelItem(i) for i in range(page.table.topLevelItemCount())
                        if page.table.topLevelItem(i).text(1) == "P-1")
            page.table.scrollToItem(item)
            app.processEvents()
            build_menu = page.part_menu

            class MenuCapture:
                def exec(self, _position):
                    menus.append(build_menu())

            monkeypatch.setattr(page, "part_menu", MenuCapture)
            page._show_part_menu(page.table.visualItemRect(item).center())
            assert page.selected_part().part_number == "P-1"
            action = menus[-1].actions()[0]
            assert action.text() == "Print Stock Label..." and action.isEnabled()

            load_settings = page.store.load_stock_label_settings

            def wait_for_settings():
                started.set()
                if not release.wait(10):
                    raise TimeoutError("Test did not release stock-label generation.")
                return load_settings()

            monkeypatch.setattr(page.store, "load_stock_label_settings", wait_for_settings)
            action.trigger()
            wait_for(app, started.is_set)
            select(page, "BRKT")
            page.year_box.setCurrentText(str(YEAR))
            release.set()
            wait_for(app, lambda: not page.busy)
            assert not errors

            folder = downloads / "Open ERP - Stock Labels"
            png = folder / f"Stock Label P-1-A {YEAR + 1} - Example.png"
            pdf = png.with_suffix(".pdf")
            assert png.is_file() and pdf.is_file()
            assert len(list(folder.iterdir())) == 2
            with fitz.open(pdf) as document:
                sheet = document[0]
                assert sheet.rect.width == pytest.approx(stock_label.LABEL_WIDTH, abs=0.01)
                assert sheet.rect.height == pytest.approx(stock_label.LABEL_HEIGHT, abs=0.01)
                spans = [span for block in sheet.get_text("dict")["blocks"]
                         for line in block.get("lines", []) for span in line["spans"]]
                assert [span["text"] for span in spans] == ["P-1-A", f"{YEAR + 1} AVG", "5"]
                assert spans[0]["color"] == 0xD71920
            assert len(dialogs) == 1
            assert dialogs[0].folder == folder
            text = "\n".join(label.text() for label in dialogs[0].findChildren(QLabel))
            assert "Temporary stock label; no ERP copy is kept." in text
            assert f"{YEAR + 1} AVG 5" in text and "Actual Size / 100%" in text
        finally:
            release.set()
            page.close()


def test_stock_label_missing_selection_and_failures_are_reported(app, shop, tmp_path, monkeypatch):
    monkeypatch.setattr(stock_label, "downloads_folder", lambda: tmp_path / "Downloads")
    dialogs, errors = [], []
    monkeypatch.setattr(GeneratedFilesDialog, "show", lambda dialog: dialogs.append(dialog))
    monkeypatch.setattr(QMessageBox, "critical", lambda _parent, title, text: errors.append((title, text)))
    no_workspace = CrystalBallPage()
    try:
        assert not no_workspace.part_menu().actions()[0].isEnabled()
        no_workspace.print_stock_label()
    finally:
        no_workspace.close()
    with LocalApiServer() as server:
        page = open_page(app, server)
        try:
            page.table.clearSelection()
            page.print_stock_label()
            assert not page.busy and not errors
            select(page, "P-1")
            load_settings = page.store.load_stock_label_settings

            def unavailable():
                raise OSError("Workspace settings unavailable")

            monkeypatch.setattr(page.store, "load_stock_label_settings", unavailable)
            page.part_menu().actions()[0].trigger()
            wait_for(app, lambda: not page.busy)
            assert errors and "Workspace settings unavailable" in errors[0][1]
            assert not dialogs and not (tmp_path / "Downloads").exists()

            def save_failed(*_args, **_kwargs):
                raise OSError("Downloads not writable")

            monkeypatch.setattr(page.store, "load_stock_label_settings", load_settings)
            monkeypatch.setattr(crystal_ball, "save_stock_label", save_failed)
            page.part_menu().actions()[0].trigger()
            wait_for(app, lambda: not page.busy)
            assert "Downloads not writable" in errors[-1][1]
            assert not dialogs
        finally:
            page.close()


def test_revision_change_respects_prior_year_history(app, shop, monkeypatch):
    CrystalBallStore.set_history("Example", "P-1", "A", YEAR - 1, 12, 120)
    CrystalBallStore.set_stock("Example", "P-1", "B", 6, date(YEAR, 1, 15))
    warnings = []
    switches = {}

    def rename(dialog):
        for switch in dialog.findChildren(ToggleSwitch):
            switches[switch.text()] = switch.isEnabled()
            switch.setChecked(switch.isEnabled())
        target, typed = dialog.findChildren(QLineEdit)
        target.setText("C")
        typed.setText("P-1")
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QDialog, "exec", rename)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "warning", lambda _, title, message: warnings.append(message))
    with LocalApiServer() as server:
        page = open_page(app, server)
        try:
            select(page, "P-1")
            page.combine_revisions()
            wait_for(app, lambda: not page.busy)
            assert switches == {"Rev A": False, "Rev B": True}
            assert not warnings
            assert {usage.revision for usage in page.store.revision_usage("Example", "P-1")} == {"A", "C"}
        finally:
            page.close()


def test_rankings_forecast_and_customer_comparison(app, shop):
    with LocalApiServer() as server:
        page = open_page(app, server)
        try:
            page.tabs.setCurrentIndex(RANKINGS)
            app.processEvents()
            assert page.rank_table.topLevelItemCount() == 2
            assert page.rank_table.topLevelItem(0).text(4) == "BRKT"
            assert "BRKT" in page.trend.title.text()

            page.tabs.setCurrentIndex(FORECASTING)
            app.processEvents()
            assert page.forecast_summary.text().startswith(f"{YEAR} Demand Outlook | Recorded 29")

            page.forecast_view.setCurrentText(CUSTOMER_COMPARISON)
            app.processEvents()
            comparison = page.comparison
            assert len(comparison.visible_selected()) == 2
            assert comparison.totals.topLevelItemCount() == 2
            comparison.customers.setFocus()
            comparison.customers.setCurrentItem(comparison.customers.topLevelItem(0))
            QTest.keyClick(comparison.customers, Qt.Key.Key_Space)
            assert comparison.customers.topLevelItem(0).checkState(0) == Qt.CheckState.Unchecked
            assert comparison.totals.topLevelItemCount() == 1

            comparison.view.setCurrentText("Multi-Year Trend")
            app.processEvents()
            assert comparison.trend_controls.isVisibleTo(comparison)
            assert comparison.summary.text().startswith(f"Annual trend {YEAR - 5}-{YEAR - 1} | 1 customers")
            assert comparison.totals.topLevelItemCount() == 1
        finally:
            page.close()


def test_pricing_loads_in_background_and_prices_a_proposal(app, shop):
    with LocalApiServer() as server:
        page = open_page(app, server)
        try:
            select(page, "P-1")
            page.tabs.setCurrentIndex(PRICING)
            pricing = page.pricing
            wait_for(app, lambda: pricing.loaded is not None)
            assert pricing.title.text() == f"Example - P-1 REV A - {YEAR} PRICING ANALYSIS"
            assert pricing.quantity_label.text().startswith("Total: 9\nPOs: 1")
            assert pricing.order_tree.topLevelItemCount() == 1
            assert pricing.cost_label.text() == "Total build cost: $10.00"
            assert pricing.cost_tree.topLevelItem(pricing.cost_tree.topLevelItemCount() - 1).text(2) == (
                "Total build cost")
            assert pricing.proposed.isEnabled()
            pricing.proposed.setText("20")
            assert pricing.proposed_margin.text() == "Margin: 50.00%"
            assert pricing.proposed_profit.text() == "Profit per part: $10.00"

            select(page, "BRKT")
            app.processEvents()
            assert pricing.loaded is None and pricing.proposed.text() == ""
            wait_for(app, lambda: not pricing.request.running)
            assert pricing.title.text() == f"Acme - BRKT REV B - {YEAR} PRICING ANALYSIS"
        finally:
            page.close()


def test_pricing_saves_snapshot_pair_and_preserves_history(app, shop, tmp_path, monkeypatch):
    root = document_store.setup_document_root(tmp_path / "Documents")
    monkeypatch.setattr(inflation, "CPI_ANNUAL", inflation.CPI_ANNUAL.copy())
    monkeypatch.setattr(inflation, "_refresh_state", None)
    dialogs, errors = [], []
    monkeypatch.setattr(GeneratedFilesDialog, "show", lambda dialog: dialogs.append(dialog))
    monkeypatch.setattr(QMessageBox, "critical", lambda _parent, title, text: errors.append((title, text)))
    started, release = threading.Event(), threading.Event()
    with LocalApiServer() as server:
        page = open_page(app, server)
        try:
            page.client.save_cpi({YEAR - 1: 321.5}, "Admin")
            select(page, "P-1")
            page.tabs.setCurrentIndex(PRICING)
            pricing = page.pricing
            wait_for(app, lambda: pricing.loaded is not None)
            build_id = pricing.analysis.build_id
            before_build = page.client.part_build(build_id).to_dict()
            pricing.dollars.button(1).click()
            assert pricing.analysis.base_year == YEAR - 1
            pricing.proposed.setText("19.75")
            assert pricing.save_button.isEnabled()

            prepare_folder = pricing.store.prepare_pricing_folder
            write_pair = crystal_ball_pricing.save_analysis

            def prepare(build):
                assert desktop_api.current() is page.client
                started.set()
                if not release.wait(10):
                    raise TimeoutError("Test did not release pricing generation.")
                return prepare_folder(build)

            def save(snapshot, **kwargs):
                assert desktop_api.current() is page.client
                return write_pair(snapshot, **kwargs)

            monkeypatch.setattr(pricing.store, "prepare_pricing_folder", prepare)
            monkeypatch.setattr(crystal_ball_pricing, "save_analysis", save)
            pricing.save_button.click()
            wait_for(app, started.is_set)
            assert not pricing.save_button.isEnabled()
            pricing.proposed.setText("21")
            pricing.save()
            select(page, "BRKT")
            wait_for(app, lambda: not pricing.request.running)
            release.set()
            wait_for(app, lambda: not pricing.save_request.running)
            assert not errors

            pdfs = list(root.rglob("*.pdf"))
            sidecars = list(root.rglob("*.json"))
            assert len(pdfs) == len(sidecars) == 1
            pdf, sidecar = pdfs[0], sidecars[0]
            assert pdf.parent.name == "PRICING ANALYSIS" and pdf.with_suffix(".json") == sidecar
            payload = json.loads(sidecar.read_text())
            assert (payload["customer"], payload["part_number"], payload["revision"]) == ("Example", "P-1", "A")
            assert payload["year"] == YEAR and payload["base_year"] == YEAR - 1
            assert payload["proposed"] == "19.75" and payload["build_id"] == build_id
            with fitz.open(pdf) as document:
                text = "\n".join(sheet.get_text() for sheet in document)
            assert "P-1 REV A" in text and "$19.75" in text
            assert len(dialogs) == 1 and dialogs[0].folder == pdf.parent
            assert "No prices or build processes were changed." in "\n".join(
                label.text() for label in dialogs[0].findChildren(QLabel)
            )
            assert page.client.part_build(build_id).to_dict() == before_build
            first = (pdf.read_bytes(), sidecar.read_bytes())

            select(page, "P-1")
            wait_for(app, lambda: pricing.loaded is not None and pricing.analysis.build_id == build_id)
            pricing.proposed.setText("19.75")
            pricing.save_button.click()
            wait_for(app, lambda: not pricing.save_request.running)
            assert not errors and len(dialogs) == 2
            assert len(list(root.rglob("*.pdf"))) == len(list(root.rglob("*.json"))) == 2
            assert (pdf.read_bytes(), sidecar.read_bytes()) == first
            assert any(path.stem.endswith("-02") for path in root.rglob("*.pdf"))
        finally:
            release.set()
            page.close()


def test_pricing_save_validates_input_and_reports_failures(app, shop, tmp_path, monkeypatch):
    errors, dialogs = [], []
    monkeypatch.setattr(QMessageBox, "critical", lambda _parent, title, text: errors.append((title, text)))
    monkeypatch.setattr(GeneratedFilesDialog, "show", lambda dialog: dialogs.append(dialog))
    with LocalApiServer() as server:
        page = open_page(app, server)
        try:
            select(page, "P-1")
            page.tabs.setCurrentIndex(PRICING)
            pricing = page.pricing
            wait_for(app, lambda: pricing.loaded is not None)
            assert pricing.save_button.isEnabled()
            pricing.proposed.setText("0")
            assert not pricing.save_button.isEnabled()
            pricing.save()
            assert pricing.save_request is None and "greater than zero" in pricing.notice.text()
            pricing.proposed.clear()
            assert pricing.save_button.isEnabled()

            pricing.save_button.click()
            wait_for(app, lambda: not pricing.save_request.running)
            assert errors and not dialogs and pricing.save_button.isEnabled()
            assert "document folder" in errors[-1][1].lower()

            document_store.setup_document_root(tmp_path / "Documents")

            def fail_write(*_args, **_kwargs):
                raise OSError("Report disk full")

            monkeypatch.setattr(crystal_ball_pricing, "save_analysis", fail_write)
            pricing.save_button.click()
            wait_for(app, lambda: not pricing.save_request.running)
            assert "Report disk full" in errors[-1][1]
            assert not dialogs and pricing.save_button.isEnabled()

            select(page, "BRKT")
            wait_for(app, lambda: not pricing.request.running)
            assert pricing.analysis.build_id is None and not pricing.save_button.isEnabled()
        finally:
            page.close()


def test_crystal_ball_opens_in_shell_and_fits_minimum_width(app, shop, tmp_path):
    with LocalApiServer() as server:
        session = WorkspaceSession(ApiClient(server.base_url, server.token), FULL_ACCESS, "Test API",
                                   local_server=server)
        window = MasterQtShell(
            session=session, settings=QSettings(str(tmp_path / "layout.ini"), QSettings.Format.IniFormat),
        )
        window.resize(1000, 600)
        window.show()
        try:
            assert window.open_module("crystal_ball")
            page = window.stack.currentWidget()
            assert isinstance(page, CrystalBallPage)
            wait_for(app, lambda: page.loaded and not page.busy)
            for index in range(page.tabs.count()):
                page.tabs.setCurrentIndex(index)
                app.processEvents()
                assert page.horizontalScrollBar().maximum() == 0
                assert page.widget().height() >= page.widget().minimumSizeHint().height()
            menu = window.module_menus["crystal_ball"]
            assert [(action.text(), action.isEnabled()) for action in menu.actions()] == [
                ("Combine / Set Revision...", True), ("Update CPI Data...", True),
            ]
        finally:
            window.close()


def test_cpi_menu_permissions_manual_update_and_failure(app, shop, monkeypatch):
    monkeypatch.setattr(inflation, "CPI_ANNUAL", inflation.CPI_ANNUAL.copy())
    monkeypatch.setattr(inflation, "_refresh_state", None)
    year = YEAR - 1
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        page = open_page(app, server)
        restricted = CrystalBallPage(client, access=Access(permissions=frozenset({"crystal_ball"})))
        no_workspace = CrystalBallPage()
        try:
            wait_for(app, lambda: not restricted.busy)
            assert page.ribbon_menu().actions()[1].isEnabled()
            assert not restricted.ribbon_menu().actions()[1].isEnabled()
            assert not no_workspace.ribbon_menu().actions()[1].isEnabled()
            with cpi._update_lock:
                page.ribbon_menu().actions()[1].trigger()
                wait_for(app, lambda: not page.busy)
                assert "already in progress" in page.notice.text()
            monkeypatch.setattr(inflation, "fetch_annual_cpi", lambda: {year: 333.5})
            page.ribbon_menu().actions()[1].trigger()
            wait_for(app, lambda: not page.busy)
            assert client.cpi_values()[str(year)] == 333.5
            assert f"updated through {year}" in page.notice.text()

            def fail():
                raise OSError("BLS unavailable")

            monkeypatch.setattr(inflation, "fetch_annual_cpi", fail)
            page.ribbon_menu().actions()[1].trigger()
            wait_for(app, lambda: not page.busy)
            assert "BLS unavailable" in page.notice.text()
            assert client.cpi_values()[str(year)] == 333.5
        finally:
            page.close()
            restricted.close()
            no_workspace.close()


def test_cpi_startup_is_admin_only_throttled_and_stopped_on_close(app, shop, monkeypatch, tmp_path):
    monkeypatch.setattr(inflation, "CPI_ANNUAL", inflation.CPI_ANNUAL.copy())
    monkeypatch.setattr(inflation, "_refresh_state", None)
    calls = []
    year = YEAR - 1
    monkeypatch.setattr(inflation, "fetch_annual_cpi", lambda: calls.append(year) or {year: 345.6})
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        admin = Access("Admin", frozenset({"crystal_ball", "quote_builder", ADMIN_PERMISSION}))
        session = WorkspaceSession(client, admin, "Test API", local_server=server)
        window = MasterQtShell(session=session, settings=QSettings(str(tmp_path / "cpi.ini"), QSettings.Format.IniFormat))
        try:
            window.open_module("crystal_ball")
            page = window.pages["crystal_ball"]
            quote = window.pages["quote_builder"]
            wait_for(app, lambda: not page.busy)
            wait_for(app, lambda: not quote.busy)
            assert window.module_menus["quote_builder"].actions()[1].isEnabled()
            refreshed = []
            quote_refreshed = []
            monkeypatch.setattr(page, "refresh_cpi_views", lambda: refreshed.append(True))
            monkeypatch.setattr(quote, "refresh_cpi_views", lambda: quote_refreshed.append(True))
            startup = window.cpi_startup
            startup.schedule_startup()
            assert startup.timer.isActive() and startup.timer.interval() == 4000
            startup.timer.stop()
            startup.check()
            wait_for(app, lambda: not startup.busy)
            assert calls == [year]
            assert refreshed == [True]
            assert quote_refreshed == [True]
            assert client.cpi_values()[str(year)] == 345.6
            startup.check()
            wait_for(app, lambda: not startup.busy)
            assert calls == [year]
            page.ribbon_menu().actions()[1].trigger()
            wait_for(app, lambda: not page.busy)
            assert calls == [year, year]
            assert quote_refreshed == [True, True]
            startup.schedule_startup()
        finally:
            window.close()
        assert not startup.timer.isActive()

        non_admin = WorkspaceSession(client, Access(permissions=frozenset({"crystal_ball"})),
                                     "Test API", local_server=server)
        # On a server workspace the Admin role updates CPI for the shop, like on a local one.
        server_admin = WorkspaceSession(client, admin, "Private API")
        for candidate, allowed in ((non_admin, False), (server_admin, True)):
            other = MasterQtShell(session=candidate)
            try:
                other.open_module("crystal_ball")
                wait_for(app, lambda: not other.pages["crystal_ball"].busy)
                other.cpi_startup.schedule_startup()
                assert other.cpi_startup.timer.isActive() is allowed
                assert other.module_menus["crystal_ball"].actions()[1].isEnabled() is allowed
            finally:
                # The shell refuses to close while a page is still loading.
                wait_for(app, lambda: not any(request.running for request in other.findChildren(Request)))
                other.close()
            assert not other.cpi_startup.timer.isActive()


def test_automatic_cpi_failure_is_logged_and_preserves_values(app, shop, monkeypatch, caplog):
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        before = client.cpi_values()

        def fail():
            raise OSError("BLS unavailable")

        monkeypatch.setattr(inflation, "fetch_annual_cpi", fail)
        page = open_page(app, server)
        startup = cpi.CPIStartup(page, client, "Admin", allowed=True)
        try:
            startup.check()
            wait_for(app, lambda: not startup.busy)
            assert "Automatic CPI update failed" in caplog.text
            assert "BLS unavailable" in caplog.text
            assert client.cpi_values() == before
        finally:
            page.close()
