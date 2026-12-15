"""Customer-facing quote layout and reusable salesperson settings."""

import tkinter as tk

import fitz
import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from qms_common import database
from qms_common.company_profile import CompanyProfile
from employee_registry.persistence import Employee, EmployeeStore
from quote_builder.app import add_menu
from quote_builder.persistence import DEFAULT_CLOSING_MESSAGES as QUOTE_TAGLINES, QuoteSettingsStore, QuoteStore
from quote_builder.quote_model import Quote, QuoteLineItem
from quote_builder.report_generator import generate_report


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = database.create_database_file(tmp_path / "erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return path


def test_sales_contact_migrates_and_preserves_rounding(selected_database):
    with database.open_connection() as connection:
        connection.execute(
            "CREATE TABLE quote_builder_settings (id INTEGER PRIMARY KEY, rounding_increment REAL)"
        )
        connection.execute("INSERT INTO quote_builder_settings VALUES (1, 0.25)")
    assert not any(QuoteSettingsStore.get_sales_contact().values())
    QuoteSettingsStore.save_sales_contact(
        sales_name=" Alex Smith ", sales_address="100 Shop Street\nErie, PA 16501",
        sales_phone="555-0100", sales_email="alex@example.com",
    )
    assert QuoteSettingsStore.get_rounding_increment() == 0.25
    QuoteSettingsStore.save_rounding_increment(1.0)
    assert QuoteSettingsStore.get_sales_contact()["sales_name"] == "Alex Smith"
    assert QuoteSettingsStore.get_closing_messages() == QUOTE_TAGLINES


def test_closing_settings_preserve_other_preferences_and_empty_list(selected_database):
    assert QuoteSettingsStore.get_closing_messages() == QUOTE_TAGLINES
    employee = Employee(name="Sales")
    EmployeeStore.save(employee)
    QuoteStore.save(Quote(salesperson_id=employee.entity_id))
    QuoteSettingsStore.save_settings(0.25, "  Custom first  \n\n Custom second \n")
    assert QuoteSettingsStore.get_closing_messages() == ("Custom first", "Custom second")
    assert QuoteSettingsStore.get_rounding_increment() == 0.25
    assert QuoteSettingsStore.get_default_salesperson_id() == employee.entity_id
    QuoteSettingsStore.save_rounding_increment(1.0)
    assert QuoteSettingsStore.get_closing_messages() == ("Custom first", "Custom second")
    QuoteSettingsStore.save_settings(1.0, " \n\t\n")
    assert QuoteSettingsStore.get_closing_messages() == ()
    QuoteStore.save(Quote())
    assert QuoteSettingsStore.get_closing_messages() == ()


@pytest.mark.parametrize("invalid", [0, -1, 0.001, float("nan"), float("inf")])
def test_invalid_settings_do_not_replace_messages(selected_database, invalid):
    QuoteSettingsStore.save_settings(0.5, "Keep this")
    with pytest.raises(ValueError, match="Rounding Increment"):
        QuoteSettingsStore.save_settings(invalid, "Do not save")
    assert QuoteSettingsStore.get_closing_messages() == ("Keep this",)
    assert QuoteSettingsStore.get_rounding_increment() == 0.5


@pytest.mark.parametrize("messages", ["", "Care & precision <always>.", "A considered response. " * 15])
def test_custom_closing_is_plain_text_or_omitted(selected_database, tmp_path, monkeypatch, messages):
    QuoteSettingsStore.save_settings(0.5, messages)
    choices = []

    def pick(options):
        choices.append(options)
        return options[0]

    monkeypatch.setattr("quote_builder.report_generator.choice", pick)
    quote = Quote(line_items=[QuoteLineItem(part_number="P-1")])
    path = generate_report(quote, tmp_path / "custom.pdf", CompanyProfile())
    with fitz.open(path) as pdf:
        assert len(pdf) == 1
        text = pdf[0].get_text()
        assert not any(default in text for default in QUOTE_TAGLINES)
        assert " ".join(messages.split()) in " ".join(text.split())
        assert "Lead time: 4 weeks" in text
        assert "Call or email for expedited delivery" in text
        if messages:
            assert choices == [(messages.strip(),)]
            message = pdf[0].search_for(messages.split(".")[0])[0]
            assert message.y0 > pdf[0].search_for("P-1")[0].y1
            assert message.y1 < pdf[0].search_for("Lead time:")[0].y0
        else:
            assert choices == []


def test_settings_editor_save_cancel_and_error(selected_database, monkeypatch):
    from quote_builder.gui import _QuoteSettingsDialog

    root = tk.Tk()
    root.withdraw()
    errors = []
    monkeypatch.setattr("quote_builder.gui.messagebox.showerror", lambda *a, **k: errors.append(a))
    monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self: None)
    try:
        editor = _QuoteSettingsDialog(root, 0.5, QuoteSettingsStore.get_closing_messages())
        assert editor.closing_messages.get("1.0", "end-1c") == "\n".join(QUOTE_TAGLINES)
        assert not editor._dialog.bind("<Return>")
        editor.closing_messages.delete("1.0", tk.END)
        editor.closing_messages.insert("1.0", "Our own words\nAnother choice")
        editor.rounding_increment.delete(0, tk.END)
        editor.rounding_increment.insert(0, "bad")
        editor._save()
        assert errors and editor._dialog.winfo_exists()
        assert QuoteSettingsStore.get_closing_messages() == QUOTE_TAGLINES
        editor.rounding_increment.delete(0, tk.END)
        editor.rounding_increment.insert(0, "0.25")
        editor._save()
        assert editor.result == 0.25
        assert QuoteSettingsStore.get_closing_messages() == ("Our own words", "Another choice")
        cancelled = _QuoteSettingsDialog(root, 0.25, QuoteSettingsStore.get_closing_messages())
        cancelled.closing_messages.delete("1.0", tk.END)
        cancelled._dialog.destroy()
        assert cancelled.result is None
        assert QuoteSettingsStore.get_closing_messages() == ("Our own words", "Another choice")
    finally:
        root.destroy()


def test_quote_has_salesperson_letterhead_and_letter_address(selected_database, tmp_path):
    employee = Employee(name="Alex & Smith", work_cell_phone="555-0199", work_email="alex@example.com",
                        cell_phone="PERSONAL-CELL", email="personal@example.com")
    EmployeeStore.save(employee)
    CustomerStore.save(Customer(
        name="Acme & Sons", street_address="100 Example Lane", city="Sampleton",
        state="EX", zip_code="00000",
    ))
    quote = Quote(
        quote_number="Q-100", customer="Acme & Sons", customer_code="INTERNAL-ONLY",
        requested_by="Linda <Buyer>", date_requested="2026-10-20",
        salesperson_id=employee.entity_id,
        line_items=[
            QuoteLineItem(part_number="P-100", revision="0", quantity=18, price_each=15, extended_price=270),
            QuoteLineItem(part_number="P-100", revision="0", quantity=36, price_each=14, extended_price=504),
            QuoteLineItem(part_number="P-100", revision="B", quantity=12, price_each=18.5, extended_price=222),
            QuoteLineItem(part_number="P-200", quantity=6, price_each=26.5, extended_price=159),
        ],
    )
    path = generate_report(quote, tmp_path / "quote.pdf", CompanyProfile(
        address="100 Shop Street\nErie, PA 16501", phone="555-0100", email="not-sales@example.com",
    ))
    with fitz.open(path) as pdf:
        assert len(pdf) == 1
        text = pdf[0].get_text()
        for value in ("Alex & Smith", "alex@example.com", "100 Shop Street", "555-0100",
                      "To:", "Acme & Sons", "Linda <Buyer>", "100 Example Lane",
                      "Sampleton, EX 00000", "P-100 - B", "$270.00", "$504.00", "$222.00",
                      "$159.00", "555-0199"):
            assert value in text
        assert text.count("P-100 - 0") == 1
        assert "INTERNAL-ONLY" not in text
        assert "Cust Code" not in text
        assert "Revision" not in text
        assert "P-200 -" not in text
        assert "not-sales@example.com" not in text
        assert "PERSONAL-CELL" not in text
        assert "personal@example.com" not in text
        assert "Total" not in text
        assert "$1,155.00" not in text
        assert pdf[0].search_for("To:")[0].x0 == pytest.approx(pdf[0].search_for("Acme & Sons")[0].x0)


def test_quote_without_registered_customer_or_salesperson(selected_database, tmp_path):
    quote = Quote(customer="Walk-in", requested_by="Buyer", line_items=[
        QuoteLineItem(part_number="P-1", quantity=1, price_each=10, extended_price=10),
    ])
    path = generate_report(quote, tmp_path / "walk-in.pdf", CompanyProfile())
    with fitz.open(path) as pdf:
        text = pdf[0].get_text()
        assert "Walk-in" in text
        assert "Buyer" in text


def test_employee_ribbon_opens_registry(selected_database, monkeypatch):
    root = tk.Tk()
    root.withdraw()
    registry_store = object()
    opened = []
    monkeypatch.setattr("quote_builder.app.show_registry", lambda parent, store=None: opened.append((parent, store)))
    try:
        for store in (None, registry_store):
            menu = tk.Menu(root)
            add_menu(menu, root, employee_registry_store=store)
            submenu = root.nametowidget(menu.entrycget(menu.index("end"), "menu"))
            assert submenu.entrycget(0, "label") == "Employee Registry..."
            submenu.invoke(0)
        assert opened == [(root, None), (root, registry_store)]
    finally:
        root.destroy()


def test_blank_cell_has_no_line_and_profile_updates_are_live(selected_database, tmp_path):
    QuoteSettingsStore.save_sales_contact(
        sales_name="Old contact", sales_address="Old mailing address",
        sales_phone="Old phone", sales_email="old@example.com",
    )
    employee = Employee(name="Sales Person", work_email="sales@example.com",
                        cell_phone="PERSONAL-CELL", email="personal@example.com")
    EmployeeStore.save(employee)
    quote = Quote(salesperson_id=employee.entity_id, line_items=[
        QuoteLineItem(part_number="P-1", quantity=1, price_each=10, extended_price=10),
    ])
    company = CompanyProfile(address="Company Mailing Address", phone="Main Phone")
    path = generate_report(quote, tmp_path / "first.pdf", company)
    with fitz.open(path) as pdf:
        page = pdf[0]
        name = page.search_for("Sales Person")[0]
        address = page.search_for("Company Mailing Address")[0]
        phone = page.search_for("Main Phone")[0]
        email = page.search_for("sales@example.com")[0]
        assert "Old contact" not in page.get_text()
        assert "Old mailing address" not in page.get_text()
        assert email.y0 - phone.y0 == pytest.approx(phone.y0 - address.y0, abs=0.1)
        assert phone.y0 - address.y0 == pytest.approx(address.y0 - name.y0, abs=0.1)
    employee.work_email = "updated@example.com"
    employee.work_cell_phone = "Cell Phone"
    EmployeeStore.save(employee)
    path = generate_report(quote, tmp_path / "updated.pdf", company)
    with fitz.open(path) as pdf:
        text = pdf[0].get_text()
        assert "updated@example.com" in text
        assert "Cell Phone" in text
        assert "sales@example.com" not in text
        assert "personal@example.com" not in text
        assert "PERSONAL-CELL" not in text


def test_salesperson_persists_and_inactive_cannot_be_new_assignment(selected_database):
    employee = Employee(name="Sales")
    EmployeeStore.save(employee)
    quote = Quote(quote_number="Q1", salesperson_id=employee.entity_id)
    QuoteStore.save(quote)
    assert QuoteStore.load(quote.entity_id).salesperson_id == employee.entity_id
    assert QuoteSettingsStore.get_default_salesperson_id() == employee.entity_id
    assert Quote.from_dict(quote.to_dict()).salesperson_id == employee.entity_id
    assert Quote.from_dict({}).salesperson_id == ""
    employee.active = False
    EmployeeStore.save(employee)
    QuoteStore.save(quote)
    assert QuoteSettingsStore.get_default_salesperson_id() == ""
    with pytest.raises(ValueError, match="active employee"):
        QuoteStore.save(Quote(salesperson_id=employee.entity_id))
    with pytest.raises(ValueError, match="no longer exists"):
        QuoteStore.save(Quote(salesperson_id="missing"))


@pytest.mark.parametrize("line_count, expected_pages", [(3, 1), (45, 2), (70, 3)])
def test_every_page_is_labeled_with_the_quote_number_and_page_count(
        selected_database, tmp_path, line_count, expected_pages):
    quote = Quote(quote_number="Q-1234", line_items=[
        QuoteLineItem(part_number=f"PART-{index}", quantity=1, price_each=10, extended_price=10)
        for index in range(line_count)
    ])
    path = generate_report(quote, tmp_path / "numbered.pdf", CompanyProfile())
    with fitz.open(path) as pdf:
        assert len(pdf) == expected_pages
        for number, page in enumerate(pdf, 1):
            label = f"Q-1234 pg {number}/{expected_pages}"
            found = page.search_for(label)
            assert len(found) == 1
            # Top right, inside the margin and clear of everything else on the page.
            assert found[0].y0 < 30 and found[0].x1 == pytest.approx(page.rect.width - 43.2, abs=0.6)
            others = [word for word in page.get_text("words") if word[1] > found[0].y1 - 1]
            assert min(word[1] for word in others) > found[0].y1


def test_no_quote_reasons_page_carries_the_same_page_label(selected_database, tmp_path):
    line = QuoteLineItem(part_number="P-2", quantity=1, price_each=10, extended_price=10)
    line.override_price("0.00", "Out of scope")
    quote = Quote(quote_number="Q-77", line_items=[QuoteLineItem(part_number="P-1"), line])
    path = generate_report(quote, tmp_path / "reasons.pdf", CompanyProfile())
    with fitz.open(path) as pdf:
        assert [bool(page.search_for(f"Q-77 pg {n}/2")) for n, page in enumerate(pdf, 1)] == [True, True]


def test_unnumbered_quote_still_gets_a_page_label(selected_database, tmp_path):
    quote = Quote(line_items=[QuoteLineItem(part_number="P-1")])
    path = generate_report(quote, tmp_path / "blank-number.pdf", CompanyProfile())
    with fitz.open(path) as pdf:
        assert pdf[0].search_for("Quote pg 1/1")


def test_missing_salesperson_report_is_explicit(selected_database, tmp_path):
    quote = Quote(salesperson_id="missing", line_items=[QuoteLineItem(part_number="P-1")])
    with pytest.raises(ValueError, match="salesperson is missing"):
        generate_report(quote, tmp_path / "missing.pdf", CompanyProfile())
    assert not (tmp_path / "missing.pdf").exists()


@pytest.mark.parametrize("line_count", [1, 8, 28, 36, 80])
def test_footer_and_random_closing_do_not_overlap_quote(selected_database, tmp_path, monkeypatch, line_count):
    selected = []

    def pick(taglines):
        selected.append(taglines)
        return taglines[0]

    monkeypatch.setattr("quote_builder.report_generator.choice", pick)
    quote = Quote(lead_time_weeks=6, line_items=[
        QuoteLineItem(part_number=f"PART-{index}", quantity=1, price_each=10, extended_price=10)
        for index in range(line_count)
    ])
    path = generate_report(quote, tmp_path / "footer.pdf", CompanyProfile())
    assert len(QUOTE_TAGLINES) == len(set(QUOTE_TAGLINES)) == 15
    assert selected == [QUOTE_TAGLINES]
    with fitz.open(path) as pdf:
        all_text = "".join(page.get_text() for page in pdf)
        assert all_text.count(QUOTE_TAGLINES[0]) == 1
        for page in pdf:
            footer = page.search_for("Lead time: 6 weeks")[0]
            expedite = page.search_for("Call or email for expedited delivery")[0]
            assert footer.x0 == pytest.approx(43.2, abs=0.1)
            assert footer.y0 > 720
            assert expedite.y0 > footer.y1
            for word in page.get_text("words"):
                if word[1] < footer.y0:
                    assert word[3] < footer.y0 - 10
        last = pdf[-1]
        message = last.search_for(QUOTE_TAGLINES[0])[0]
        assert "Total" not in all_text
        prices = last.search_for("$10.00")
        if prices:
            assert message.y0 > prices[-1].y1
        assert message.y1 < last.search_for("Lead time: 6 weeks")[0].y0 - 10
        assert all(f"PART-{index}" in all_text for index in range(line_count))


def test_tagline_is_selected_again_each_generation(selected_database, tmp_path, monkeypatch):
    choices = iter(QUOTE_TAGLINES[:2])
    monkeypatch.setattr("quote_builder.report_generator.choice", lambda _options: next(choices))
    quote = Quote(lead_time_weeks=1, line_items=[QuoteLineItem(part_number="P-1")])
    for index in range(2):
        path = generate_report(quote, tmp_path / f"quote-{index}.pdf", CompanyProfile())
        with fitz.open(path) as pdf:
            text = "".join(page.get_text() for page in pdf)
            assert QUOTE_TAGLINES[index] in text
            assert "Lead time: 1 week\n" in text


@pytest.mark.parametrize("weeks", [0, -1, 1.5, True, "4"])
def test_invalid_lead_time_is_rejected(selected_database, tmp_path, weeks):
    quote = Quote(lead_time_weeks=weeks, line_items=[QuoteLineItem(part_number="P-1")])
    with pytest.raises(ValueError, match="whole number"):
        QuoteStore.save(quote)
    with pytest.raises(ValueError, match="whole number"):
        generate_report(quote, tmp_path / "invalid.pdf", CompanyProfile())
