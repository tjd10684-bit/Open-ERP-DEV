from datetime import date

from master_qt.kanban_board import (
    REVIEW_ROUTE, card_matches, drop_choices, finish_move, needs_invoice, po_groups, relocate_block,
)
from master_schedule.board_model import BoardCard, BoardStep
from master_schedule.schedule_model import InvoiceRef, ScheduleRow

TODAY = date(2026, 5, 4)


def make_card(location="New", completed=0, *, due="2026-05-06", **row_values) -> BoardCard:
    row = ScheduleRow("line", "po", "PO-1", "Example", "P-1", "A", 5, due, **row_values)
    steps = [BoardStep(station, op, op, 5, index < completed, (index + 1) * 10)
             for index, (station, op) in enumerate((("Saw", "Saw"), ("Mill", "Mill"), ("Deburr", "Deburr")))]
    return BoardCard(row, location, steps=steps, reviewed=True)


def test_drop_on_next_work_center_finishes_one_operation():
    moves, reason = drop_choices(make_card("Saw"), "Mill")
    assert reason == ""
    assert [(move.kind, move.through, move.finished, move.label) for move in moves] == [
        ("advance", None, 1, "Finish Op 10 and move to Mill"),
    ]


def test_drop_farther_along_offers_finishing_through_before_moving_only():
    moves, _reason = drop_choices(make_card("Saw"), "Deburr")
    assert [(move.kind, move.through, move.finished, move.label) for move in moves] == [
        ("advance", 1, 2, "Finish Ops 10–20 and move to Deburr"),
        ("relocate", None, 0, "Move to Deburr without finishing"),
    ]
    finish_all = finish_move(make_card("Saw"), 2)
    assert (finish_all.station, finish_all.finished) == ("Complete", 3)


def test_drop_on_current_operation_starts_it_and_never_finishes_away_from_it():
    card = make_card("New")
    moves, _reason = drop_choices(card, "Saw")
    assert [(move.kind, move.finished, move.label) for move in moves] == [("advance", 0, "Start Op 10 at Saw")]
    # The card is not at Saw yet, so dropping on Mill only moves it.
    assert [move.kind for move in drop_choices(card, "Mill")[0]] == ["relocate"]
    assert finish_move(card, 1) is None


def test_hand_counts_follow_finished_operations_and_only_the_last_inspection():
    card = make_card("New")
    card.steps = [
        BoardStep("Cutting", "Saw Cut", "", 1), BoardStep("Inspection", "First article", "", 1),
        BoardStep("Mill", "Mill", "", 1), BoardStep("QC", "Inspect", "", 1),
        BoardStep("Pack", "Pack", "", 1),
    ]
    assert card.production_count_steps(finish_move(card).finished) == (False, False)
    card.location = "Cutting"
    finish, relocate = drop_choices(card, "Mill")[0]
    assert card.production_count_steps(relocate.finished) == (False, False)
    assert card.production_count_steps(finish.finished) == (True, False)
    assert card.production_count_steps(finish_move(card, 3).finished) == (True, True)


def test_refused_drops_explain_why():
    assert drop_choices(make_card("New"), "Complete") == ([], "Finish the route before moving to Complete.")
    assert relocate_block(make_card("Mill", 1), "New") == (
        "New means no operations are finished. Reopen the finished operations first."
    )
    assert relocate_block(make_card("Complete", 3), "Delivered") == (
        "Delivered needs saved invoices covering the full ordered quantity."
    )
    assert relocate_block(make_card("Complete", 3, is_component_job=True), "Delivered").startswith("Component jobs")
    unreviewed = BoardCard(make_card().row, steps=[BoardStep("", "Mill", "Mill", None)])
    assert drop_choices(unreviewed, "Mill") == ([], REVIEW_ROUTE)


def test_only_missing_invoices_keep_a_finished_card_out_of_invoiced():
    done = make_card("Complete", 3)
    assert drop_choices(done, "Invoiced") == ([], "Invoiced needs saved invoices covering the full ordered quantity.")
    assert needs_invoice(done, "Invoiced") and needs_invoice(done, "Delivered")
    # Other refusals explain themselves instead of prompting for an invoice.
    assert not needs_invoice(make_card("Mill", 1), "Invoiced")
    component = make_card("Complete", 3, is_component_job=True)
    assert not needs_invoice(component, "Invoiced")
    assert relocate_block(component, "Invoiced") == (
        "Component jobs are not customer PO lines and cannot be marked Invoiced."
    )
    invoice = InvoiceRef("inv", "INV-1", "2026-05-01", "Net 30", "", 5, 10.0)
    covered = make_card("Complete", 3, invoices=[invoice])
    assert not needs_invoice(covered, "Invoiced")
    assert [move.label for move in drop_choices(covered, "Invoiced")[0]] == ["Move to Invoiced without finishing"]


def test_po_groups_gather_customer_lines_where_the_first_one_is():
    def card(line_id, order, **row_values):
        return BoardCard(ScheduleRow(line_id, order, order, "Example", "P-1", "A", 5, "2026-05-06", **row_values),
                         "Complete")

    cards = [card("a1", "A"), card("b1", "B"), card("c1", "A", is_component_job=True), card("a2", "A")]
    assert [[card.row.line_id for card in group] for group in po_groups(cards)] == [["a1", "a2"], ["b1"], ["c1"]]


def test_filters_skip_finished_cards():
    assert card_matches(make_card(due="2026-05-01"), "Late", TODAY)
    assert not card_matches(make_card("Complete", 3, due="2026-05-01"), "Late", TODAY)
    assert card_matches(make_card(due="2026-05-11"), "Due this week", TODAY)
    assert not card_matches(make_card(due="2026-05-12"), "Due this week", TODAY)
