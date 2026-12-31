import json
import os
import threading
import time
from datetime import date

import fitz
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QDate, QMimeData, QPoint, QSettings, Qt, QTimer
from PySide6.QtGui import QContextMenuEvent
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import (
    QApplication, QDialog, QDialogButtonBox, QFileDialog, QInputDialog, QLabel, QLineEdit, QMenu, QMessageBox,
    QStackedWidget, QTableWidget,
)

from crystal_ball.persistence import CrystalBallStore
from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from erp_api.client import ApiClient, RemoteBoardStore, RemoteProductionLookups, SyncedInspectionJobs
from erp_api.local import LocalApiServer
from inspection_front_end.modules.excel_storage import (
    Batch, InspectionPlan, InspectionWorkbook, create_workbook, load_workbook_data, save_workbook_data,
)
from inspection_front_end.traveler_jobs import ordered_quantity, update_job_header
from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore
from job_traveler.persistence import JobStore, save_job_tree
from job_traveler.traveler_factory import build_job_tree
from erp_api.access import FULL_ACCESS
from master_qt import kanban_board, opened_files
from master_qt.blanket_dialogs import BlanketCloseoutDialog, BlanketTravelerDialog
from master_qt.connection import WorkspaceSession
from master_qt.generated_files import GeneratedFilesDialog
from master_qt.kanban_board import DRAWINGS, NO_TRAVELER, REVIEW_ROUTE
from master_qt.master_schedule import (
    SCHEDULE_IDS, MasterSchedulePage, ScheduleSnapshot, ShopBoardPage, colors_for, read_schedule, tree_items,
)
from master_qt.shell import MasterQtShell
from master_schedule.board_model import BoardCard, STAGES
from master_schedule import blanket_traveler
from master_schedule.calendar_model import INVOICE_DUE, PO_DUE, QUOTES
from master_schedule.schedule_model import InvoiceRef, ScheduleRow
from part_builder.folders import ensure_part_build_folder_by_id, ensure_revision_folder
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database, document_store
from quote_builder.followup import FollowUpStore
from quote_builder.persistence import QuoteStore
from quote_builder.quote_model import Quote, QuoteLineItem


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "shop.sqlite3"))
    for name, code in (("Acme", "AC"), ("Example", "EX")):
        CustomerStore.save(Customer(name=name, customer_code=code))
    build = PartBuild(
        customer="Example", part_number="P-1", revision="A",
        operation_lines=[OperationLine(op_type="Mill", description="Mill the profile", total_minutes=5)],
    )
    PartBuildStore.save(build)
    order = PurchaseOrder(po_number="PO-1", customer="Example")
    order.add_line_item("P-1", "A", 5, "2000-01-03", build.entity_id, unit_price=10)
    order.add_line_item("P-1", "A", 9, "2099-01-01", build.entity_id, unit_price=10)
    PurchaseOrderStore.save(order)
    blanket = PurchaseOrder(customer="Acme", po_number="BL-9", order_type="Blanket")
    blanket.add_line_item("BRKT", "B", 100, "2099-06-30", unit_price=2.5)
    PurchaseOrderStore.save(blanket)
    release = PurchaseOrder(customer="Acme", po_number="REL-9", order_type="Release", blanket_order_id=blanket.entity_id)
    release.add_line_item("BRKT", "B", 30, "2099-05-01")
    PurchaseOrderStore.save(release)
    CrystalBallStore.set_stock("Acme", "BRKT", "B", 25, date(2026, 9, 15))
    quote_id = QuoteStore.save(Quote(
        customer="Acme", quote_number="Q-7", line_items=[QuoteLineItem(part_number="BRKT", quantity=1)],
    ), as_new=True)
    FollowUpStore.mark_sent(quote_id, date(2000, 1, 1))
    return order


def wait_for(app, condition):
    deadline = time.monotonic() + 10
    while not condition():
        app.processEvents()
        if time.monotonic() > deadline and not condition():
            pytest.fail("Master Schedule request did not finish")
        time.sleep(0.01)
    app.processEvents()


def cells(item, columns=SCHEDULE_IDS):
    return {column: item.text(index) for index, column in enumerate(columns)}


def add_blanket_build():
    build = PartBuild(customer="Acme", part_number="BRKT", revision="B", operation_lines=[
        OperationLine(op_type="Mill", description="Mill blanket parts", total_minutes=3),
    ])
    PartBuildStore.save(build)
    summary = next(item for item in PurchaseOrderStore.list_summaries() if item["po_number"] == "BL-9")
    blanket = PurchaseOrderStore.load(summary["id"])
    blanket.line_items[0].part_build_id = build.entity_id
    PurchaseOrderStore.save(blanket)
    return blanket


def test_schedule_and_board_share_rows_and_board_failure_keeps_schedule(shop, monkeypatch):
    from master_schedule.board_store import BoardStore
    from master_schedule.persistence import ScheduleStore

    load = ScheduleStore.load_rows
    calls = []

    def tracked(**kwargs):
        calls.append(True)
        return load(**kwargs)

    def unavailable(*args, **kwargs):
        raise ValueError("Board unavailable")

    monkeypatch.setattr(ScheduleStore, "load_rows", tracked)
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        for refresh in (lambda: read_schedule(client, blankets_and_quotes=False), lambda: kanban_board.read_board(client)):
            calls.clear()
            result = refresh()
            rows, board = (result.rows, result.board) if isinstance(result, ScheduleSnapshot) else result
            assert len(calls) == 1
            by_id = {row.line_id: row for row in rows}
            assert board[1] and all(card.row == by_id[card.row.line_id] for card in board[1])
        monkeypatch.setattr(BoardStore, "load_state", unavailable)
        fallback = read_schedule(client, blankets_and_quotes=False)
        assert fallback.rows == rows and fallback.board is None and fallback.board_error


def test_machine_capacity_editor_saves_validates_and_removes(app, shop, monkeypatch):
    with LocalApiServer() as server:
        page = ShopBoardPage(ApiClient(server.base_url, server.token))
        try:
            wait_for(app, lambda: not page.busy and page.snapshot is not None)
            board = page.board
            board.read_only.setChecked(True)
            assert not board.capacity_button.isEnabled()
            board.read_only.setChecked(False)
            board.open_capacity()
            dialog = board.capacity_dialog
            wait_for(app, lambda: not dialog.busy)
            dialog.name.setText("Mill One")
            dialog.station.setCurrentText(next(stage for stage in board.stages if stage not in kanban_board.FIXED_STAGES))
            dialog.hours.setText("25")
            dialog.save()
            assert "between 0 and 24" in dialog.error.text()
            dialog.hours.setText("7.5")
            dialog.save()
            wait_for(app, lambda: not dialog.busy and not board.busy)
            assert len(dialog.machines) == 1
            assert dialog.machines[0].hours_per_day == 7.5
            assert board.machines[0].name == "Mill One"
            dialog.hours.setText("6")
            dialog.save()
            wait_for(app, lambda: not dialog.busy and not board.busy)
            assert dialog.machines[0].hours_per_day == 6
            prompts = []
            monkeypatch.setattr(dialog.store, "assigned_operations", lambda _identity: 3)
            monkeypatch.setattr(QMessageBox, "question", lambda *args: prompts.append(args[2]) or QMessageBox.StandardButton.No)
            dialog.remove()
            wait_for(app, lambda: not dialog.busy)
            assert "3 unfinished operation(s)" in prompts[0] and len(dialog.machines) == 1
            monkeypatch.setattr(QMessageBox, "question", lambda *args: prompts.append(args[2]) or QMessageBox.StandardButton.Yes)
            dialog.remove()
            wait_for(app, lambda: not dialog.busy and not board.busy)
            assert prompts and not dialog.machines and not board.machines
            dialog.close()
        finally:
            page.close()


def test_shop_floor_display_is_read_only_filtered_and_refreshable(app, shop):
    with LocalApiServer() as server:
        page = ShopBoardPage(ApiClient(server.base_url, server.token))
        try:
            wait_for(app, lambda: not page.busy and page.snapshot is not None)
            board = page.board
            board.set_filter(kanban_board.LATE)
            board.open_display()
            display = board.display
            assert display.isVisible()
            labels = [label.text() for label in display.findChildren(QLabel)]
            assert any("PO PO-1" in label for label in labels)
            assert all("$" not in label for label in labels)
            assert not display.findChildren(QLineEdit)
            display.station.setCurrentText("New")
            assert "New" in display.station.currentText()
            board.set_filter(kanban_board.NEEDS_REVIEW)
            assert display.station.currentText() == "New"
            calls = []
            board.reloadRequested.connect(lambda: calls.append(True))
            next(button for button in display.findChildren(kanban_board.QPushButton) if button.text() == "Refresh").click()
            wait_for(app, lambda: not board.busy)
            assert calls
            board.notify("The board could not be reloaded: connection lost", error=True)
            assert "connection lost" in display.notice.text()
            display.toggle_fullscreen()
            assert display.isFullScreen()
            display.escape_fullscreen()
            assert not display.isFullScreen()
            display.close()
        finally:
            page.close()


def test_blanket_show_on_schedule_clears_filters_and_expands_order(app, shop):
    with LocalApiServer() as server:
        page = MasterSchedulePage(ApiClient(server.base_url, server.token))
        try:
            wait_for(app, lambda: not page.busy and page.snapshot is not None)
            page.tabs.setCurrentIndex(1)
            assert not page.actions["Show on Schedule"].isEnabled()
            page.blanket_tree.setCurrentItem(page.blanket_tree.topLevelItem(0))
            line_id = page.selected_blanket().balance_lines[0].line_id
            page.search.setText("BRKT")
            page.production.setCurrentText("COMPLETE")
            page.switch_schedule_view("By PO")
            page.actions["Show on Schedule"].click()
            assert page.tabs.currentIndex() == 0
            assert page.search.text() == "" and page.production.currentText() == "(All)"
            assert page.selected_schedule_row().line_id == line_id
            assert page.schedule_tree.currentItem().parent().isExpanded()
        finally:
            page.close()


def test_blanket_temporary_traveler_uses_fresh_data_without_creating_jobs(app, shop, tmp_path, monkeypatch):
    blanket = add_blanket_build()
    monkeypatch.setattr(blanket_traveler, "downloads_folder", lambda: tmp_path / "Downloads")
    dialogs, errors = [], []
    monkeypatch.setattr(GeneratedFilesDialog, "show", lambda dialog: dialogs.append(dialog))
    monkeypatch.setattr(QMessageBox, "critical", lambda _parent, title, text: errors.append((title, text)))
    seen = []

    def accept(dialog):
        seen.append(dialog.snapshot)
        dialog.entry.setText("120")
        dialog.accept()
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(BlanketTravelerDialog, "exec", accept)
    with LocalApiServer() as server:
        page = MasterSchedulePage(ApiClient(server.base_url, server.token))
        try:
            wait_for(app, lambda: not page.busy and page.snapshot is not None)
            page.tabs.setCurrentIndex(1)
            page.blanket_tree.setCurrentItem(page.blanket_tree.topLevelItem(0))
            CrystalBallStore.set_stock("Acme", "BRKT", "B", 40, date(2026, 10, 1))
            page.actions["Temporary Traveler..."].click()
            wait_for(app, lambda: bool(dialogs) or bool(errors))
            assert not errors and seen[0].stock == 40 and seen[0].to_make == 60
            pdf, = (tmp_path / "Downloads").rglob("*.pdf")
            with fitz.open(pdf) as document:
                text = " ".join(sheet.get_text() for sheet in document).replace("\n", " ")
            assert "TEMPORARY BLANKET TRAVELER" in text and "120" in text and "Mill blanket parts" in text
            assert "NOT AN APPROVED JOB" in text
            assert not JobStore.list_for_purchase_order(blanket.entity_id)
        finally:
            page.close()


def test_blanket_closeout_revalidates_preview_and_opens_committed_invoice(app, shop, monkeypatch):
    blanket = add_blanket_build()
    opened, errors, inspections = [], [], []
    monkeypatch.setattr(QMessageBox, "critical", lambda _parent, title, text: errors.append((title, text)))
    monkeypatch.setattr(ApiClient, "sync_inspection_jobs",
                        lambda _client, job_id: inspections.append(job_id) or SyncedInspectionJobs((), "", True))
    with LocalApiServer() as server:
        page = MasterSchedulePage(ApiClient(server.base_url, server.token),
                                  open_invoice=lambda *args: opened.append(args))
        try:
            wait_for(app, lambda: not page.busy and page.snapshot is not None)
            page.tabs.setCurrentIndex(1)
            page.blanket_tree.setCurrentItem(page.blanket_tree.topLevelItem(0))
            release_id = page.selected_blanket().release_lines[0].purchase_order_id

            def change_after_preview(_dialog):
                release = PurchaseOrderStore.load(release_id)
                release.line_items[0].quantity = 31
                PurchaseOrderStore.save(release)
                return QDialog.DialogCode.Accepted

            monkeypatch.setattr(BlanketCloseoutDialog, "exec", change_after_preview)
            page.actions["Close Blanket..."].click()
            wait_for(app, lambda: bool(errors))
            assert "Could not confirm the closeout was saved" in errors[-1][1]
            assert not InvoiceStore.closeout_invoices() and not opened

            monkeypatch.setattr(BlanketCloseoutDialog, "exec", lambda _dialog: QDialog.DialogCode.Accepted)
            page.actions["Close Blanket..."].click()
            wait_for(app, lambda: bool(opened))
            wait_for(app, lambda: not page.busy)
            invoice_id, _number = InvoiceStore.closeout_invoices()[blanket.entity_id]
            assert opened == [(blanket.entity_id, "", invoice_id)]
            assert InvoiceStore.load(invoice_id).total == 172.5
            assert len(inspections) == 1 and JobStore.load(inspections[0]).part_number
        finally:
            page.close()


def test_blanket_closeout_cancel_existing_and_inspection_warning(app, shop, monkeypatch):
    blanket = add_blanket_build()
    opened, warnings, prompts = [], [], []
    monkeypatch.setattr(QMessageBox, "warning", lambda _parent, title, text: warnings.append((title, text)))
    with LocalApiServer() as server:
        page = MasterSchedulePage(ApiClient(server.base_url, server.token), inspection_open=lambda: True,
                                  open_invoice=lambda *args: opened.append(args))
        try:
            wait_for(app, lambda: not page.busy and page.snapshot is not None)
            page.tabs.setCurrentIndex(1)
            page.blanket_tree.setCurrentItem(page.blanket_tree.topLevelItem(0))
            monkeypatch.setattr(BlanketCloseoutDialog, "exec", lambda _dialog: QDialog.DialogCode.Rejected)
            page.close_blanket()
            wait_for(app, lambda: not page.busy)
            assert not InvoiceStore.closeout_invoices()
            monkeypatch.setattr(BlanketCloseoutDialog, "exec", lambda _dialog: QDialog.DialogCode.Accepted)
            page.close_blanket()
            wait_for(app, lambda: bool(opened) and not page.busy)
            assert warnings and "Closeout invoice" in warnings[0][1] and "Close Quality Builder" in warnings[0][1]
            invoice_id, _ = InvoiceStore.closeout_invoices()[blanket.entity_id]
            assert opened == [(blanket.entity_id, "", invoice_id)]
            page.show_used_blankets.setChecked(True)
            page.blanket_tree.setCurrentItem(page.blanket_tree.topLevelItem(0))
            monkeypatch.setattr(QMessageBox, "question", lambda *args: prompts.append(args[2]) or QMessageBox.StandardButton.No)
            page.close_blanket()
            wait_for(app, lambda: not page.busy)
            assert prompts and len(opened) == 1
            monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
            page.close_blanket()
            wait_for(app, lambda: len(opened) == 2 and not page.busy)
            assert opened[-1] == (blanket.entity_id, "", invoice_id)
        finally:
            page.close()


@pytest.mark.parametrize("problem", ["Inspection setup failed", "Inspection plan needed: CAP-2."])
def test_blanket_closeout_sync_failure_reports_saved_invoice(app, shop, monkeypatch, problem):
    blanket = add_blanket_build()
    started, release = threading.Event(), threading.Event()
    opened, warnings = [], []
    monkeypatch.setattr(BlanketCloseoutDialog, "exec", lambda _dialog: QDialog.DialogCode.Accepted)
    monkeypatch.setattr(QMessageBox, "warning", lambda _parent, title, text: warnings.append((title, text)))

    def fail_sync(_client, _job_id):
        started.set()
        if not release.wait(5):
            raise RuntimeError("Inspection test timed out")
        if problem.startswith("Inspection plan needed"):
            return SyncedInspectionJobs(
                (), f"Inspection job updated.\nComponent inspections ready: 0 of 1. {problem}", False,
            )
        raise RuntimeError(problem)

    monkeypatch.setattr(ApiClient, "sync_inspection_jobs", fail_sync)
    with LocalApiServer() as server:
        page = MasterSchedulePage(ApiClient(server.base_url, server.token),
                                  open_invoice=lambda *args: opened.append(args))
        try:
            wait_for(app, lambda: not page.busy and page.snapshot is not None)
            page.tabs.setCurrentIndex(1)
            page.blanket_tree.setCurrentItem(page.blanket_tree.topLevelItem(0))
            page.close_blanket()
            wait_for(app, started.is_set)
            assert not page.window().isEnabled()
            release.set()
            wait_for(app, lambda: bool(opened) and not page.busy)
            invoice_id, _ = InvoiceStore.closeout_invoices()[blanket.entity_id]
            assert page.window().isEnabled()
            assert opened == [(blanket.entity_id, "", invoice_id)]
            assert "were saved" in warnings[0][1] and problem in warnings[0][1]
        finally:
            release.set()
            page.close()


def test_master_schedule_menu_opens_board_tools(app, shop):
    with LocalApiServer() as server:
        window = MasterQtShell(session=WorkspaceSession(ApiClient(server.base_url, server.token), FULL_ACCESS, "Test API"))
        window.show()
        try:
            window.open_module("master_schedule")
            page = window.pages["master_schedule"]
            wait_for(app, lambda: not page.busy and page.snapshot is not None)
            menu = page.ribbon_menu()
            actions = {action.text(): action for action in menu.actions()}
            actions["Shop-floor Display..."].trigger()
            assert window.active_module_id == "shop_board"
            board = window.pages["shop_board"].board
            assert board.display.isVisible()
            board.display.close()
            window.open_module("master_schedule")
            actions["Machine Capacity..."].trigger()
            assert window.active_module_id == "shop_board"
            wait_for(app, lambda: not board.capacity_dialog.busy)
            assert board.capacity_dialog.isVisible()
            board.capacity_dialog.close()
        finally:
            window.close()


def test_server_workspace_gets_the_full_schedule(app, shop):
    # No local_server: the shell treats this like a private-server workspace.
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        window = MasterQtShell(session=WorkspaceSession(client, FULL_ACCESS, "Test API"))
        window.show()
        try:
            assert window.open_module("master_schedule")
            page = window.stack.currentWidget()
            assert isinstance(page, MasterSchedulePage)
            wait_for(app, lambda: not page.busy and page.snapshot is not None)
            assert all(page.tabs.isTabVisible(index) for index in range(page.tabs.count()))
            assert page.open_invoice is not None and page.board.open_invoice is not None
            assert page.open_job is not None and page.open_quote is not None
            assert {"Open...", "Record Payment..."} <= page.actions.keys()
            assert window.open_module("shop_board")
            shop_board = window.stack.currentWidget()
            assert isinstance(shop_board, ShopBoardPage)
            assert shop_board.board.isVisible() and shop_board.board.area.viewport().height() > 0
        finally:
            window.close()


def test_schedule_comment_and_quote_follow_up_are_saved(app, shop, monkeypatch):
    def follow_up(dialog):
        sent, due = dialog.findChildren(QLineEdit)
        sent.setText("2026-09-01")
        due.setText("2026-09-15")
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QDialog, "exec", follow_up)
    monkeypatch.setattr(QInputDialog, "getText", lambda *args, **kwargs: ("Use fixture B", True))
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        window = MasterQtShell(session=WorkspaceSession(client, FULL_ACCESS, "Shop", local_server=server))
        try:
            window.open_module("master_schedule")
            page = window.stack.currentWidget()
            wait_for(app, lambda: not page.busy)
            page.schedule_tree.setCurrentItem(page.schedule_tree.topLevelItem(0))
            page.actions["Edit Comment..."].click()
            wait_for(app, lambda: not page.busy)
            window.navigation.buttons["shop_board"].click()
            board_page = window.stack.currentWidget()
            assert isinstance(board_page, ShopBoardPage)
            assert board_page.board.card_by_id(shop.line_items[0].entity_id).row.comment == "Use fixture B"
            window.go_back()
            assert window.stack.currentWidget() is page
            page.tabs.setCurrentIndex(2)
            page.quote_tree.setCurrentItem(page.quote_tree.topLevelItem(0))
            page.actions["Follow-up..."].click()
            assert window.active_module_id == "quote_builder"
            quotes = window.stack.currentWidget()
            wait_for(app, lambda: not quotes.busy and not page.busy)
            assert client.quote_follow_up(quotes.quote.entity_id).follow_up_date == "2026-09-15"
        finally:
            window.close()


@pytest.fixture
def quote_schedule(app, shop):
    for day in (8, 9):
        key = QuoteStore.save(Quote(
            customer="Example", quote_number=f"Q-{day}", line_items=[QuoteLineItem(part_number="PLATE", quantity=1)],
        ), as_new=True)
        FollowUpStore.mark_sent(key, date(2000, 1, day))
    with LocalApiServer() as server:
        page = MasterSchedulePage(ApiClient(server.base_url, server.token),
                                  open_quote=lambda *_: pytest.fail("Should not open Quote Builder"))
        page.resize(1200, 800)
        page.show()
        try:
            wait_for(app, lambda: not page.busy and page.snapshot is not None)
            page.tabs.setCurrentIndex(2)
            app.processEvents()
            yield page
        finally:
            page.close()


def test_clear_selected_follow_ups_keeps_each_sent_date_and_updates_calendar(app, quote_schedule, monkeypatch):
    page = quote_schedule
    view = page.quote_tree
    clear = page.actions["Clear Follow-ups..."]
    assert not clear.isEnabled()
    view.setCurrentItem(view.topLevelItem(0))
    assert page.actions["Follow-up..."].isEnabled()
    pos = view.visualItemRect(view.topLevelItem(2)).intersected(view.viewport().rect()).center()
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier, pos)
    assert not any(page.actions[name].isEnabled() for name in ("Follow-up...", "Open in Quote Builder..."))

    def choose(_parent, _title, prompt, choices, _index, editable):
        assert "2 selected quotes" in prompt
        assert tuple(choices) == ("Won", "Lost", "No response") and not editable
        return "No response", True

    monkeypatch.setattr(QInputDialog, "getItem", choose)
    clear.click()
    wait_for(app, lambda: not page.busy)
    assert {r["quote_number"]: (r["sent_date"], r["follow_up_date"], r["status"])
            for r in page.client.sent_quote_follow_ups()} == {
        "Q-7": ("2000-01-01", "", "No response"),
        "Q-8": ("2000-01-08", "2000-01-22", "Open"),
        "Q-9": ("2000-01-09", "", "No response"),
    }
    assert page.tabs.tabText(2) == "Quotes (1 due)" and page.quote_summary.text() == "1 of 3 quotes"
    assert view.topLevelItem(0).text(0) == "Q-8" and not clear.isEnabled()
    page.quote_status.setCurrentText("No response")
    view.selectAll()
    assert len(view.selectedItems()) == 2 and not clear.isEnabled()
    page.tabs.setCurrentIndex(3)
    page.calendar_group.button(2).click()
    assert len(page.calendar_entries()) == 1


def test_clear_one_follow_up_can_be_cancelled(app, quote_schedule, monkeypatch):
    page = quote_schedule
    page.quote_tree.setCurrentItem(page.quote_tree.topLevelItem(0))
    key = page.snapshot.quotes[0]["quote_id"]
    before = page.client.quote_follow_up(key)
    answers = iter([("Won", False), ("Won", True)])
    monkeypatch.setattr(QInputDialog, "getItem", lambda *_: next(answers))
    page.actions["Clear Follow-ups..."].click()
    assert not page.busy and page.client.quote_follow_up(key) == before
    page.actions["Clear Follow-ups..."].click()
    wait_for(app, lambda: not page.busy)
    assert page.client.quote_follow_up(key).status == "Won"
    assert page.tabs.tabText(2) == "Quotes (2 due)"


def test_clear_follow_ups_checks_for_changes_before_writing_and_reports_partial_saves(app, quote_schedule, monkeypatch):
    page = quote_schedule
    errors = []
    monkeypatch.setattr(QInputDialog, "getItem", lambda *_: ("Lost", True))
    monkeypatch.setattr(QMessageBox, "critical", lambda _parent, _title, text: errors.append(text))
    page.quote_tree.selectAll()
    changed = page.snapshot.quotes[-1]["quote_id"]
    page.client.save_quote_follow_up(changed, sent_date="2000-01-09", follow_up_date="", status="Won")
    page.actions["Clear Follow-ups..."].click()
    wait_for(app, lambda: not page.busy)
    assert "Q-9 changed" in errors.pop()
    assert len(page.quote_tree.selectedItems()) == 2

    save = page.client.save_quote_follow_up
    blocked = page.snapshot.quotes[1]["quote_id"]

    def fail_second(key, **values):
        if key == blocked:
            raise OSError("Connection lost")
        return save(key, **values)

    monkeypatch.setattr(page.client, "save_quote_follow_up", fail_second)
    page.actions["Clear Follow-ups..."].click()
    wait_for(app, lambda: not page.busy)
    assert "Q-8: Connection lost" in errors[0] and "1 of 2" in errors[0]
    assert {r["quote_number"]: r["status"] for r in page.snapshot.quotes} == {
        "Q-7": "Lost", "Q-8": "Open", "Q-9": "Won",
    }
    assert page.quote_tree.topLevelItemCount() == 1


def test_master_schedule_shows_every_tab_through_api(app, shop):
    with LocalApiServer() as server:
        page = MasterSchedulePage(ApiClient(server.base_url, server.token))
        page.resize(1200, 800)
        page.show()
        try:
            wait_for(app, lambda: not page.busy and page.snapshot is not None)
            assert [page.tabs.tabText(index) for index in range(page.tabs.count())] == [
                "Schedule", "Blankets", "Quotes (1 due)", "Calendar",
            ]
            assert all(page.tabs.isTabVisible(index) for index in range(page.tabs.count()))
            assert page.summary.text().startswith("4 open lines (production follows board; billing separate)")
            assert "Late 1" in page.summary.text()

            schedule = page.schedule_tree
            assert schedule.topLevelItemCount() == 4
            first = cells(schedule.topLevelItem(0))
            assert (first["due"], first["po"], first["qty"], first["total"]) == ("2000-01-03", "PO-1", "5", "50.00")
            assert schedule.topLevelItem(0).foreground(1).color().name() == colors_for(page)["warning"]
            assert not any(page.actions[name].isEnabled() for name in ("Set Status...", "Close Line", "Follow-up..."))

            page.search.setText("PO-1")
            assert schedule.topLevelItemCount() == 2
            page.view_group.button(1).click()
            assert page.schedule_view == "By PO"
            assert schedule.topLevelItemCount() == 1
            order = schedule.topLevelItem(0)
            assert cells(order)["status"] == "0 of 2 lines complete"
            assert order.isExpanded() and order.childCount() == 2
            assert order.child(0).text(0) == "Line 1"
            assert schedule.header().isSectionHidden(SCHEDULE_IDS.index("po"))
            page.view_group.button(0).click()
            page.search.clear()

            page.tabs.setCurrentIndex(1)
            assert page.blanket_tree.topLevelItemCount() == 1
            blanket = page.blanket_tree.topLevelItem(0)
            assert [blanket.text(index) for index in range(9)] == [
                "Acme", "BRKT", "B", "BL-9 - Blanket", "100", "30", "0", "70", "25",
            ]
            assert page.summary.text().startswith("Open blankets: 1 parts on 1 POs")

            page.tabs.setCurrentIndex(2)
            quote = page.quote_tree.topLevelItem(0)
            assert (quote.text(0), quote.text(1), quote.text(7)) == ("Q-7", "Acme", "Open")
            assert page.quote_summary.text() == "1 of 1 quotes"

            page.tabs.setCurrentIndex(3)
            page.month = date(2000, 1, 1)
            page.render_calendar()
            assert page.month_label.text() == "January 2000"
            labels = {label.text(): listing for _cell, label, listing in page.day_cells if listing.count()}
            assert labels["3"].item(0).text() == "PO-1"
            assert "Right-click" not in labels["3"].item(0).toolTip()
            page.calendar_group.button(2).click()
            assert page.calendar_mode == QUOTES
            assert page.summary.text() == "1 open quote follow-ups   |   1 reminders due"
            page.calendar_group.button(1).click()
            assert page.calendar_mode == INVOICE_DUE

            assert [action.text() for action in page.ribbon_menu().actions()] == [
                "Machine Capacity...", "Shop-floor Display...",
            ]
        finally:
            page.close()


def test_shop_floor_view_shows_only_calendar_in_schedule(app, shop):
    with LocalApiServer() as server:
        page = MasterSchedulePage(ApiClient(server.base_url, server.token), limited=True)
        try:
            wait_for(app, lambda: not page.busy and page.snapshot is not None)
            assert [page.tabs.isTabVisible(index) for index in range(page.tabs.count())] == [False, False, False, True]
            assert page.tabs.currentIndex() == 3
            assert page.billing.isHidden()
            assert page.snapshot.quotes == [] and page.blankets == []
            assert page.calendar_mode == PO_DUE and page.calendar_group.button(2) is None
            assert page.summary.text().startswith("4 open lines   |   Late 1")
        finally:
            page.close()


def open_board(app, server):
    page = ShopBoardPage(ApiClient(server.base_url, server.token))
    page.resize(1300, 800)
    page.show()
    wait_for(app, lambda: not page.busy and page.snapshot is not None)
    return page, page.board


def saved(app, board):
    wait_for(app, lambda: not board.busy)
    return board.undo_bar.text.text()


def test_board_details_slide_keeps_the_selected_column_visible(app, tmp_path):
    window = MasterQtShell(settings=QSettings(str(tmp_path / "board.ini"), QSettings.Format.IniFormat))
    window.show()
    try:
        assert window.open_module("shop_board")
        page = window.stack.currentWidget()
        board = page.board
        cards = []
        for line in ("A", "B"):
            row = ScheduleRow(line, "po", "PO-1", "Example", line, "", 2, "2027-01-08", board_location="Delivered")
            cards.append(BoardCard(row, location="Delivered"))
        board.set_data(STAGES, cards, [])
        column = board.columns["Delivered"]
        view, bar = board.area.viewport(), board.area.horizontalScrollBar()
        wait_for(app, lambda: bar.maximum() > 0)
        full = view.width()
        bar.setValue(column.x() + column.width() - full)
        assert column.mapTo(view, QPoint()).x() + column.width() == full

        def check_edge():
            left = column.mapTo(view, QPoint()).x()
            assert left >= 0 and left + column.width() == view.width()
            assert board.panel.mapTo(board, QPoint()).x() == board.area.geometry().right() + 1

        QTest.mouseClick(board.card_widgets["A"], Qt.MouseButton.LeftButton)
        animation = board.panel_animation
        animation.setCurrentTime(animation.duration() // 2)
        halfway = view.width()
        assert full - board.panel.width() < halfway < full
        check_edge()
        QTest.keyClick(board, Qt.Key.Key_Escape)
        assert board.selected_id is None and view.width() == halfway
        animation.setCurrentTime(animation.duration() // 4)
        assert halfway < view.width() < full
        board.select("A")
        assert QSignalSpy(animation.finished).wait(1000)
        assert view.width() == full - board.panel.width()
        check_edge()

        window.resize(1000, 600)
        app.processEvents()
        assert page.horizontalScrollBar().maximum() == 0
        check_edge()
        board.select("B")
        assert board.panel.line_id == "B" and animation.currentTime() == animation.duration()
        bar.setValue(30)
        board.toggle_column("Material")
        window.resize(1200, 700)
        window.resize(1000, 600)
        app.processEvents()
        assert bar.value() == 30
        board.clear_selection()
        animation.setCurrentTime(0)
        assert not board.panel.isVisible() and view.width() == board.width()
        assert bar.value() == 30
    finally:
        window.close()


def test_board_drag_leaves_details_closed_and_click_does_not_scroll_a_visible_column(app, monkeypatch):
    board = kanban_board.KanbanBoard(None)
    board.resize(1024, 640)
    row = ScheduleRow("line", "po", "PO-1", "Example", "Part", "", 2, "2027-01-08", board_location="Material")
    board.set_data(STAGES, [BoardCard(row, location="Material")], [])
    board.show()
    try:
        bar = board.area.horizontalScrollBar()
        wait_for(app, lambda: bar.maximum() > 0)
        bar.setValue(100)
        widget = board.card_widgets["line"]
        drags = []
        monkeypatch.setattr(board, "start_drag", lambda card, point: drags.append((card, point)))
        start = widget.rect().center()
        end = start + QPoint(QApplication.startDragDistance() + 1, 0)
        QTest.mousePress(widget, Qt.MouseButton.LeftButton, pos=start)
        assert board.selected_id is None
        QTest.mouseMove(widget, end)
        QTest.mouseRelease(widget, Qt.MouseButton.LeftButton, pos=end)
        assert drags == [(widget, start)]
        assert board.selected_id is None and not board.panel.isVisible()
        assert board.area.width() == board.width() and bar.value() == 100

        QTest.mouseClick(widget, Qt.MouseButton.LeftButton)
        board.panel_animation.setCurrentTime(board.panel_animation.duration())
        assert board.panel.line_id == "line" and board.panel.isVisible()
        assert bar.value() == 100
    finally:
        board.close()


def test_board_groups_same_po_in_complete_invoiced_delivered_and_paid(app):
    def card(stage, number, *, paid=False):
        location = "Delivered" if stage == "Paid" else stage
        invoices = []
        if stage in ("Invoiced", "Delivered", "Paid"):
            invoices.append(InvoiceRef(
                f"inv-{number}", f"INV-{number}", "2026-10-01", "Net 30",
                "2026-10-02" if paid else "", 2, 10.0,
            ))
        row = ScheduleRow(
            f"line-{number}", "po-1", "PO-1", "Example", "P-1", "A", 2, "2026-10-01",
            invoices=invoices, board_location=location, invoiced_quantity=2 if invoices else None,
        )
        return BoardCard(row, location=location)

    cards = []
    for index, stage in enumerate(("Complete", "Invoiced", "Delivered", "Paid")):
        cards.extend(card(stage, number, paid=stage == "Paid")
                     for number in range(index * 2, index * 2 + 2))
    board = kanban_board.KanbanBoard(None)
    try:
        board.set_data(STAGES, cards, [])
        assert tuple(board.columns) == (*STAGES, "Paid")
        assert board.stages == STAGES
        assert not hasattr(board, "show_delivered")
        mime = QMimeData()
        mime.setData(kanban_board.CARD_MIME, b"line-0")
        board.dragging = cards[0]
        assert not board.accepts(mime, "Paid")
        assert board.accepts(mime, "Delivered")
        board.dragging = None
        for stage in ("Complete", "Invoiced", "Delivered", "Paid"):
            group = board.groups[(stage, "po-1")]
            assert board.columns[stage].items() == [group]
            assert group.draggable == (stage != "Paid")
        paid_group = board.groups[("Paid", "po-1")]
        assert all(card.location == "Delivered" for card in paid_group.cards)
        assert kanban_board.board_billing_text(paid_group.cards[0]) == "Paid - delivered; full invoice coverage"

        for item in paid_group.cards:
            item.row.invoices[0].paid_date = ""
        board.render()
        assert board.columns["Paid"].items() == []
        assert board.groups[("Delivered", "po-1")].line_ids == [
            "line-4", "line-5", "line-6", "line-7",
        ]

        for item in cards[-2:]:
            item.row.invoices[0].paid_date = "2026-10-02"
        legacy = BoardCard(ScheduleRow(
            "legacy-paid", "legacy-po", "PO-LEGACY", "Example", "P-2", "A", 2, "2026-10-01",
            board_location="Paid",
        ), location="Paid")
        board.set_data((*STAGES, "Paid"), [*cards, legacy], [])
        assert list(board.columns)[-2:] == ["Paid", "Paid (automatic)"]
        assert board.columns["Paid"].card_widgets() == [board.card_widgets["legacy-paid"]]
        assert board.columns["Paid (automatic)"].items() == [board.groups[("Paid (automatic)", "po-1")]]
        assert not board.columns["Paid (automatic)"].work_center
        assert not board.accepts(mime, "Paid (automatic)", display_only=True)
    finally:
        board.close()


def test_finished_cards_print_a_job_tag_with_the_packing_label(app, shop, tmp_path, monkeypatch):
    from invoicing import packing_labels

    monkeypatch.setattr(packing_labels, "downloads_folder", lambda: tmp_path / "Downloads")
    line = shop.line_items[0]

    def card(location, component=False):
        row = ScheduleRow(
            line.entity_id, shop.entity_id, "PO-1", "Example", "P-1", "A", line.quantity, line.due_date,
            board_location=location, is_component_job=component,
        )
        return BoardCard(row, location=location)

    menus = []

    class RecordedMenu(QMenu):
        def exec(self, *_args):
            menus.append({action.text(): action for action in self.actions()})

    monkeypatch.setattr(kanban_board, "QMenu", RecordedMenu)
    with LocalApiServer() as server:
        board = kanban_board.KanbanBoard(ApiClient(server.base_url, server.token))
        try:
            for location, component, enabled in (
                ("New", False, False), ("Complete", True, False), ("Invoiced", False, True),
                ("Delivered", False, True), ("Paid", False, True), ("Complete", False, True),
            ):
                board.card_menu(card(location, component), QPoint())
                assert menus[-1]["Print Job Tag..."].isEnabled() == enabled, (location, component)

            asked, opened = [], []
            monkeypatch.setattr(QInputDialog, "getInt", lambda *args: asked.append(args) or (3, True))
            monkeypatch.setattr(kanban_board, "open_local_or_alert", lambda _parent, _title, path: opened.append(path))
            menus[-1]["Print Job Tag..."].trigger()
            wait_for(app, lambda: opened)
            assert asked[0][3] == line.quantity
            folder = opened[0]
            assert folder.parent == tmp_path / "Downloads" / "Open ERP - Job Tags"
            assert [path.name for path in folder.iterdir()] == ["Label 001.png"]
            with fitz.open(folder.with_suffix(".pdf")) as document:
                text = document[0].get_text()
            assert "Example" in text and "P-1" in text and "PO-1" in text and "\n3\n" in text
        finally:
            board.close()


def test_board_drops_start_and_finish_operations_and_undo_reopens(app, shop):
    line = shop.line_items[0].entity_id
    with LocalApiServer() as server:
        page, board = open_board(app, server)
        try:
            step = board.card_by_id(line).current
            station, op = step.station, step.operation_number
            board.drop_card(line, station)
            # The card moves at once, disabled until the API confirms.
            assert board.card_widgets[line] in board.columns[station].card_widgets()
            assert not board.card_widgets[line].isEnabled()
            assert saved(app, board) == f"P-1 Rev A: Started Op {op} at {station}"
            card = board.card_by_id(line)
            assert (card.location, card.steps[0].completed) == (station, False)
            assert board.card_widgets[line].isEnabled()

            board.drop_card(line, "Complete")
            assert saved(app, board) == f"P-1 Rev A: Finished Op {op} and moved to Complete"
            assert board.card_by_id(line).steps[0].completed
            assert board.undo_bar.undo.isVisible()
            board.undo_bar.undo.click()
            assert saved(app, board) == f"P-1 Rev A: undone (Finished Op {op} and moved to Complete)"
            card = board.card_by_id(line)
            assert (card.location, card.steps[0].completed) == (station, False)
            assert next(row for row in page.snapshot.rows if row.line_id == line).board_location == station
            assert board.last_move is None and not board.undo_bar.undo.isVisible()
        finally:
            page.close()


@pytest.fixture
def count_job(shop, tmp_path):
    root = document_store.setup_document_root(tmp_path / "Documents")
    line = shop.line_items[0]
    build = PartBuildStore.load(line.part_build_id)
    build.operation_lines = [
        OperationLine(op_type="Saw Cut", total_minutes=1),
        OperationLine(op_type="Inspect", total_minutes=2),
    ]
    PartBuildStore.save(build)
    path = ensure_part_build_folder_by_id(root, build.entity_id) / "inspection.xlsx"
    create_workbook(path, InspectionWorkbook(
        InspectionPlan("P-1", "A", "Example"), Batch("B1", "P-1", "A", shop.po_number, expected_quantity=3),
    ))
    update_job_header(path, line_id=line.entity_id, po_number=shop.po_number, quantity=3, part="P-1", revision="A")
    return path


def test_board_prompts_on_finishing_saw_and_inspection_only_once(app, shop, count_job, monkeypatch):
    line = shop.line_items[0].entity_id
    prompts = []

    def enter(dialog):
        prompts.append((dialog.finish, dialog.cut.text()))
        if dialog.finish:
            dialog.finished.setText("6")
        else:
            dialog.cut.setText("7")
        dialog.accept()
        return QDialog.result(dialog)

    monkeypatch.setattr(kanban_board.CountDialog, "exec", enter)
    with LocalApiServer() as server:
        page, board = open_board(app, server)
        try:
            board.drop_card(line, "Saw")
            assert "Started" in saved(app, board) and prompts == []
            board.drop_card(line, "Inspection")
            assert "Counts saved" in saved(app, board)
            assert prompts == [(False, "")] and load_workbook_data(count_job).batch.counts == (7, None)
            board.drop_card(line, "Complete")
            assert "Counts saved" in saved(app, board)
            assert prompts == [(False, ""), (True, "7")]
            assert load_workbook_data(count_job).batch.counts == (7, 6)
            board.undo_last()
            assert "undone" in saved(app, board)
            board.drop_card(line, "Complete")
            assert "Finished" in saved(app, board) and len(prompts) == 2
            assert load_workbook_data(count_job).batch.counts == (7, 6)
        finally:
            page.close()


def test_board_count_cancel_conflict_skip_and_other_line(app, shop, count_job, monkeypatch):
    line, other = [item.entity_id for item in shop.line_items]
    actions = ["cancel", "conflict", "skip"]

    def respond(dialog):
        action = actions.pop(0)
        if action == "cancel":
            dialog.reject()
        elif action == "conflict":
            changed = load_workbook_data(count_job)
            changed.batch.notes = "Another operator"
            save_workbook_data(count_job, changed)
            dialog.cut.setText("12")
            dialog.accept()
        else:
            dialog.skip.click()
        return QDialog.result(dialog)

    monkeypatch.setattr(kanban_board.CountDialog, "exec", respond)
    with LocalApiServer() as server:
        page, board = open_board(app, server)
        try:
            board.drop_card(line, "Saw")
            saved(app, board)
            board.drop_card(line, "Inspection")
            assert "cancelled" in saved(app, board) and board.card_by_id(line).location == "Saw"
            board.drop_card(line, "Inspection")
            assert "changed after you opened it" in saved(app, board)
            assert board.card_by_id(line).location == "Saw"
            batch = load_workbook_data(count_job).batch
            assert batch.notes == "Another operator" and batch.parts_cut is None
            before = count_job.read_bytes()
            board.drop_card(line, "Inspection")
            assert "skipped" in saved(app, board) and board.card_by_id(line).location == "Inspection"
            board.drop_card(other, "Saw")
            saved(app, board)
            board.drop_card(other, "Inspection")
            assert "No linked inspection" in saved(app, board)
            assert actions == [] and count_job.read_bytes() == before
        finally:
            page.close()


def test_board_conflict_after_count_save_keeps_the_count_on_retry(app, shop, count_job, monkeypatch):
    line = shop.line_items[0].entity_id
    prompts = []

    def enter(dialog):
        prompts.append(dialog.finish)
        RemoteBoardStore(board.client).relocate(board.card_by_id(line), "Mill")
        dialog.cut.setText("8")
        dialog.accept()
        return QDialog.result(dialog)

    monkeypatch.setattr(kanban_board.CountDialog, "exec", enter)
    with LocalApiServer() as server:
        page, board = open_board(app, server)
        try:
            board.drop_card(line, "Saw")
            saved(app, board)
            board.drop_card(line, "Inspection")
            assert "Counts saved, but the board move was not confirmed" in saved(app, board)
            assert board.card_by_id(line).location == "Mill"
            assert load_workbook_data(count_job).batch.counts == (8, None)
            board.drop_card(line, "Saw")
            saved(app, board)
            board.drop_card(line, "Inspection")
            assert "Finished" in saved(app, board) and prompts == [False]
        finally:
            page.close()


def test_component_finish_through_uses_component_workbook_and_quantity(app, shop, count_job, monkeypatch):
    component = PartBuildStore.load(shop.line_items[0].part_build_id)
    step = OperationLine(op_type="Sub Component")
    assembly = PartBuild(
        customer="Example", part_number="UNIT", revision="A",
        operation_lines=[OperationLine(op_type="Mill", total_minutes=1), step],
        expense_lines=[ExpenseLine(name="Insert", component_build_id=component.entity_id, component_quantity=2,
                                   linked_operation_id=step.entity_id)],
    )
    PartBuildStore.save(assembly)
    po = PurchaseOrder(customer="Example", po_number="ASSEMBLY")
    po.add_line_item("UNIT", "A", 5, "2027-02-01", assembly.entity_id)
    PurchaseOrderStore.save(po)
    tree = build_job_tree(
        assembly, 5, "2027-02-01", po.customer, po.po_number, po.entity_id, po.line_items[0].entity_id,
    )
    save_job_tree(tree, as_new=True)
    job = tree.children[0].job
    path = count_job.with_name("component.xlsx")
    create_workbook(path, InspectionWorkbook(
        InspectionPlan("P-1", "A", "Example"), Batch("B2", "P-1", "A", po.po_number, expected_quantity=3),
    ))
    update_job_header(path, line_id=job.entity_id, po_number=po.po_number, quantity=3, part="P-1", revision="A")

    def enter(dialog):
        dialog.cut.setText("12")
        dialog.finished.setText("9")
        dialog.accept()
        return QDialog.result(dialog)

    monkeypatch.setattr(kanban_board.CountDialog, "exec", enter)
    with LocalApiServer() as server:
        page, board = open_board(app, server)
        try:
            board.drop_card(job.entity_id, "Saw")
            assert "Started" in saved(app, board)
            card = board.card_by_id(job.entity_id)
            board.run_move(card, kanban_board.finish_move(card, 1))
            assert "Counts saved" in saved(app, board)
            assert board.card_by_id(job.entity_id).location == "Complete"
            batch = load_workbook_data(path).batch
            assert batch.counts == (12, 9) and batch.expected_quantity == 3
            ordered = ordered_quantity(RemoteProductionLookups(board.client), job.entity_id, "Example", batch)
            assert ordered == 10 and batch.counts.stock_change(ordered) == -1
            assert load_workbook_data(count_job).batch.counts == (None, None)
        finally:
            page.close()


def test_board_moves_without_finishing_and_saves_comments(app, shop):
    line = shop.line_items[0].entity_id
    with LocalApiServer() as server:
        page, board = open_board(app, server)
        try:
            board.save_work_center("Laser Etch")
            assert saved(app, board) == "Added work center Laser Etch."
            assert list(board.columns)[-5:] == ["Laser Etch", "Complete", "Invoiced", "Delivered", "Paid"]
            board.select(line)
            board.drop_card(line, "Laser Etch")
            assert saved(app, board) == "P-1 Rev A: Moved to Laser Etch; no operations finished"
            assert board.card_by_id(line).location == "Laser Etch"
            history = board.panel.history
            wait_for(app, lambda: any("Relocate only" in history.item(i).text() for i in range(history.count())))

            board.panel.comment.setText("Check thread depth")
            board.panel.save_comment()
            assert saved(app, board) == "P-1 Rev A: comment saved."
            assert next(row for row in page.snapshot.rows if row.line_id == line).comment == "Check thread depth"
            assert "Check thread depth" in board.card_widgets[line].findChild(QLabel, "cardComment").text()
            # Undo belongs to the latest change, and a comment is not a move.
            assert board.last_move is None
        finally:
            page.close()


def test_board_refuses_moves_it_cannot_make_and_reloads_after_a_conflict(app, shop):
    line = shop.line_items[0].entity_id
    with LocalApiServer() as server:
        page, board = open_board(app, server)
        try:
            station = board.card_by_id(line).current.station
            unreviewed = next(card for card in board.cards if card.row.part_number == "BRKT")
            board.drop_card(unreviewed.row.line_id, station)
            assert board.undo_bar.text.text() == (unreviewed.warning or REVIEW_ROUTE)
            board.drop_card(line, "Complete")
            assert board.undo_bar.text.text() == "Finish the route before moving to Complete."
            board.read_only.setChecked(True)
            board.drop_card(line, station)
            assert board.undo_bar.text.text() == "The board is read-only. Turn off Read-only to make changes."
            assert not board.busy and board.card_by_id(line).location == "New"
            board.read_only.setChecked(False)

            # Someone else starts the operation first; this board's copy of the card is now stale.
            other = RemoteBoardStore(ApiClient(server.base_url, server.token))
            other.advance(next(card for card in other.load_state([])[1] if card.row.line_id == line))
            board.drop_card(line, station)
            wait_for(app, lambda: not board.busy and not page.busy)
            assert board.undo_bar.property("kind") == "error"
            assert board.card_by_id(line).location == station
        finally:
            page.close()


def schedule_item(page, line_id):
    return next(item for item in tree_items(page.schedule_tree) if item.data(0, Qt.ItemDataRole.UserRole) == line_id)


def test_part_menu_targets_schedule_lines_and_blankets_but_not_po_headers(app, shop):
    blanket = add_blanket_build().line_items[0]
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        window = MasterQtShell(session=WorkspaceSession(client, FULL_ACCESS, "Shop", local_server=server))
        window.show()
        try:
            window.open_module("master_schedule")
            page = window.stack.currentWidget()
            wait_for(app, lambda: not page.busy and page.snapshot is not None)
            schedule = page.schedule_tree

            def part_menu(view, item):
                view.scrollToItem(item)
                viewport = view.viewport()
                pos = view.visualItemRect(item).intersected(viewport.rect()).center()
                event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, pos, viewport.mapToGlobal(pos))
                app.sendEvent(viewport, event)
                return app.activePopupWidget()

            def open_part(menu, expected):
                assert isinstance(menu, QMenu)
                action = next(a for a in menu.actions() if a.text() == "Open in Part Builder...")
                QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=menu.actionGeometry(action).center())
                assert window.active_module_id == "part_builder"
                parts = window.stack.currentWidget()
                wait_for(app, lambda: not parts.busy and not parts.drawing_panel.busy)
                assert parts.build.entity_id == expected.part_build_id
                window.go_back()

            first = shop.line_items[0]
            schedule.setCurrentItem(schedule_item(page, blanket.entity_id))
            open_part(part_menu(schedule, schedule_item(page, first.entity_id)), first)
            page.view_group.button(1).click()
            page.expand_button.click()
            line = schedule_item(page, blanket.entity_id)
            assert part_menu(schedule, line.parent()) is None
            open_part(part_menu(schedule, line), blanket)
            page.tabs.setCurrentIndex(1)
            open_part(part_menu(page.blanket_tree, page.blanket_tree.topLevelItem(0)), blanket)
        finally:
            window.close()


def test_search_coalesces_typing_and_only_rebuilds_visible_planning_views(app, monkeypatch):
    stack = QStackedWidget()
    schedule = MasterSchedulePage()
    shop = ShopBoardPage(workspace=schedule.workspace)
    stack.addWidget(schedule)
    stack.addWidget(shop)
    stack.show()
    try:
        rows = [ScheduleRow(key, key, key, "Example", key, "A", 2, "2026-12-01") for key in ("BRACKET", "PIN")]
        board = (STAGES, [BoardCard(row) for row in rows], [])
        schedule.workspace._loaded(ScheduleSnapshot(rows, board=board))
        schedule.schedule_tree.setCurrentItem(schedule_item(schedule, "PIN"))
        renders = []
        for owner, method in ((shop.board, "render"), (schedule, "_populate_schedule"), (schedule, "render_calendar")):
            original = getattr(owner, method)

            def record(*args, name=method, render=original):
                renders.append(name)
                return render(*args)

            monkeypatch.setattr(owner, method, record)

        QTest.keyClicks(schedule.search, "BRAC")
        assert not renders and not schedule.schedule_tree.isEnabled()
        wait_for(app, lambda: schedule.schedule_tree.isEnabled())
        assert renders == ["_populate_schedule"] and schedule.selected_schedule_row() is None
        schedule.search.clear()
        assert schedule.schedule_tree.topLevelItemCount() == 2
        schedule.schedule_tree.setCurrentItem(schedule_item(schedule, "PIN"))
        stack.setCurrentWidget(shop)
        renders.clear()
        QTest.keyClicks(shop.search, "PIN")
        assert not renders and not shop.board.isEnabled()
        wait_for(app, shop.board.isEnabled)
        assert renders == ["render"] and shop.board.card_by_id("BRACKET") is None
        renders.clear()
        schedule.workspace._board_data(([rows[1]], (STAGES, [board[1][1]], [])))
        assert renders == ["render"]
        stack.setCurrentWidget(schedule)
        assert renders == ["render", "_populate_schedule"]
        assert schedule.schedule_tree.topLevelItemCount() == 1 and schedule.selected_schedule_row() == rows[1]
        schedule.tabs.setCurrentIndex(3)
        assert renders[-1] == "render_calendar"
        assert shop.search.text() == "PIN" and not schedule.search.text()
    finally:
        stack.close()


def test_opening_schedule_during_board_move_keeps_progress_and_independent_filters(app, shop):
    line = shop.line_items[0].entity_id
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        window = MasterQtShell(session=WorkspaceSession(client, FULL_ACCESS, "Shop", local_server=server))
        window.resize(1000, 600)
        window.show()
        try:
            assert window.open_module("shop_board")
            board_page = window.stack.currentWidget()
            wait_for(app, lambda: not board_page.busy)
            board = board_page.board
            assert "master_schedule" not in window.pages
            assert not board_page.snapshot.quotes and board_page.snapshot.stock is None
            assert list(board.columns)[0] == "New" and board.columns["New"].header.count == 3
            assert board.notice.text().startswith("3 of 3 cards shown | 1 late | 1 need route review.")
            assert board_page.horizontalScrollBar().maximum() == 0
            assert board.area.viewport().height() > 0
            station = board.card_by_id(line).current.station
            board.drop_card(line, station)
            assert board.busy
            assert window.open_module("master_schedule")
            page = window.stack.currentWidget()
            wait_for(app, lambda: not page.busy)
            assert page.snapshot.quotes and page.snapshot.stock is not None
            assert cells(schedule_item(page, line))["status"] == station
            window.go_back()
            board_page.search.setText("BRKT")
            assert board.card_by_id(line) is None
            window.go_forward()
            schedule_item(page, line).setSelected(True)
            menu = {action.text(): action for action in page.status_menu(page.selected_schedule_row()).actions()}
            menu["Complete"].trigger()
            saved(app, board)
            assert cells(schedule_item(page, line))["status"] == "Complete"
            window.go_back()
            assert window.stack.currentWidget() is board_page and board_page.search.text() == "BRKT"
            board_page.search.clear()
            assert board.card_by_id(line).location == "Complete"
        finally:
            window.close()


def test_set_status_moves_the_card_and_status_names_its_column(app, shop):
    line = shop.line_items[0].entity_id
    status = SCHEDULE_IDS.index("status")
    with LocalApiServer() as server:
        page = MasterSchedulePage(ApiClient(server.base_url, server.token))
        page.show()
        try:
            wait_for(app, lambda: not page.busy)
            board = page.board
            step = next(card for card in page.snapshot.board[1] if card.row.line_id == line).current
            station, op = step.station, step.operation_number
            assert page.schedule_tree.headerItem().text(status) == "Status"
            assert schedule_item(page, line).text(status) == "New"
            assert schedule_item(page, line).toolTip(status) == "Production: NEW"
            set_status = page.actions["Set Status..."]
            assert not set_status.isEnabled()
            schedule_item(page, line).setSelected(True)
            assert set_status.isEnabled()

            menu = {action.text(): action for action in page.status_menu(page.selected_schedule_row()).actions()}
            assert menu["New"].isChecked() and not menu["New"].isEnabled()
            assert menu[station].isEnabled() and menu[station].toolTip() == f"Start Op {op} at {station}"
            assert not menu["Invoiced"].isEnabled()
            assert menu["Invoiced"].toolTip() == "Finish the route before moving to Invoiced."
            assert menu["(Automatic)"].isChecked() and menu["BLANKET"].isEnabled()

            menu[station].trigger()
            assert saved(app, board) == f"P-1 Rev A: Started Op {op} at {station}"
            # The result shows on the Schedule tab, with Undo, and the row stays selected.
            assert page.schedule_message.isVisible()
            assert page.schedule_message.text.text() == f"P-1 Rev A: Started Op {op} at {station}"
            assert schedule_item(page, line).text(status) == station and schedule_item(page, line).isSelected()
            page.schedule_tree.sortByColumn(status, Qt.SortOrder.AscendingOrder)
            tops = [page.schedule_tree.topLevelItem(index).text(status) for index in range(4)]
            assert tops == ["New", "New", station, "Blanket"]
            page.schedule_message.undo.click()
            assert saved(app, board) == f"P-1 Rev A: undone (Started Op {op} at {station})"
            assert schedule_item(page, line).text(status) == "New"

            menu = {action.text(): action for action in page.status_menu(page.selected_schedule_row()).actions()}
            menu["BLANKET"].trigger()
            assert saved(app, board) == "P-1 Rev A: status set to BLANKET."
            assert schedule_item(page, line).text(status) == "Blanket"
            menu = {action.text(): action for action in page.status_menu(page.selected_schedule_row()).actions()}
            assert station not in menu and menu["BLANKET"].isChecked()
            menu["(Automatic)"].trigger()
            assert saved(app, board) == "P-1 Rev A: status set to Automatic (follows the board)."
            assert schedule_item(page, line).text(status) == "New"
            assert station in {action.text() for action in page.status_menu(page.selected_schedule_row()).actions()}
        finally:
            page.close()


def test_complete_po_box_moves_invoiced_lines_and_prompts_for_the_rest(app, shop):
    first, second = (item.entity_id for item in shop.line_items)
    with LocalApiServer() as server:
        store = RemoteBoardStore(ApiClient(server.base_url, server.token))
        for line in (first, second):
            for _ in range(2):  # start, then finish, the one Mill operation
                store.advance(next(card for card in store.load_state([])[1] if card.row.line_id == line))
        invoice = Invoice(invoice_number="INV-1", date="2026-10-01", purchase_order_id=shop.entity_id)
        invoice.add_line_item(first, "P-1", "A", 5, 10)
        InvoiceStore.save(invoice, as_new=True)
        page, board = open_board(app, server)
        try:
            group = board.groups[("Complete", shop.entity_id)]
            assert board.columns["Complete"].items() == [group]
            assert group.line_ids == [first, second]
            assert group.header.text() == "PO PO-1 · Example · 2 of 2 lines complete"

            board.drop_group(group.line_ids, "Invoiced")
            dialog = board.invoice_dialog
            assert dialog.isVisible() and dialog.windowTitle() == "Invoice needed"
            assert dialog.text().endswith("• PO PO-1 Line 2 · P-1 Rev A: 0/9 invoiced")
            builder = next(button for button in dialog.buttons() if button.text() == "Open Invoice Builder")
            assert not builder.isEnabled()
            assert saved(app, board) == "PO PO-1: Moved 1 card to Invoiced"
            assert (board.card_by_id(first).location, board.card_by_id(second).location) == ("Invoiced", "Complete")
            assert ("Complete", shop.entity_id) not in board.groups
            assert next(row for row in page.snapshot.rows if row.line_id == first).status == "COMPLETE"

            board.undo_bar.undo.click()
            assert saved(app, board) == "PO PO-1: undone (Moved 1 card to Invoiced)"
            assert board.card_by_id(first).location == "Complete"
            assert ("Complete", shop.entity_id) in board.groups

            dialog.close()
            board.drop_card(second, "Invoiced")
            assert board.invoice_dialog.isVisible() and not board.busy
            assert board.card_by_id(second).location == "Complete"

            board.invoice_dialog.close()
            InvoiceStore.set_paid_date(invoice.entity_id, "2026-10-02")
            board.drop_card(first, "Delivered")
            saved(app, board)
            assert board.card_by_id(first).location == "Delivered"
            assert board.card_by_id(first).row.billing_status == "PAID"
            assert board.columns["Paid"].card_widgets() == [board.card_widgets[first]]
            assert board.columns["Delivered"].card_widgets() == []

            InvoiceStore.set_paid_date(invoice.entity_id, "")
            page.refresh()
            wait_for(app, lambda: not page.busy)
            assert board.card_by_id(first).location == "Delivered"
            assert board.card_by_id(first).row.billing_status == "INVOICED"
            assert board.columns["Paid"].card_widgets() == []
            assert board.columns["Delivered"].card_widgets() == [board.card_widgets[first]]
        finally:
            page.close()


def test_refresh_closes_lines_that_sat_in_paid_for_60_days(app, shop):
    first = shop.line_items[0].entity_id
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        store = RemoteBoardStore(client)
        for _ in range(2):  # start, then finish, the one Mill operation
            store.advance(next(card for card in store.load_state([])[1] if card.row.line_id == first))
        invoice = Invoice(invoice_number="INV-1", date="2026-01-05", purchase_order_id=shop.entity_id)
        invoice.add_line_item(first, "P-1", "A", 5, 10)
        InvoiceStore.save(invoice, as_new=True)
        InvoiceStore.set_paid_date(invoice.entity_id, "2026-02-01")
        page, board = open_board(app, server)
        try:
            board.drop_card(first, "Delivered")
            saved(app, board)
            # Paid long ago, but only just delivered: the 60 days start now.
            assert board.columns["Paid"].card_widgets() == [board.card_widgets[first]]
            with database.open_connection() as connection:
                connection.execute("UPDATE shop_board_cards SET updated_at=? WHERE line_id=?",
                                   ("2026-02-01T12:00:00+00:00", first))

            shop_floor = ShopBoardPage(client, limited=True)
            wait_for(app, lambda: not shop_floor.busy and shop_floor.snapshot is not None)
            assert shop_floor.billing.isHidden()
            assert shop_floor.board.open_job is None and shop_floor.board.open_invoice is None
            shop_floor.close()
            assert PurchaseOrderStore.closed_line_ids() == set()

            page.refresh()
            wait_for(app, lambda: not page.busy)
            assert page.notice.text() == "Closed 1 line after 60 days in Paid. Use Show closed in Master Schedule to see them."
            assert PurchaseOrderStore.closed_line_ids() == {first}
            assert board.card_by_id(first) is None and board.columns["Paid"].card_widgets() == []
            schedule = MasterSchedulePage(client, workspace=page.workspace)
            try:
                wait_for(app, lambda: not schedule.busy)
                schedule.show_closed.setChecked(True)
                assert cells(schedule_item(schedule, first))["status"] == "Closed"
            finally:
                schedule.close()
        finally:
            page.close()


def test_route_review_saves_changed_minutes_through_api(app, shop, monkeypatch):
    def adjust(dialog):
        view = dialog.findChild(QTableWidget)
        view.cellWidget(0, 4).setText("7.5")
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QDialog, "exec", adjust)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    line = shop.line_items[0].entity_id
    with LocalApiServer() as server:
        page, board = open_board(app, server)
        try:
            board.review_route(board.card_by_id(line))
            saved(app, board)
            store = RemoteBoardStore(ApiClient(server.base_url, server.token))
            card = next(item for item in store.load_state([])[1] if item.row.line_id == line)
            assert card.reviewed and card.current.minutes_each == 7.5
            assert card.location == "New"
        finally:
            page.close()


def test_board_to_invoice_partial_shipment_payment_and_pdf(app, shop, tmp_path, monkeypatch):
    import fitz

    from invoicing import packing_labels
    from master_qt import generated_files, invoice_documents

    errors = []
    monkeypatch.setattr(QMessageBox, "critical", lambda parent, title, message: errors.append(message))
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: QMessageBox.StandardButton.Cancel)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.No)
    monkeypatch.setattr(QMessageBox, "information", lambda *args: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(packing_labels, "downloads_folder", lambda: tmp_path / "Downloads")
    monkeypatch.setattr(generated_files, "downloads_folder", lambda: tmp_path / "Downloads")
    monkeypatch.setattr(generated_files.GeneratedFilesDialog, "show", lambda self: None)
    monkeypatch.setattr(invoice_documents, "complete_generated_files", lambda *args, **kwargs: None)
    document_store.setup_document_root(tmp_path / "Documents")
    line = shop.line_items[1].entity_id
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        window = MasterQtShell(session=WorkspaceSession(client, FULL_ACCESS, "Shop", local_server=server))
        window.resize(1000, 600)
        window.show()
        try:
            window.open_module("shop_board")
            board_page = window.stack.currentWidget()
            wait_for(app, lambda: not board_page.busy)
            board = board_page.board
            board.drop_card(line, board.card_by_id(line).current.station)
            saved(app, board)
            board.drop_card(line, "Complete")
            saved(app, board)
            board.drop_card(line, "Invoiced")
            next(b for b in board.invoice_dialog.buttons() if b.text() == "Open Invoice Builder").click()
            assert window.active_module_id == "invoicing"
            page = window.stack.currentWidget()

            def ready():
                wait_for(app, lambda: not page.busy and not board_page.busy)
                assert not errors

            ready()
            assert page.horizontalScrollBar().maximum() == 0
            assert page.quantity.value() == 9 and page.po_lines.currentRow() == 1
            assert not page.invoice.line_items and not client.invoice_summaries()
            page.quantity.setValue(3)
            page.add.click()
            ready()
            assert page.quantity.value() == 6 and page.invoice.total == 30
            page.new()
            assert page.invoice.total == 30
            page.save_button.click()
            ready()
            key = page.invoice.entity_id
            assert client.invoice(key).invoice_number.startswith("EX")
            assert board.card_by_id(line).row.quantity_invoiced == 3
            assert board.card_by_id(line).location == "Complete"
            page.load_invoice(key)
            ready()
            page.lines.selectRow(0)
            monkeypatch.setattr(QInputDialog, "getText", lambda *args, **kwargs: ("12.5", True))
            page.edit_price.click()
            page.save_button.click()
            ready()
            assert client.invoice(key).total == 37.5
            page.generate.click()
            ready()
            assert len(list((tmp_path / "Documents").rglob("*.pdf"))) == 1
            assert list((tmp_path / "Downloads" / "Open ERP - Invoices").glob("INVOICE *.pdf"))
            page.labels.click()
            ready()
            assert list((tmp_path / "Documents").rglob("PACKING LABELS */Label 001.png"))
            assert list((tmp_path / "Downloads").rglob("Label 001.png"))
            monkeypatch.setattr(QDialog, "exec", lambda dialog: QDialog.DialogCode.Accepted)
            page.gather.click()
            ready()
            packet, = (tmp_path / "Documents").rglob("* DOCUMENTS.pdf")
            report, = (tmp_path / "Documents").rglob("INVOICE *.pdf")
            labels, = (tmp_path / "Documents").rglob("PACKING LABELS *.pdf")
            with fitz.open(packet) as combined, fitz.open(labels) as slips, fitz.open(report) as invoice:
                assert len(combined) == len(slips) + len(invoice)
                assert combined[len(slips)].get_text() == invoice[0].get_text()
            page.record_payment("2026-12-15", "Cash", "")
            ready()
            assert client.invoice(key).payment_method == "Cash"
            page.attn.setText("New attention")
            page.save_button.click()
            ready()
            assert not client.invoice(key).attn
            page.attn.clear()
            page.record_payment("", "", "")
            ready()
            assert not client.invoice(key).paid_date
            page.start_invoice(shop.entity_id, line)
            ready()
            assert page.quantity.value() == 6
            page.load_invoice(key)
            ready()
            page.delete_action.trigger()
            ready()
            assert client.invoice(key) is not None
            monkeypatch.setattr(QInputDialog, "getText", lambda *args: ("DELETE", True))
            page.delete_action.trigger()
            ready()
            assert not client.invoice_summaries()
            assert board.card_by_id(line).row.quantity_invoiced == 0
            assert any((tmp_path / "shop_backups").iterdir())
        finally:
            monkeypatch.setattr(QMessageBox, "warning", lambda *args: QMessageBox.StandardButton.Discard)
            window.close()


def test_packing_labels_without_an_erp_folder_can_be_saved_on_this_pc(app, shop, tmp_path, monkeypatch):
    from invoicing import packing_labels
    from master_qt.invoice_builder import InvoiceBuilderPage

    invoice = Invoice(
        invoice_number="EX-2", purchase_order_id=shop.entity_id, customer=shop.customer,
        customer_po_number=shop.po_number,
    )
    invoice.add_line_item(shop.line_items[0].entity_id, "P-1", "A", 2, 10)
    InvoiceStore.save(invoice, as_new=True)
    local = tmp_path / "Labels" / "Shipment.pdf"
    local.parent.mkdir()
    messages = []
    monkeypatch.setattr(packing_labels, "downloads_folder", lambda: tmp_path / "Downloads")
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "information", lambda parent, title, text: messages.append(text))
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args, **kwargs: (str(local), "PDF"))

    with LocalApiServer() as server:
        page = InvoiceBuilderPage(ApiClient(server.base_url, server.token))
        try:
            page.load_invoice(invoice.entity_id)
            wait_for(app, lambda: not page.busy)
            page.labels.click()  # No document folder is set up, so the labels are saved here instead.
            wait_for(app, lambda: not page.busy)
        finally:
            page.close()

    assert sorted(path.name for path in local.parent.iterdir()) == ["Shipment", "Shipment.pdf"]
    assert [path.name for path in (local.parent / "Shipment").iterdir()] == ["Label 001.png"]
    assert messages[-1].startswith(f"Saved outside ERP: {local.parent / 'Shipment'}\nDownloads copy: ")
    batch, = (tmp_path / "Downloads" / "Open ERP - Packing Slips").iterdir()
    assert sorted(path.name for path in batch.iterdir()) == ["Label 001.png", "Packing Labels.pdf"]


def test_invoice_packets_keep_versions_and_reopen_without_the_source_files(app, shop, tmp_path, monkeypatch):
    from master_qt import generated_files
    from master_qt.invoice_builder import InvoiceBuilderPage
    from master_qt.widgets import RecordPicker

    root = document_store.setup_document_root(tmp_path / "ERP")
    source = ensure_part_build_folder_by_id(root, shop.line_items[0].part_build_id) / "drawing.pdf"
    invoice = Invoice(invoice_number="EX-1", purchase_order_id=shop.entity_id, customer=shop.customer)
    invoice.add_line_item(shop.line_items[0].entity_id, "P-1", "A", 1, 10)
    InvoiceStore.save(invoice, as_new=True)
    downloads = tmp_path / "Downloads"
    opened, dialogs = [], []
    monkeypatch.setattr(generated_files, "downloads_folder", lambda: downloads)
    monkeypatch.setattr(generated_files, "open_file", opened.append)
    monkeypatch.setattr(GeneratedFilesDialog, "show", lambda dialog: dialogs.append(dialog))
    monkeypatch.setattr(QDialog, "exec", lambda dialog: QDialog.DialogCode.Accepted)

    with LocalApiServer() as server:
        page = InvoiceBuilderPage(ApiClient(server.base_url, server.token))

        def ready():
            wait_for(app, lambda: not page.busy)

        try:
            assert not page.packets.isEnabled()
            page.load_invoice(invoice.entity_id)
            ready()
            page.packets.click()
            ready()
            assert "No saved packets" in page.notice.text()
            for label in ("First issue", "Corrected drawing"):
                with fitz.open() as pdf:
                    pdf.new_page().insert_text((72, 72), label)
                    pdf.save(source)
                page.gather.click()
                ready()
                assert opened[-1].parent == dialogs[-1].folder == downloads / "Open ERP - Document Packets"
                with fitz.open(opened[-1]) as packet:
                    assert len(packet) == 1 and packet[0].get_text().strip() == label
            first, second = opened
            assert first != second and len(list(downloads.rglob("*.pdf"))) == 2
            original = first.read_bytes()
            source.unlink()
            first.unlink()
            page.new()
            assert not page.packets.isEnabled()
            page.load_invoice(invoice.entity_id)
            ready()
            page.attn.setText("Unsaved change")
            assert page.packets.isEnabled() and not page.gather.isEnabled()
            listed = []

            def pick_first_issue(picker):
                assert picker.table.currentIndex().row() == 0
                listed.extend(picker.table.model().index(i, 1).data() for i in range(picker.model.rowCount()))
                picker.table.selectRow(1)
                picker.open_selected()
                return picker.result()

            monkeypatch.setattr(RecordPicker, "exec", pick_first_issue)
            page.packets.click()
            ready()
            assert listed == [second.name, first.name]
            assert len(opened) == 3 and opened[-1].read_bytes() == original
            assert not source.exists() and page.attn.text() == "Unsaved change"
        finally:
            page.close()


def test_invoice_uses_one_fresh_quantity_lookup_per_open_and_save(shop, monkeypatch):
    from master_qt.invoice_data import read_invoice, save_invoice

    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        requests = []
        request = client._request

        def track(method, path, **kwargs):
            if path.startswith("/v1/invoices/invoiced-quantit"):
                requests.append(path)
            return request(method, path, **kwargs)

        monkeypatch.setattr(client, "_request", track)
        data = read_invoice(client, po_id=shop.entity_id)
        assert requests == ["/v1/invoices/invoiced-quantities"]
        for line in shop.line_items:
            data.invoice.add_line_item(line.entity_id, "P-1", "A", quantity_invoiced=line.quantity, price_each=10)
        other = Invoice(invoice_number="EX-1", purchase_order_id=shop.entity_id, customer=shop.customer)
        other.add_line_item(shop.line_items[1].entity_id, "P-1", "A", quantity_invoiced=1, price_each=10)
        InvoiceStore.save(other, as_new=True)
        with pytest.raises(ValueError, match="would exceed"):
            save_invoice(client, data.invoice, "EX", baseline=None, allow_paid=False)
        assert requests == ["/v1/invoices/invoiced-quantities"] * 2


def test_invoice_line_descriptions_follow_source_lines_through_draft_and_reopen(app, shop):
    from master_qt.invoice_builder import InvoiceBuilderPage

    build = PartBuildStore.load(shop.line_items[0].part_build_id)
    build.description = "Mounting plate"
    PartBuildStore.save(build)
    shop.line_items[1].part_build_id = ""
    PurchaseOrderStore.save(shop)
    with LocalApiServer() as server:
        page = InvoiceBuilderPage(ApiClient(server.base_url, server.token))
        try:
            page.start_invoice(shop.entity_id, shop.line_items[1].entity_id)
            wait_for(app, lambda: not page.busy)
            assert page.po_lines.item(0, 7).text() == "Mounting plate"
            assert page.po_lines.item(1, 6).text() == "2099-01-01"
            assert page.po_lines.item(1, 7).toolTip() == "Mounting plate"
            page.po_lines.horizontalHeader().moveSection(7, 0)
            page.quantity.setValue(3)
            page.add.click()
            wait_for(app, lambda: not page.busy)
            assert page.lines.item(0, 6).text() == "Mounting plate"
            assert page.po_lines.item(1, 4).text() == "6" and page.invoice.total == 30
            page.session_restore(json.loads(json.dumps(page.session_draft())))
            assert page.lines.item(0, 6).toolTip() == "Mounting plate"
            page.save()
            wait_for(app, lambda: not page.busy)
            page.load_invoice(page.invoice.entity_id)
            wait_for(app, lambda: not page.busy)
            assert page.lines.item(0, 6).text() == "Mounting plate"
            page.data.order.line_items[1].revision = "B"
            page.render()
            assert page.lines.item(0, 6).text() == ""
        finally:
            page.close()


def test_unquoted_invoice_uses_build_and_refuses_stale_edits(app, shop, monkeypatch):
    from master_qt.invoice_builder import InvoiceBuilderPage

    errors = []
    monkeypatch.setattr(QMessageBox, "critical", lambda _, title, message: errors.append(message))
    monkeypatch.setattr(QDialog, "exec", lambda dialog: QDialog.DialogCode.Accepted)
    shop.line_items[0].unit_price = None
    PurchaseOrderStore.save(shop)
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        page = InvoiceBuilderPage(client)
        try:
            page.start_invoice(shop.entity_id, shop.line_items[0].entity_id)
            wait_for(app, lambda: not page.busy)
            page.quantity.setValue(2)
            page.add.click()
            wait_for(app, lambda: not page.busy)
            assert page.invoice.total > 0, errors
            page.save_button.click()
            wait_for(app, lambda: not page.busy)
            other = client.invoice(page.invoice.entity_id)
            other.attn = "Receiving"
            client.save_invoice(other)
            page.attn.setText("Accounts")
            page.save_button.click()
            wait_for(app, lambda: not page.busy)
            assert len(errors) == 1 and "Reopen" in errors[0]
            assert page.attn.text() == "Accounts"
            assert client.invoice(other.entity_id).attn == "Receiving"
        finally:
            page.close()


@pytest.mark.parametrize("late_edit", [False, True])
def test_invoice_draft_restores_incomplete_fields_and_preserves_original_baseline(app, shop, monkeypatch, late_edit):
    from master_qt.invoice_builder import InvoiceBuilderPage

    errors = []
    monkeypatch.setattr(QMessageBox, "critical", lambda _, title, message: errors.append(message))
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        page = InvoiceBuilderPage(client)
        try:
            page.start_invoice(shop.entity_id, shop.line_items[0].entity_id)
            wait_for(app, lambda: not page.busy)
            page.quantity.setValue(2)
            page.add.click()
            wait_for(app, lambda: not page.busy)
            page.save()
            wait_for(app, lambda: not page.busy)
            second = ApiClient(server.base_url, server.token)
            other = second.invoice(page.invoice.entity_id)
            other.attn = "Changed elsewhere"
            if late_edit:
                save = client.save_invoice

                def save_after_other(*args, **kwargs):
                    second.save_invoice(other)
                    return save(*args, **kwargs)

                monkeypatch.setattr(client, "save_invoice", save_after_other)
            else:
                second.save_invoice(other)

            page.attn.setText("Recovered attention")
            page.date.setText("2027-")
            page.scan.setText("partial scan")
            draft = json.loads(json.dumps(page.session_draft()))
            page.session_restore(draft)
            assert page.date.text() == "2027-"
            assert page.attn.text() == "Recovered attention"
            assert page.scan.text() == "partial scan"
            assert page.has_unsaved_changes()

            page.date.setText("2027-01-01")
            page.save()
            wait_for(app, lambda: not page.busy)
            assert len(errors) == 1 and "Reopen" in errors[0]
            assert client.invoice(other.entity_id) == other
            assert page.attn.text() == "Recovered attention" and page.has_unsaved_changes()
        finally:
            page.close()


def test_new_invoice_draft_keeps_selected_line_and_unadded_quantity(app, shop):
    from master_qt.invoice_builder import InvoiceBuilderPage

    with LocalApiServer() as server:
        page = InvoiceBuilderPage(ApiClient(server.base_url, server.token))
        try:
            page.start_invoice(shop.entity_id, shop.line_items[0].entity_id)
            wait_for(app, lambda: not page.busy)
            page.quantity.setValue(2)
            assert page.has_unsaved_changes()
            page.scan.setText("unfinished scan")
            draft = json.loads(json.dumps(page.session_draft()))
            page.session_restore(draft)
            assert page.data.order.entity_id == shop.entity_id
            assert page.po_lines.currentRow() == 0
            assert page.quantity.value() == 2
            assert page.scan.text() == "unfinished scan"
            assert not page.data.saved
            assert page.has_unsaved_changes()
            del draft["baseline"]
            with pytest.raises(KeyError):
                page.session_restore(draft)
            assert page.scan.text() == "unfinished scan"
        finally:
            page.close()


def test_mark_paid_records_the_payment_from_its_dialog(app, shop):
    from master_qt.invoice_builder import InvoiceBuilderPage

    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        page = InvoiceBuilderPage(client)
        try:
            page.start_invoice(shop.entity_id, shop.line_items[0].entity_id)
            wait_for(app, lambda: not page.busy)
            page.quantity.setValue(2)
            page.add.click()
            wait_for(app, lambda: not page.busy)
            page.save()
            wait_for(app, lambda: not page.busy)
            titles = []

            def press_ok():
                dialog = QApplication.activeModalWidget()
                titles.append(dialog.windowTitle())
                dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok).click()

            QTimer.singleShot(0, press_ok)
            page.mark_paid()
            wait_for(app, lambda: not page.busy)
            assert titles == ["Customer Payment"]
            today = QDate.currentDate().toString("yyyy-MM-dd")
            assert client.invoice(page.invoice.entity_id).paid_date == today
        finally:
            page.close()


def test_payment_upload_and_open_use_workspace_files_without_a_shared_drive(app, shop, tmp_path, monkeypatch):
    from master_qt.invoice_builder import InvoiceBuilderPage

    root = document_store.setup_document_root(tmp_path / "ERP")
    invoice = Invoice(invoice_number="EX-1", customer=shop.customer, purchase_order_id=shop.entity_id,
                      customer_po_number=shop.po_number)
    invoice.add_line_item(shop.line_items[0].entity_id, "P-1", "A", 2, 10)
    InvoiceStore.save(invoice, as_new=True)
    source = tmp_path / "remittance.pdf"
    source.write_bytes(b"%PDF remittance")
    monkeypatch.setattr(ApiClient, "document_root_setting", lambda *_: pytest.fail("Desktop folder lookup"))
    errors, opened = [], []
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: errors.append(args[2]))
    monkeypatch.setattr("master_qt.invoice_builder.open_local_or_alert", lambda _, title, path, what: opened.append(path))
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        page = InvoiceBuilderPage(client)
        try:
            page.load_invoice(invoice.entity_id)
            wait_for(app, lambda: not page.busy)
            page.record_payment("2026-12-15", "Cash", str(tmp_path / "invalid.csv"))
            wait_for(app, lambda: not page.busy)
            assert "PDF or image" in errors[0] and not client.invoice(invoice.entity_id).paid_date
            page.record_payment("2026-12-15", "Cash", str(source))
            wait_for(app, lambda: not page.busy)
            link = client.invoice(invoice.entity_id).payment_document
            assert link == "300 FINANCE/PAYMENTS/2026/2026-12-15 - EX-1 - remittance.pdf"
            page.open_doc.click()
            wait_for(app, lambda: not page.busy)
            assert opened[0].is_relative_to(tmp_path / "opened-files")
            assert opened[0].read_bytes() == source.read_bytes() == (root / link).read_bytes()
            source.unlink()
            page.record_payment("2026-12-15", "Bank transfer", link)
            wait_for(app, lambda: not page.busy)
            updated = client.invoice(invoice.entity_id)
            assert (updated.payment_method, updated.payment_document) == ("Bank transfer", link)
            page.record_payment("", "", "")
            wait_for(app, lambda: not page.busy)
            assert not client.invoice(invoice.entity_id).payment_document and (root / link).exists()
        finally:
            page.close()


def test_new_part_to_quote_order_traveler_and_scanned_invoice(app, shop, monkeypatch):
    from job_traveler.scanning import scan_payload
    from master_qt import part_builder

    monkeypatch.setattr(QMessageBox, "critical", lambda _, title, message: pytest.fail(f"{title}: {message}"))
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: QMessageBox.StandardButton.Discard)
    monkeypatch.setattr(QInputDialog, "getItem", lambda *args: ("Standard", True))
    from master_qt.part_dialogs import ExpenseDialog

    def fill_expense(dialog):
        dialog.name.setText("Stock")
        dialog.cost.setText("5")
        dialog.accept()
        return True

    monkeypatch.setattr(ExpenseDialog, "exec", fill_expense)
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        window = MasterQtShell(session=WorkspaceSession(client, FULL_ACCESS, "Shop", local_server=server))
        window.show()

        def open_page(name):
            assert window.open_module(name)
            page = window.stack.currentWidget()
            wait_for(app, lambda: not page.busy)
            return page

        try:
            parts = open_page("part_builder")
            parts.part_number.setText("New Part")
            parts.customer.setCurrentText("Example")
            parts.actions["Add Expense..."].click()
            wait_for(app, lambda: not parts.busy)
            parts.save_button.click()
            wait_for(app, lambda: not parts.busy)
            build = client.part_build(parts.build.entity_id)
            assert build.expense_lines[0].cost == 5
            quotes = open_page("quote_builder")
            quotes.actions["New Quote"].click()
            wait_for(app, lambda: not quotes.busy)
            assert quotes.quote is not None, quotes.notice.text()
            quotes.fields["quote_number"].setText("New Quote")
            quotes.stage(build)
            wait_for(app, lambda: not quotes.busy)
            quotes.quantity.setValue(7)
            quotes.actions["Add to Quote"].click()
            quotes.actions["Save"].click()
            wait_for(app, lambda: not quotes.busy)
            price = client.quote(quotes.quote.entity_id).line_items[0].price_each
            assert price > 0
            po = open_page("po_builder")
            po.actions["New PO"].click()
            po.po_number.setText("New PO")
            po.stage(build)
            po.quantity.setText("7")
            po.due_date.setText("2027-01-15")
            po.actions["Add to PO"].click()
            wait_for(app, lambda: not po.busy)
            po.actions["Save"].click()
            wait_for(app, lambda: not po.busy)
            order = client.purchase_order(po.purchase_order.entity_id)
            assert order.line_items[0].unit_price == price
            window._open_job(order.entity_id, order.line_items[0].entity_id)
            jobs = open_page("job_traveler")
            assert order.entity_id in jobs.summaries.values()
            jobs.actions["Create Traveler"].click()
            wait_for(app, lambda: not jobs.busy)
            assert jobs.line_review.job, jobs.review_status.text()
            invoices = open_page("invoicing")
            invoices.scan.setText(scan_payload(jobs.traveler.entity_id))
            invoices.scan_traveler()
            wait_for(app, lambda: not invoices.busy)
            assert invoices.quantity.value() == 7
            invoices.add.click()
            wait_for(app, lambda: not invoices.busy)
            invoices.save_button.click()
            wait_for(app, lambda: not invoices.busy)
            assert client.invoice(invoices.invoice.entity_id).total == round(price * 7, 2)
        finally:
            window.close()


def test_board_panel_lists_card_documents(app, shop, tmp_path, monkeypatch):
    line = shop.line_items[0].entity_id
    root = document_store.setup_document_root(tmp_path / "Documents")
    opened = []
    monkeypatch.setattr(ApiClient, "document_root_setting", lambda *_: pytest.fail("Desktop folder lookup"))
    monkeypatch.setattr(kanban_board, "open_file", opened.append)
    with LocalApiServer() as server:
        page, board = open_board(app, server)
        try:
            folder = ensure_part_build_folder_by_id(root, board.card_by_id(line).row.part_build_id) / "DRAWINGS"
            drawing = folder / "P-1 drawing.pdf"
            drawing.write_bytes(b"%PDF-1.4")
            board.read_only.setChecked(True)
            board.select(line)
            panel = board.panel
            panel.drawing.click()  # The lookup is still in flight.
            wait_for(app, lambda: not panel.busy)
            assert panel.document_list.count() == 1
            assert panel.document_list.item(0).text() == "Manufacturing Drawings · P-1 drawing.pdf"
            assert panel.document_list.item(0).toolTip() == drawing.relative_to(root).as_posix()
            assert panel.document_notes.text() == NO_TRAVELER
            assert panel.drawing.isEnabled() and not panel.traveler.isEnabled()
            copy, = opened
            assert copy.is_relative_to(opened_files.opened_files_home()) and copy.read_bytes() == drawing.read_bytes()

            drawing.write_bytes(b"%PDF-1.5")
            panel.open_document(DRAWINGS)
            wait_for(app, lambda: not panel.busy)
            assert opened == [copy] and "Reload" in board.undo_bar.text.text()
            traveler = folder.parent / "TRAVELER P-1 PO PO-1.pdf"
            traveler.write_bytes(b"%PDF-1.6")
            panel.reload_documents()
            wait_for(app, lambda: not panel.busy)
            assert panel.traveler.isEnabled() and panel.document_list.count() == 2
            panel.traveler.click()
            panel.document_list.itemDoubleClicked.emit(panel.document_list.item(0))
            wait_for(app, lambda: not panel.busy)
            assert [path.read_bytes() for path in opened] == [b"%PDF-1.4", b"%PDF-1.6", b"%PDF-1.5"]
            assert all(not path.is_relative_to(root) for path in opened)
            drawing.unlink()
            panel.drawing.click()
            wait_for(app, lambda: not panel.busy)
            assert len(opened) == 3 and "Could not open P-1 drawing.pdf" in board.undo_bar.text.text()
        finally:
            page.close()


def test_board_reload_discards_old_list_and_switching_cards_discards_late_download(app, shop, tmp_path, monkeypatch):
    first = shop.line_items[0]
    root = document_store.setup_document_root(tmp_path / "Documents")
    drawing = ensure_part_build_folder_by_id(root, first.part_build_id) / "DRAWINGS" / "print.pdf"
    drawing.write_bytes(b"old")
    other = ensure_revision_folder(root, "Acme", "BRKT", "B") / "DRAWINGS" / "print.pdf"
    other.write_bytes(b"bracket")
    opened = []
    monkeypatch.setattr(kanban_board, "open_file", opened.append)
    with LocalApiServer() as server:
        page, board = open_board(app, server)
        try:
            panel = board.panel
            board.select(first.entity_id)
            # Finish the first read without delivering its result to Qt until after Reload.
            panel.request.future.result(timeout=10)
            drawing.write_bytes(b"new")
            panel.reload_documents()
            panel.open_document(DRAWINGS)
            wait_for(app, lambda: not panel.busy)
            assert [path.read_bytes() for path in opened] == [b"new"]
            panel.drawing.click()
            board.select(next(card.row.line_id for card in board.cards if card.row.part_number == "BRKT"))
            panel.open_document(DRAWINGS)
            wait_for(app, lambda: not panel.busy)
            assert [path.read_bytes() for path in opened] == [b"new", b"bracket"]
            assert panel.document_list.item(0).toolTip() == other.relative_to(root).as_posix()
        finally:
            page.close()


def test_board_history_and_documents_fail_independently_without_a_desktop_fallback(app, shop, tmp_path, monkeypatch):
    line = shop.line_items[0]
    monkeypatch.setattr(ApiClient, "document_root_setting", lambda *_: pytest.fail("Desktop folder lookup"))
    with LocalApiServer() as server:
        page, board = open_board(app, server)
        try:
            panel = board.panel
            with monkeypatch.context() as patch:
                patch.setattr(board.client, "_features", frozenset({"generated-documents", "files"}))
                board.select(line.entity_id)
                wait_for(app, lambda: not panel.busy)
                assert "Update the Open ERP server" in panel.document_notes.text()
                assert panel.history.item(0).text() == "No board history yet."
            panel.reload_documents()
            wait_for(app, lambda: not panel.busy)
            assert "No document folder" in panel.document_notes.text()
            root = document_store.setup_document_root(tmp_path / "ERP")
            folder = ensure_part_build_folder_by_id(root, line.part_build_id)
            (folder / "P-1 BALLOONED.pdf").write_bytes(b"inspection drawing")

            def unavailable(*_):
                raise RuntimeError("History offline")

            monkeypatch.setattr(RemoteBoardStore, "history", unavailable)
            panel.reload_documents()
            wait_for(app, lambda: not panel.busy)
            assert panel.history.item(0).text() == "History offline"
            assert panel.drawing.isEnabled() and panel.document_list.item(0).text().startswith("Inspection Drawings")
        finally:
            page.close()


@pytest.mark.parametrize("module, page_type", [("master_schedule", MasterSchedulePage), ("shop_board", ShopBoardPage)])
def test_planning_layout_fits_minimum_shell_width(app, tmp_path, module, page_type):
    window = MasterQtShell(settings=QSettings(str(tmp_path / "layout.ini"), QSettings.Format.IniFormat))
    window.resize(1000, 600)
    window.show()
    try:
        assert window.open_module(module)
        app.processEvents()
        page = window.stack.currentWidget()
        assert isinstance(page, page_type)
        assert page.horizontalScrollBar().maximum() == 0
        window.resize(1400, 860)
        app.processEvents()
        assert page.verticalScrollBar().maximum() == 0
        assert not page.refresh_button.isEnabled()
        assert page.notice.text() == f"No workspace connected. {page.title} layout only."
    finally:
        window.close()
