import tkinter as tk
from decimal import Decimal

import fitz
import pytest

from qms_common import database
from qms_common.company_profile import CompanyProfile
from qms_common.theme import LIGHT, apply_theme
from quote_builder.gui import QuoteBuilderFrame
from quote_builder.history import list_history
from quote_builder.persistence import QuoteSettingsStore, QuoteStore, ensure_schema
from quote_builder.quote_model import Quote, QuoteLineItem
from quote_builder.report_generator import generate_report


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = database.create_database_file(tmp_path / "erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return path


def priced(part, quantity=5, price=10.0):
    return QuoteLineItem(part_number=part, revision="A", quantity=quantity, price_each=price,
                         extended_price=price * quantity)


def no_quote(part, reason, quantity=5):
    line = priced(part, quantity)
    line.override_price("0.00", reason)
    return line


def test_zero_override_marks_no_quote_with_reason_and_other_prices_clear_it():
    line = priced("P-1")
    assert not line.is_no_quote
    line.override_price("0.00", "  Needs a model we do not have  ")
    assert line.is_no_quote and line.no_quote_reason == "Needs a model we do not have"
    assert line.extended_price == 0
    line.override_price("12.50", "ignored")
    assert not line.is_no_quote and line.no_quote_reason == ""
    line.override_price("0", "Again")
    line.restore_price()
    assert not line.is_no_quote and line.no_quote_reason == "" and line.price_each == 10.0
    assert not QuoteLineItem(part_number="P-2").is_no_quote


def test_reason_survives_save_load_and_session_dictionary(selected_database):
    quote = Quote(quote_number="Q-1", customer="Acme", line_items=[priced("P-1"), no_quote("P-2", "Out of scope")])
    entity_id = QuoteStore.save(quote)
    loaded = QuoteStore.load(entity_id)
    assert [line.no_quote_reason for line in loaded.line_items] == ["", "Out of scope"]
    assert loaded.line_items[1].is_no_quote
    assert Quote.from_dict(loaded.to_dict()).line_items[1].no_quote_reason == "Out of scope"


def test_existing_database_gains_the_reason_column(selected_database):
    QuoteStore.save(Quote(quote_number="Q-1", line_items=[priced("P-1")]))
    with database.open_connection() as connection:
        connection.execute("ALTER TABLE quote_line_items DROP COLUMN no_quote_reason")
        ensure_schema(connection)
    assert QuoteStore.list_summaries()
    loaded = QuoteStore.load(QuoteStore.list_summaries()[0]["id"])
    assert loaded.line_items[0].no_quote_reason == ""


def test_no_quote_lines_never_become_prices_or_history(selected_database):
    QuoteStore.save(Quote(quote_number="Q-1", customer="Acme", line_items=[no_quote("P-1", "Declined")]))
    assert QuoteStore.find_line_item("Acme", "P-1", "A", 5) is None
    assert list_history("P-1") == []
    QuoteStore.save(Quote(quote_number="Q-2", customer="Acme", line_items=[priced("P-1")]), as_new=True)
    assert QuoteStore.find_line_item("Acme", "P-1", "A", 5)["quote_number"] == "Q-2"
    assert len(list_history("P-1")) == 1


def test_pdf_shows_no_quote_message_and_a_matching_reason_table_on_its_own_page(selected_database, tmp_path):
    quote = Quote(quote_number="Q-9", line_items=[
        priced("P-1"), no_quote("P-2", "Customer drawing is missing"), priced("P-3"),
        no_quote("P-4", "Quantity is below our minimum"),
    ])
    path = generate_report(quote, tmp_path / "no-quote.pdf", CompanyProfile())
    with fitz.open(path) as pdf:
        assert len(pdf) == 2
        quote_page, reason_page = pdf[0], pdf[1]
        text = " ".join(quote_page.get_text().split())
        assert "No Quote - see reason (2)" in text and "No Quote - see reason (4)" in text
        assert "No Quote Reason" not in text and "Customer drawing is missing" not in text
        reason_text = " ".join(reason_page.get_text().split())
        assert "No Quote Reason" in reason_text
        assert "P-2 - A (line 2)" in reason_text and "Customer drawing is missing" in reason_text
        assert "Quantity is below our minimum" in reason_text
        assert "$" not in reason_text
        quote_table = quote_page.find_tables().tables[0]
        reason_table = reason_page.find_tables().tables[0]
        assert reason_table.bbox[0] == pytest.approx(quote_table.bbox[0], abs=0.6)
        assert reason_table.bbox[2] == pytest.approx(quote_table.bbox[2], abs=0.6)
        first_widths = [cell[2] - cell[0] for cell in quote_table.rows[0].cells if cell]
        reason_widths = [cell[2] - cell[0] for cell in reason_table.rows[0].cells if cell]
        assert len(reason_widths) == 2
        assert reason_widths[0] == pytest.approx(first_widths[0], abs=0.6)
        for page in pdf:
            assert "Lead time: 4 weeks" in page.get_text()


@pytest.mark.parametrize("closing", ["", "Precision you can count on."])
@pytest.mark.parametrize("line_count", [3, 24, 30, 36, 45, 60])
def test_reasons_start_on_a_fresh_page_after_the_quote_without_blank_pages(
        selected_database, tmp_path, line_count, closing):
    QuoteSettingsStore.save_settings(0.5, closing)
    lines = [priced(f"PART-{index}") for index in range(line_count)]
    lines[line_count // 2] = no_quote(f"PART-{line_count // 2}", "Out of scope")
    path = generate_report(Quote(quote_number="Q-11", line_items=lines), tmp_path / "flow.pdf", CompanyProfile())
    with fitz.open(path) as pdf:
        texts = ["".join(page.get_text() for _ in (0,)) for page in pdf]
        reason_pages = [index for index, text in enumerate(texts) if "No Quote Reason" in text]
        assert reason_pages == [len(pdf) - 1] and len(pdf) >= 2
        assert "$" not in texts[-1]
        assert all("$" in text for text in texts[:-1])
        assert all("Lead time:" in text for text in texts)


def test_pdf_without_no_quote_lines_has_one_table(selected_database, tmp_path):
    quote = Quote(quote_number="Q-10", line_items=[priced("P-1"), priced("P-2")])
    path = generate_report(quote, tmp_path / "plain.pdf", CompanyProfile())
    with fitz.open(path) as pdf:
        text = pdf[0].get_text()
        assert len(pdf) == 1 and "No Quote" not in text and len(pdf[0].find_tables().tables) == 1


@pytest.fixture
def frame(selected_database):
    root = tk.Tk()
    root.withdraw()
    apply_theme(root, LIGHT)
    screen = QuoteBuilderFrame(root)
    screen.pack(fill="both", expand=True)
    root.update()
    yield screen
    root.destroy()


def answer(monkeypatch, *replies):
    asked = []
    queue = iter(replies)
    monkeypatch.setattr("quote_builder.gui.simpledialog.askstring",
                        lambda title, prompt, **kwargs: asked.append((title, prompt)) or next(queue))
    return asked


def test_zero_override_asks_for_a_reason_and_shows_it(frame, monkeypatch):
    frame.quote.line_items = [priced("P-1"), priced("P-2")]
    frame._refresh_line_items()
    frame.line_items_tree.selection_set("1")
    asked = answer(monkeypatch, "0.00", "Cannot hold the tolerance")

    frame._override_price()

    assert [title for title, _ in asked] == ["Override Price", "No Quote Reason"]
    assert "line 2" in asked[1][1]
    line = frame.quote.line_items[1]
    assert line.is_no_quote and line.no_quote_reason == "Cannot hold the tolerance"
    values = frame.line_items_tree.item("1", "values")
    assert values[5] == "No Quote" and values[6] == "Cannot hold the tolerance"


def test_cancelling_the_reason_leaves_the_price_alone(frame, monkeypatch):
    frame.quote.line_items = [priced("P-1")]
    frame._refresh_line_items()
    frame.line_items_tree.selection_set("0")
    answer(monkeypatch, "0", None)

    frame._override_price()

    assert frame.quote.line_items[0].price_each == 10.0 and not frame.quote.line_items[0].price_overridden


def test_nonzero_override_does_not_ask_for_a_reason(frame, monkeypatch):
    frame.quote.line_items = [priced("P-1")]
    frame._refresh_line_items()
    frame.line_items_tree.selection_set("0")
    asked = answer(monkeypatch, "12.34")

    frame._override_price()

    assert len(asked) == 1 and frame.quote.line_items[0].price_each == pytest.approx(12.34)
    assert Decimal(str(frame.quote.line_items[0].price_each)) == Decimal("12.34")
