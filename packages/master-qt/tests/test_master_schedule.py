import os
import time
from datetime import date

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QMimeData, QSettings, Qt
from PySide6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QInputDialog, QLabel, QLineEdit, QMessageBox, QTableWidget,
)

from crystal_ball.persistence import CrystalBallStore
from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from erp_api.client import ApiClient, RemoteBoardStore
from erp_api.local import LocalApiServer
from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore
from master_front_end.access import FULL_ACCESS
from master_qt import kanban_board
from master_qt.connection import WorkspaceSession
from master_qt.kanban_board import DRAWINGS, NO_TRAVELER, REVIEW_ROUTE
from master_qt.master_schedule import SCHEDULE_IDS, MasterSchedulePage, ShopBoardPage, colors_for, tree_items
from master_qt.shell import MasterQtShell
from master_schedule.board_model import BoardCard, STAGES
from master_schedule.calendar_view import INVOICE_DUE, PO_DUE, QUOTES
from master_schedule.schedule_model import InvoiceRef, ScheduleRow
from part_builder.folders import ensure_part_build_folder_by_id
from part_builder.part_model import OperationLine, PartBuild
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
        if time.monotonic() > deadline:
            pytest.fail("Master Schedule request did not finish")
        time.sleep(0.01)
    app.processEvents()


def cells(item, columns=SCHEDULE_IDS):
    return {column: item.text(index) for index, column in enumerate(columns)}


def test_server_workspace_hides_blankets_and_quotes(app, shop):
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        window = MasterQtShell(session=WorkspaceSession(client, FULL_ACCESS, "Test API"))
        window.show()
        try:
            assert window.open_module("master_schedule")
            page = window.stack.currentWidget()
            assert isinstance(page, MasterSchedulePage)
            wait_for(app, lambda: not page.busy and page.snapshot is not None)
            assert [page.tabs.isTabVisible(index) for index in range(page.tabs.count())] == [True, False, False, True]
            assert page.snapshot.quotes == []
            assert page.schedule_tree.topLevelItemCount() == 4
            assert page.open_invoice is None and page.board.open_invoice is None
            assert page.open_job is None and page.open_quote is None
            assert window.open_module("shop_board")
            shop_board = window.stack.currentWidget()
            assert isinstance(shop_board, ShopBoardPage)
            assert shop_board.board.isVisible() and shop_board.board.area.viewport().height() > 0
            assert shop_board.board.open_invoice is None and shop_board.board.open_job is None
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

            assert [action.text() for action in page.ribbon_menu().actions()] == ["(No additional settings yet)"]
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
    from master_qt import invoice_documents

    errors = []
    monkeypatch.setattr(QMessageBox, "critical", lambda parent, title, message: errors.append(message))
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: QMessageBox.StandardButton.Cancel)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.No)
    monkeypatch.setattr(QMessageBox, "information", lambda *args: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(packing_labels, "downloads_folder", lambda: tmp_path / "Downloads")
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
            page.labels.click()
            ready()
            assert list((tmp_path / "Downloads").rglob("Label 001.png"))
            packet = tmp_path / "packet.pdf"
            monkeypatch.setattr(QDialog, "exec", lambda dialog: QDialog.DialogCode.Accepted)
            monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(packet), "PDF"))
            page.gather.click()
            ready()
            with fitz.open(packet) as combined:
                assert combined.page_count >= 2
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
    with LocalApiServer() as server:
        page, board = open_board(app, server)
        try:
            folder = ensure_part_build_folder_by_id(root, board.card_by_id(line).row.part_build_id) / "DRAWINGS"
            folder.mkdir(exist_ok=True)
            drawing = folder / "P-1 drawing.pdf"
            drawing.write_bytes(b"%PDF-1.4")
            board.select(line)
            panel = board.panel
            wait_for(app, lambda: panel.document_list.count() == 1)
            assert panel.document_list.item(0).text() == "Manufacturing Drawings · P-1 drawing.pdf"
            assert panel.document_notes.text() == NO_TRAVELER
            assert panel.drawing.isEnabled() and not panel.traveler.isEnabled()
            opened = []
            monkeypatch.setattr(kanban_board, "open_file", opened.append)
            panel.open_document(DRAWINGS)
            assert [path.resolve() for path in opened] == [drawing.resolve()]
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
