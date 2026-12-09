"""Session timeout: unattended save and draft recovery for Quote Builder."""

import json
import tkinter as tk
from tkinter import ttk

import pytest

from qms_common import database as suite_database
from qms_common.database import create_database_file
from qms_common.session import autosave, find_participants, is_participant
from qms_common.theme import DARK, LIGHT, PALETTES, apply_theme
from quote_builder.gui import QuoteBuilderFrame
from quote_builder.persistence import QuoteStore
from quote_builder.quote_model import Quote, QuoteLineItem


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", path)
    return path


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


def test_untouched_screen_has_nothing_to_save(frame):
    assert is_participant(frame)
    assert find_participants(frame.master) == [frame]
    assert autosave(frame) is None


def test_pricing_table_margin_counts_service_minimums_as_cost(frame):
    from part_builder.operation_rates import OperationRate, OperationRates
    from part_builder.part_model import OperationLine, PartBuild
    from part_builder.persistence import PartBuildStore
    from quote_builder.margin import MARGIN_FILLS

    tree = frame.price_tree
    assert tree["columns"][3] == "margin" and tree.heading("margin", "text") == "Margin"
    assert {(tree.item(row, "values")[3], tree.item(row, "tags")) for row in tree.get_children()} == {("", "")}
    OperationRates().save(60, [
        OperationRate("Mill", 1),
        OperationRate("Finish", 0, value_add=False, is_service=True, min_charge=100, min_cost=1, markup=1.0),
    ])
    build = PartBuild(part_number="SAMPLE-200", revision="0", operation_lines=[
        OperationLine(op_type="Mill", total_minutes=10), OperationLine(op_type="Finish"),
    ])
    PartBuildStore.save(build)
    assert frame._stage_part_build_id(build.entity_id)
    rows = {tree.item(row, "values")[0]: row for row in tree.get_children()}
    # Qty 1: $10 x 3 + $100 finish minimum = $130 against $110 cost (not 92% against the $10 build).
    assert tree.item(rows["1"], "values")[2:] == ("130.00", "15.38%")
    assert tree.item(rows["1"], "tags") == ("margin_Red",)
    # Qty 100: $10 x 1.4 + $1 finish floor = $15 against $11 cost.
    assert tree.item(rows["100"], "values")[2:] == ("15.00", "26.67%")
    assert tree.item(rows["100"], "tags") == ("margin_Yellow",)
    for band in ("Red", "Yellow", "Green"):
        assert str(tree.tag_configure(f"margin_{band}", "background")) == MARGIN_FILLS[band]


def test_pricing_table_recolors_when_an_admin_saves_new_margin_limits(frame):
    from decimal import Decimal

    from part_builder.operation_rates import OperationRate, OperationRates
    from part_builder.part_model import OperationLine, PartBuild
    from part_builder.persistence import PartBuildStore
    from quote_builder.margin import MarginLimits, save_margin_limits
    from quote_builder.margin_settings import notify_margin_limits_changed

    OperationRates().save(60, [OperationRate("Mill", 1)])
    build = PartBuild(part_number="SAMPLE-201", revision="0",
                      operation_lines=[OperationLine(op_type="Mill", total_minutes=10)])
    PartBuildStore.save(build)
    assert frame._stage_part_build_id(build.entity_id)
    tree = frame.price_tree
    rows = {tree.item(row, "values")[0]: row for row in tree.get_children()}
    bands = lambda: [(tree.item(rows[quantity], "values")[3], tree.item(rows[quantity], "tags"))
                     for quantity in ("1", "2", "100")]
    assert bands() == [("66.67%", ("margin_Green",)), ("50.00%", ("margin_Yellow",)),
                       ("28.57%", ("margin_Yellow",))]
    save_margin_limits(MarginLimits(Decimal("0.3"), Decimal("0.45")))
    notify_margin_limits_changed()
    assert bands() == [("66.67%", ("margin_Green",)), ("50.00%", ("margin_Green",)),
                       ("28.57%", ("margin_Red",))]


def _show(frame, geometry):
    root = frame.master
    root.attributes("-alpha", 0)
    root.maxsize(2000, 2000)
    root.geometry(geometry)
    root.deiconify()
    root.update()
    return root


def test_enter_in_quantity_field_adds_the_line(frame):
    from part_builder.operation_rates import OperationRate, OperationRates
    from part_builder.part_model import OperationLine, PartBuild
    from part_builder.persistence import PartBuildStore

    OperationRates().save(60, [OperationRate("Mill", 1)])
    build = PartBuild(part_number="SAMPLE-210", revision="0",
                      operation_lines=[OperationLine(op_type="Mill", total_minutes=10)])
    PartBuildStore.save(build)
    assert frame._stage_part_build_id(build.entity_id)
    root = _show(frame, "1366x900+0+0")
    entry = frame.line_item_quantity_entry
    entry.focus_force()
    root.update()
    for quantity in ("25", "50"):
        frame.line_item_quantity_var.set(quantity)
        entry.event_generate("<Return>")
        root.update()
        assert frame.line_item_quantity_var.get() == ""
    assert [(line.part_number, line.quantity) for line in frame.quote.line_items] == [
        ("SAMPLE-210", 25), ("SAMPLE-210", 50),
    ]
    assert len(frame.line_items_tree.get_children()) == 2
    assert root.focus_get() is entry


def _quote_lines(frame, *parts):
    frame.quote.line_items = [
        QuoteLineItem(part_number=part, revision="0", quantity=5, price_each=10.0, extended_price=50.0)
        for part in parts
    ]
    frame._refresh_line_items()
    return frame.line_items_tree


def test_ctrl_and_shift_click_select_several_quote_lines(frame):
    tree = _quote_lines(frame, "SAMPLE-301", "SAMPLE-302", "SAMPLE-303", "SAMPLE-304")
    root = _show(frame, "1366x1100+0+0")

    def click(row, modifier=""):
        x, y, _width, height = tree.bbox(row)
        for action in ("ButtonPress", "ButtonRelease"):
            tree.event_generate(f"<{modifier}{action}-1>", x=x + 5, y=y + height // 2)
        root.update()

    click("0")
    click("2", "Control-")
    assert tree.selection() == ("0", "2")
    click("3", "Shift-")
    assert tree.selection() == ("0", "1", "2", "3")


def test_remove_deletes_every_selected_quote_line(frame, monkeypatch):
    tree = _quote_lines(frame, "SAMPLE-301", "SAMPLE-302", "SAMPLE-303", "SAMPLE-304")
    replies = [False, True]
    asked = []
    monkeypatch.setattr("quote_builder.gui.messagebox.askyesno",
                        lambda title, message, **kwargs: asked.append(message) or replies.pop(0))
    tree.selection_set(("0", "2", "3"))

    frame._remove_line_item()
    assert len(frame.quote.line_items) == 4 and tree.selection() == ("0", "2", "3")
    frame._remove_line_item()
    assert [line.part_number for line in frame.quote.line_items] == ["SAMPLE-302"]
    assert tree.get_children() == ("0",)
    assert asked == ["Remove the 3 selected quote lines?"] * 2

    tree.selection_set("0")
    frame._remove_line_item()
    assert frame.quote.line_items == [] and len(asked) == 2


def test_restore_covers_every_selected_line_and_override_needs_one(frame, monkeypatch):
    tree = _quote_lines(frame, "SAMPLE-301", "SAMPLE-302", "SAMPLE-303")
    for line in frame.quote.line_items:
        line.override_price("12.00")
    frame._refresh_line_items()
    shown = []
    monkeypatch.setattr("quote_builder.gui.messagebox.showinfo",
                        lambda title, message, **kwargs: shown.append(message))
    monkeypatch.setattr("quote_builder.gui.simpledialog.askstring",
                        lambda *args, **kwargs: pytest.fail("asked for one price for several lines"))
    tree.selection_set(("0", "2"))

    frame._override_price()
    assert shown == ["Select one quote line to override its price."]
    frame._restore_price()
    assert [line.price_each for line in frame.quote.line_items] == [10.0, 12.0, 10.0]
    assert [tree.item(row, "values")[5] for row in tree.get_children()] == ["Calculated", "Override", "Calculated"]
    assert tree.selection() == ("0", "2")


def test_price_buttons_wrap_instead_of_clipping(frame):
    def buttons(widget):
        for child in widget.winfo_children():
            if child.winfo_class() == "TButton":
                yield child
            yield from buttons(child)

    pricing = frame.price_tree.master
    by_text = {button.cget("text"): button for button in buttons(pricing)}
    markup = by_text["Markup Reference..."]
    widths = list(range(980, 1720, 40))
    layouts = {}
    for width in widths + widths[::-1]:
        _show(frame, f"{width}x1100+0+0")
        for button in by_text.values():
            assert button.winfo_ismapped()
            assert button.winfo_width() >= button.winfo_reqwidth(), (width, button.cget("text"))
            right = button.winfo_rootx() + button.winfo_width()
            assert right <= pricing.winfo_rootx() + pricing.winfo_width(), (width, button.cget("text"))
        layout = (pricing.winfo_width(), by_text["Apply Preset"].winfo_rooty() == markup.winfo_rooty())
        assert layouts.setdefault(width, layout) == layout, width
    assert not layouts[widths[0]][1] and layouts[widths[-1]][1]


@pytest.fixture
def assembly_build(selected_database):
    from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
    from part_builder.persistence import PartBuildStore

    child = PartBuild(part_number="CAP-100", revision="0",
                      operation_lines=[OperationLine(op_type="Mill", line_charge=20)])
    PartBuildStore.save(child)
    step = OperationLine(op_type="Sub Component")
    assembly = PartBuild(part_number="UNIT-100", revision="0",
                         operation_lines=[step], expense_lines=[
        ExpenseLine(name="Caps", linked_operation_id=step.entity_id,
                    component_build_id=child.entity_id, component_quantity=2),
    ])
    PartBuildStore.save(assembly)
    return assembly


@pytest.mark.parametrize("policy,preview_price,tier_price", [
    ("component_quantities", "64.00", "60.00"),
    ("assembly_quantity", "70.00", "64.00"),
    ("commodity", "40.00", "40.00"),
])
def test_assembly_pricing_table_preview_and_breakdown_agree(
    frame, assembly_build, policy, preview_price, tier_price,
):
    from part_builder.persistence import PartBuildStore

    assembly = assembly_build
    assembly.assembly_pricing_policy = policy
    PartBuildStore.save(assembly)
    frame.customer_var.set("Unsaved example customer")
    assert frame._stage_part_build_id(assembly.entity_id)
    assert frame.assembly_price_labels[policy].instate(["selected"])
    for label in frame.assembly_price_labels.values():
        assert len(label.cget("text").splitlines()) == 2
        assert label.cget("text").splitlines()[1] == "Enter qty"
    frame.line_item_quantity_var.set("20")
    frame._refresh_line_item_preview()
    assert f"Price Each: ${preview_price}" in frame.line_item_preview_label.cget("text")
    for mode in (LIGHT, DARK):
        apply_theme(frame.master, mode)
        for key, name, price in (
            ("component_quantities", "Component qty", "64.00"),
            ("assembly_quantity", "Assembly qty", "70.00"),
            ("commodity", "Commodity", "40.00"),
        ):
            label = frame.assembly_price_labels[key]
            assert label.cget("text").splitlines() == [name, f"${price}"]
            assert label.instate(["selected"]) == (key == policy)
            assert ttk.Style(frame).lookup(label.cget("style"), "background", label.state()) == PALETTES[mode][
                "select_bg" if key == policy else "bg"
            ]
    assert frame.customer_var.get() == "Unsaved example customer"
    row = next(row for row in frame.price_tree.get_children() if frame.price_tree.item(row, "values")[0] == "25")
    assert frame.price_tree.item(row, "values")[2] == tier_price
    frame._show_assembly_breakdown()
    dialog = next(child for child in frame.winfo_children() if isinstance(child, tk.Toplevel))
    dialog.destroy()
    frame._add_line_item()
    line = frame.quote.line_items[0]
    assert line.price_each == float(preview_price)
    assert line.extended_price == float(preview_price) * 20
    assert line.assembly_pricing_snapshot["policy"] == policy
    assert frame.assembly_price_labels[policy].instate(["selected"])
    assert frame._stage_part_build_id(assembly.expense_lines[0].component_build_id)
    assert not frame.quote.assembly_costs
    assert not frame.assembly_comparison_frame.winfo_manager()
    assert frame.assembly_comparison_label.cget("text") == ""


def test_reloading_saved_policy_updates_highlight_and_new_lines_not_frozen_quote(frame, assembly_build):
    from part_builder.persistence import PartBuildStore

    assert frame._stage_part_build_id(assembly_build.entity_id)
    frame.line_item_quantity_var.set("20")
    frame._add_line_item()
    QuoteStore.save(frame.quote)
    frame._set_session_saved()

    assembly_build.assembly_pricing_policy = "commodity"
    PartBuildStore.save(assembly_build)
    assert frame._open_quote_id(frame.quote.entity_id)
    frame.line_item_quantity_var.set("20")
    frame._refresh_line_item_preview()
    assert frame.assembly_price_labels["component_quantities"].instate(["selected"])
    assert "Price Each: $64.00" in frame.line_item_preview_label.cget("text")

    assert frame._stage_part_build_id(assembly_build.entity_id)
    assert frame.assembly_price_labels["commodity"].instate(["selected"])
    assert not frame.assembly_price_labels["component_quantities"].instate(["selected"])
    assert "Price Each: $40.00" in frame.line_item_preview_label.cget("text")
    frame._add_line_item()
    assert [line.price_each for line in frame.quote.line_items] == [64, 40]
    assert [line.assembly_pricing_snapshot["policy"] for line in frame.quote.line_items] == [
        "component_quantities", "commodity",
    ]


def test_assembly_comparison_fits_part_panel_and_quote_lines_get_extra_height(frame, assembly_build):
    assert frame._stage_part_build_id(assembly_build.entity_id)
    frame.line_item_quantity_var.set("20")
    frame._refresh_line_item_preview()
    root = frame.master
    root.attributes("-alpha", 0)
    root.maxsize(2000, 2000)
    root.geometry("1366x900+0+0")
    root.deiconify()
    root.update()
    part_panel = frame.part_build_label.master
    upper_panels = part_panel.master
    initial_upper_height = upper_panels.winfo_height()
    initial_lines_height = frame.line_items_tree.winfo_height()
    initial_content_height = frame.scroll_area.content.winfo_height()
    root.geometry("1366x1100+0+0")
    root.update()
    assert frame.assembly_comparison_frame.master is part_panel
    assert frame.assembly_comparison_label.master is part_panel
    assert frame.assembly_breakdown_button.master is part_panel
    assert upper_panels.winfo_height() == initial_upper_height
    content_growth = frame.scroll_area.content.winfo_height() - initial_content_height
    assert content_growth > 0
    assert frame.line_items_tree.winfo_height() == initial_lines_height + content_growth
    two_line_reference = ttk.Label(
        part_panel, text="Label\n$0.00", style="AssemblyPrice.TLabel", padding=(6, 4),
    )
    root.update_idletasks()
    for label in frame.assembly_price_labels.values():
        assert label.winfo_ismapped()
        assert label.winfo_width() >= label.winfo_reqwidth()
        assert label.winfo_reqheight() == two_line_reference.winfo_reqheight()
    two_line_reference.destroy()
    assert frame.assembly_comparison_frame.winfo_width() <= part_panel.winfo_width()


def test_generate_quote_button_and_empty_quote_prompt(frame, monkeypatch):
    def button_labels(widget):
        labels = []
        for child in widget.winfo_children():
            if child.winfo_class() == "TButton":
                labels.append(child.cget("text"))
            labels.extend(button_labels(child))
        return labels

    labels = button_labels(frame)
    assert "Generate Quote" in labels
    assert "Generate Report" not in labels
    notices = []
    monkeypatch.setattr("quote_builder.gui.messagebox.showinfo", lambda *a, **k: notices.append(a))
    frame._generate_report()
    assert notices[0][0] == "Generate Quote"


def test_generate_quote_keeps_erp_pdf_and_shows_verified_download_copy(frame, tmp_path, monkeypatch):
    from quote_builder import gui

    frame.quote.line_items.append(QuoteLineItem(part_number="TEST-1", price_each=10))
    selected = tmp_path / "chosen" / "quote.pdf"
    downloads = tmp_path / "redirected-downloads"
    notices = []
    monkeypatch.setattr(gui, "generated_destination", lambda *args, **kwargs: (selected, True))
    monkeypatch.setattr(gui, "downloads_folder", lambda: downloads)
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: True)
    monkeypatch.setattr(gui, "show_generated_files", lambda *args, **kwargs: notices.append((args, kwargs)))

    frame._generate_report()

    copy = downloads / "Open ERP - Quotes" / "quote.pdf"
    assert selected.read_bytes().startswith(b"%PDF")
    assert copy.read_bytes() == selected.read_bytes()
    assert notices[-1][0][2] == copy
    assert notices[-1][1]["folder"] == copy.parent
    assert str(selected) not in notices[-1][1]["erp_message"]

    original = copy.read_bytes()
    frame.quote.line_items[0].price_each = 20
    frame._generate_report()
    second = copy.with_name("quote-02.pdf")
    assert copy.read_bytes() == original
    assert second.read_bytes() == selected.read_bytes()
    assert notices[-1][0][2] == second


def test_generate_quote_reports_download_failure_without_losing_saved_pdf(frame, tmp_path, monkeypatch):
    from quote_builder import gui

    frame.quote.line_items.append(QuoteLineItem(part_number="TEST-1"))
    selected = tmp_path / "quote.pdf"
    errors = []
    monkeypatch.setattr(gui, "generated_destination", lambda *args, **kwargs: (selected, True))
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))

    def unavailable():
        raise OSError("Downloads unavailable")

    monkeypatch.setattr(gui, "downloads_folder", unavailable)
    frame._generate_report()
    assert selected.read_bytes().startswith(b"%PDF")
    assert errors[-1][0] == "Quote - Downloads Copy Failed"
    assert str(selected) in errors[-1][1]
    assert "Downloads unavailable" in errors[-1][1]
    assert "Do not assume" in errors[-1][1]


def test_generate_quote_cancel_does_not_create_downloads(frame, tmp_path, monkeypatch):
    from quote_builder import gui

    frame.quote.line_items.append(QuoteLineItem(part_number="TEST-1"))
    downloads = tmp_path / "Downloads"
    monkeypatch.setattr(gui, "generated_destination", lambda *args, **kwargs: None)
    monkeypatch.setattr(gui, "downloads_folder", lambda: downloads)
    frame._generate_report()
    assert not downloads.exists()


def test_generate_quote_does_not_replace_existing_pdf_without_confirmation(frame, tmp_path, monkeypatch):
    from quote_builder import gui

    frame.quote.line_items.append(QuoteLineItem(part_number="TEST-1"))
    selected = tmp_path / "quote.pdf"
    selected.write_bytes(b"existing quote")
    monkeypatch.setattr(gui, "generated_destination", lambda *args, **kwargs: (selected, True))
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: False)
    frame._generate_report()
    assert selected.read_bytes() == b"existing quote"


def test_generate_quote_creates_registered_customer_folder(frame, tmp_path, monkeypatch):
    from customer_registry.customer_model import Customer
    from customer_registry.persistence import CustomerStore
    from qms_common import generated_files
    from qms_common.document_store import create_document_root
    from quote_builder import gui

    root = create_document_root(tmp_path / "ERP", "quote-test-root")
    CustomerStore.save(Customer(name="Example", customer_code="EX"))
    frame.customer_var.set("Example")
    frame.quote_number_var.set("Q-123")
    frame.quote.line_items.append(QuoteLineItem(part_number="TEST-1"))
    monkeypatch.setattr(generated_files, "current_document_root", lambda: root)
    monkeypatch.setattr(gui, "downloads_folder", lambda: tmp_path / "Downloads")
    notices = []
    monkeypatch.setattr(gui, "show_generated_files", lambda *args, **kwargs: notices.append((args, kwargs)))

    frame._generate_report()

    managed = list(root.rglob("QUOTE Q-123.pdf"))
    assert len(managed) == 1 and "QUOTES" in managed[0].parts
    assert notices[0][0][2].read_bytes() == managed[0].read_bytes()
    assert "ERP copy" in notices[0][1]["erp_message"]


def test_generate_quote_fallback_explains_it_is_not_an_erp_copy(frame, tmp_path, monkeypatch):
    from qms_common import generated_files
    from qms_common.document_store import DocumentStoreError
    from quote_builder import gui

    frame.quote.line_items.append(QuoteLineItem(part_number="TEST-1"))
    selected = tmp_path / "chosen.pdf"
    notices = []

    def unavailable():
        raise DocumentStoreError("ERP drive unavailable")

    monkeypatch.setattr(generated_files, "current_document_root", unavailable)
    monkeypatch.setattr(generated_files.messagebox, "askyesno", lambda *args, **kwargs: True)
    monkeypatch.setattr(generated_files.filedialog, "asksaveasfilename", lambda **kwargs: str(selected))
    monkeypatch.setattr(gui, "downloads_folder", lambda: tmp_path / "Downloads")
    monkeypatch.setattr(gui, "show_generated_files", lambda *args, **kwargs: notices.append((args, kwargs)))
    frame._generate_report()
    assert notices[0][0][2].read_bytes() == selected.read_bytes()
    assert "not an ERP copy" in notices[0][1]["erp_message"]


@pytest.mark.parametrize("invalid", ["", "0", "-2", "1.5", "abc"])
def test_lead_time_save_open_new_and_draft(frame, monkeypatch, invalid):
    assert frame.lead_time_var.get() == "4"
    frame.quote_number_var.set("Q-lead")
    frame.lead_time_var.set("6")
    assert frame.has_unsaved_changes()
    frame._save_quote()
    saved_id = frame.current_quote_id
    assert QuoteStore.load(saved_id).lead_time_weeks == 6
    frame._new_quote()
    assert frame.lead_time_var.get() == "4"
    frame._open_quote_id(saved_id)
    assert frame.lead_time_var.get() == "6"
    frame.lead_time_var.set(invalid)
    result = autosave(frame)
    assert result.status == "draft"
    draft = json.loads(json.dumps(result.draft))
    frame.session_restore(draft)
    assert frame.lead_time_var.get() == invalid
    errors = []
    monkeypatch.setattr("quote_builder.gui.messagebox.showerror", lambda *a, **k: errors.append(a))
    frame._save_quote()
    assert errors and errors[-1][0] == "Lead Time"
    assert QuoteStore.load(saved_id).lead_time_weeks == 6
    frame.lead_time_var.set("8")
    frame._save_quote()
    assert QuoteStore.load(saved_id).lead_time_weeks == 8
    assert not frame.has_unsaved_changes()


def test_salesperson_selection_default_open_and_draft(frame, monkeypatch):
    from employee_registry.persistence import Employee, EmployeeStore

    first, second = Employee(name="Alex"), Employee(name="Alex", email="different@example.com")
    EmployeeStore.save(first)
    EmployeeStore.save(second)
    frame._refresh_salespeople()
    labels = {key: label for label, key in frame._salesperson_choices.items()}
    assert labels[first.entity_id] != labels[second.entity_id]
    frame.salesperson_var.set(labels[first.entity_id])
    frame._select_salesperson()
    assert frame.has_unsaved_changes()
    frame.quote_number_var.set("Q-sales-1")
    frame._save_quote()
    saved_id = frame.current_quote_id
    assert QuoteStore.load(saved_id).salesperson_id == first.entity_id
    frame._new_quote()
    assert frame.salesperson_id_var.get() == first.entity_id
    frame.salesperson_var.set(labels[second.entity_id])
    frame._select_salesperson()
    draft = json.loads(json.dumps(frame.session_draft()))
    monkeypatch.setattr("quote_builder.gui.messagebox.askyesnocancel", lambda *a, **k: False)
    assert frame._open_quote_id(saved_id)
    assert frame.salesperson_id_var.get() == first.entity_id
    frame.session_restore(draft)
    assert frame.salesperson_id_var.get() == second.entity_id
    assert frame.quote.salesperson_id == second.entity_id
    assert frame.has_unsaved_changes()
    first.active = False
    EmployeeStore.save(first)
    assert frame._open_quote_id(saved_id)
    assert "(inactive)" in frame.salesperson_var.get()
    frame._new_quote()
    assert frame.salesperson_id_var.get() == ""
    assert first.entity_id not in frame._salesperson_choices.values()


def test_picking_a_part_keeps_the_typed_header(frame):
    from part_builder.part_model import PartBuild
    from part_builder.persistence import PartBuildStore

    build_id = PartBuildStore.save(PartBuild(part_number="ABC-123", revision="B"))
    frame.customer_var.set("ACME Corp")
    frame.customer_code_var.set("ACM")
    frame.quote_number_var.set("Q-2026-100")
    frame.date_requested_var.set("2026-12-01")
    frame.requested_by_var.set("Pat Buyer")
    frame.lead_time_var.set("6")

    assert frame._stage_part_build_id(build_id)

    assert frame.customer_var.get() == "ACME Corp"
    assert frame.customer_code_var.get() == "ACM"
    assert frame.quote_number_var.get() == "Q-2026-100"
    assert frame.date_requested_var.get() == "2026-12-01"
    assert frame.requested_by_var.get() == "Pat Buyer"
    assert frame.lead_time_var.get() == "6"
    assert frame.part_number_var.get() == "ABC-123"
    assert frame.revision_var.get() == "B"
    frame._save_quote()
    saved = QuoteStore.load(frame.current_quote_id)
    assert (saved.customer, saved.quote_number, saved.lead_time_weeks) == ("ACME Corp", "Q-2026-100", 6)
    assert saved.part_number == "ABC-123"


def test_picking_a_part_keeps_unsaved_edits_on_a_saved_quote(frame):
    from part_builder.part_model import PartBuild
    from part_builder.persistence import PartBuildStore

    build_id = PartBuildStore.save(PartBuild(part_number="XYZ-9", revision="A"))
    saved_id = QuoteStore.save(Quote(quote_number="Q-0100", customer="Old Name"))
    assert frame._open_quote_id(saved_id)
    frame.customer_var.set("New Name")

    assert frame._stage_part_build_id(build_id)

    assert frame.customer_var.get() == "New Name"
    assert frame.has_unsaved_changes()


def test_loaded_quote_has_nothing_to_save(frame):
    entity_id = QuoteStore.save(Quote(quote_number="Q-0012", customer="Acme"))

    frame.quote = QuoteStore.load(entity_id)
    frame.current_quote_id = frame.quote.entity_id
    frame.file_label.configure(text=frame._quote_label())
    frame._write_header_from_quote()
    frame._refresh_pricing()
    frame._refresh_line_items()
    frame._set_session_saved()

    assert autosave(frame) is None


def test_valid_edit_saves_unattended(frame):
    frame.quote_number_var.set("Q-0100")
    frame.customer_var.set("Acme")
    frame.requested_by_var.set("Buyer")

    result = autosave(frame)

    assert result is not None and result.status == "saved"
    saved = QuoteStore.load(frame.current_quote_id)
    assert saved is not None
    assert saved.quote_number == "Q-0100"
    assert saved.requested_by == "Buyer"
    assert not frame.has_unsaved_changes()


@pytest.mark.parametrize("answer", [None, False, True])
def test_new_quote_asks_to_save_unsaved_work(frame, monkeypatch, answer):
    frame.quote_number_var.set("Q-0200")
    frame.customer_var.set("Acme")
    frame.requested_by_var.set("Buyer")
    asked = []
    monkeypatch.setattr("qms_common.unsaved_changes.messagebox.askyesnocancel",
                        lambda *a, **k: asked.append(a) or answer)

    frame._new_quote()

    assert len(asked) == 1 and "this quote" in asked[0][1]
    assert (frame.quote_number_var.get() == "Q-0200") is (answer is None)
    saved = [row for row in QuoteStore.list_summaries() if row["quote_number"] == "Q-0200"]
    assert bool(saved) is bool(answer)


def test_incomplete_quote_becomes_draft_that_restores(frame):
    frame.customer_var.set("Recovered Customer")
    frame.requested_by_var.set("Planner")
    frame.line_item_quantity_var.set("abc")

    result = autosave(frame)

    assert result is not None and result.status == "draft"
    assert "Quote # is required" in result.reason
    draft = json.loads(json.dumps(result.draft))

    frame.quote_number_var.set("Something else")
    frame.line_item_quantity_var.set("5")
    frame._set_session_saved()
    frame.session_restore(draft)

    assert frame.customer_var.get() == "Recovered Customer"
    assert frame.requested_by_var.get() == "Planner"
    assert frame.quote_number_var.get() == ""
    assert frame.line_item_quantity_var.get() == "abc"
    assert frame.has_unsaved_changes()
