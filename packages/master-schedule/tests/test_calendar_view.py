import tkinter as tk
from datetime import date, timedelta
from tkinter import ttk
from types import SimpleNamespace

import pytest

from master_schedule.calendar_view import INVOICE_DUE, PO_DUE, QUOTES, group_due_rows, invoice_due_items
from master_schedule.gui import MasterScheduleFrame
from master_schedule.schedule_model import SCHEDULE_COLOR_ROLES, InvoiceRef, ScheduleRow
from qms_common import database
from qms_common.theme import palette


def row(identity="line-1", po="po-1", number="PO-100", due="2026-10-20", **kwargs):
    values = dict(line_id=identity, purchase_order_id=po, po_number=number,
                  customer="Example Customer", part_number="PART-1", revision="A",
                  quantity=10, due_date=due)
    return ScheduleRow(**(values | kwargs))


def test_groups_use_order_identity_and_due_date_not_display_number():
    rows = [
        row(), row("line-2", part_number="PART-2", quantity=25),
        row("line-3", due="2026-10-21"),
        row("line-4", po="different", customer="Other Customer"),
        row("line-5", due=""), row("line-6", due="bad"),
    ]
    groups = group_due_rows(rows)
    assert len(groups) == 4
    first = next(group for group in groups if group.purchase_order_id == "po-1" and group.due == date(2026, 10, 20))
    assert [entry.line_id for entry in first.rows] == ["line-1", "line-2"]
    assert first.label == "PO-100"
    assert "Example Customer" in first.details
    assert "PART-1 Rev A | Qty 10" in first.details
    assert "PART-2 Rev A | Qty 25" in first.details
    assert "line-3" not in [entry.line_id for entry in first.rows]
    assert len(groups[-1].rows) == 2
    assert "Missing or invalid" in groups[-1].details


def test_release_and_blanket_labels_preserved():
    groups = group_due_rows([
        row(order_type="Release", blanket_po_number="78051", release_number=2),
        row("other", "blanket", "78051", order_type="Blanket"),
    ])
    assert {group.label for group in groups} == {"78051-R02", "78051 - Blanket"}


def test_group_color_uses_highest_priority_line():
    colors = palette()
    groups = group_due_rows([row(due="2000-01-01", closed=True),
                             row("late", due="2000-01-01")])
    assert groups[0].color(colors) == colors["warning"]
    groups[0].rows[1].closed = True
    assert groups[0].color(colors) == colors["disabled_fg"]
    groups[0].rows[1].traveler_out_of_sync = True
    assert groups[0].color(colors) == colors["warning"]


@pytest.fixture
def frame(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "test.sqlite3"))
    rows = [
        row(), row("line-2", part_number="PART-2", quantity=25),
        row("later", due="2026-10-21"),
        row("closed", "po-closed", "PO-CLOSED", closed=True),
        row("undated", "po-undated", "PO-NODATE", due=""),
    ]
    monkeypatch.setattr("master_schedule.gui.ScheduleStore.load_rows", lambda **kw: rows)
    monkeypatch.setattr("master_schedule.gui.CrystalBallStore.stock_counts", lambda: {})
    root = tk.Tk()
    root.withdraw()
    frame = MasterScheduleFrame(root, on_open_po=lambda identity: None,
                                on_open_job=lambda po, line: None)
    frame.pack(fill=tk.BOTH, expand=True)
    frame.calendar_view.month = date(2026, 10, 1)
    frame._populate()
    yield frame
    root.destroy()


def test_calendar_matches_filters_closed_and_undated(frame):
    view = frame.calendar_view
    assert view.day_lists[date(2026, 10, 20)].get(0, tk.END) == ("PO-100",)
    assert view.undated_list.get(0, tk.END) == ("PO-NODATE",)
    assert all(not entry.closed for group in view.groups for entry in group.rows)
    frame.search_var.set("PART-2")
    assert len(view.groups) == 1
    assert len(view.groups[0].rows) == 1
    assert view.groups[0].rows[0].part_number == "PART-2"
    frame.search_var.set("")
    frame.show_closed_var.set(True)
    frame.refresh()
    assert "PO-CLOSED" in view.day_lists[date(2026, 10, 20)].get(0, tk.END)
    frame.status_var.set("CLOSED")
    assert len(view.groups) == 1
    assert view.groups[0].label == "PO-CLOSED"
    frame.customer_var.set("Nobody")
    assert view.groups == []


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_calendar_pill_switch_click_and_keys_change_due_dates_without_reloading(frame, monkeypatch, theme):
    from qms_common.pill_switch import PillSwitch
    from qms_common.theme import LIGHT, apply_theme

    root = frame.winfo_toplevel()
    view = frame.calendar_view
    entry = next(r for r in frame._all_rows if r.part_number == "PART-2")
    entry.invoices = [invoice(qty=entry.quantity)]
    frame.search_var.set("PART-2")
    root.attributes("-alpha", 0)
    root.geometry("1000x700")
    root.deiconify()
    frame.notebook.select(view)
    try:
        apply_theme(root, theme)
        root.update()
        switch = view.mode_switch
        assert isinstance(switch, PillSwitch)
        assert switch.cget("background") == frame.view_switch.cget("background") == palette()["bg"]
        assert view.mode_var.get() == PO_DUE
        assert view.day_lists[date(2026, 10, 20)].get(0, tk.END) == ("PO-100",)
        monkeypatch.setattr("master_schedule.gui.ScheduleStore.load_rows",
                            lambda **kw: pytest.fail("Changing calendar mode must not reload the schedule"))

        switch.event_generate("<Button-1>", x=switch.winfo_width() // 2, y=switch.winfo_height() // 2)
        root.update()
        assert view.mode_var.get() == INVOICE_DUE
        assert view.day_lists[date(2026, 10, 20)].size() == 0
        assert view.day_lists[date(2026, 10, 31)].get(0, tk.END) == ("PO-100",)
        assert view.groups[0].invoice_items[0].invoice is entry.invoices[0]

        switch.focus_force()
        root.update()
        for key, mode, due in (
            ("<Left>", PO_DUE, date(2026, 10, 20)),
            ("<Left>", PO_DUE, date(2026, 10, 20)),
            ("<Right>", INVOICE_DUE, date(2026, 10, 31)),
            ("<Right>", QUOTES, None),
            ("<Right>", QUOTES, None),
            ("<Left>", INVOICE_DUE, date(2026, 10, 31)),
            ("<space>", QUOTES, None),
            ("<space>", PO_DUE, date(2026, 10, 20)),
        ):
            switch.event_generate(key)
            root.update()
            assert view.mode_var.get() == mode
            if mode == QUOTES:
                assert view.groups == []
            else:
                assert len(view.groups) == 1 and view.groups[0].due == due
                assert view.groups[0].rows == [entry]
        assert view.month == date(2026, 10, 1)
        assert frame.search_var.get() == "PART-2"
    finally:
        apply_theme(root, LIGHT)


def test_po_view_groups_by_identity_and_keeps_whole_order_progress_under_filters(frame):
    first, second, third, closed, other = frame._all_rows
    second.line_number, third.line_number = 2, 3
    first.board_location = "Delivered"
    first.due_date = "2026-10-01"
    closed.purchase_order_id = first.purchase_order_id
    closed.line_number = 4
    other.po_number = first.po_number  # Two different orders can have the same displayed number.
    frame.schedule_view.set("By PO")
    tree = frame.tree
    po, other_po = tree.parent(first.line_id), tree.parent(other.line_id)
    assert po != other_po and tree.item(po, "text") == tree.item(other_po, "text")
    assert tree.set(po, "due") == "2026-10-20"
    assert tree.set(po, "status") == "2 of 4 lines complete"
    assert not tree.exists(closed.line_id)
    frame.search_var.set("PART-2")
    assert tree.get_children() == (po,)
    assert tree.get_children(po) == (second.line_id,)
    assert tree.item(second.line_id, "text") == "Line 2"
    assert tree.item(po, "open") and tree.set(po, "status") == "2 of 4 lines complete"
    frame.search_var.set("")
    frame._sort_by("qty")
    frame._sort_by("qty")
    assert tree.get_children(po)[0] == second.line_id
    assert tree.parent(other.line_id) == other_po


def _add_assembly_rows(frame):
    assembly = frame._all_rows[0]
    assembly.job_id = "assembly-job"
    assembly.component_count, assembly.components_ready = 3, 1
    component = row(
        "component", part_number="HOUSING", quantity=20, due="2026-10-15",
        is_component_job=True, job_id="component", parent_job_id=assembly.job_id,
        root_line_id=assembly.line_id, assembly_part_number=assembly.part_number,
        parent_part_number=assembly.part_number, part_build_id="housing-build", has_job=True,
    )
    nested = row(
        "nested", part_number="INSERT", quantity=40, due="2026-10-10",
        is_component_job=True, job_id="nested", parent_job_id=component.job_id,
        root_line_id=assembly.line_id, assembly_part_number=assembly.part_number,
        parent_part_number=component.part_number, has_job=True,
    )
    sibling = row(
        "sibling", part_number="CAP", is_component_job=True, job_id="sibling",
        parent_job_id=assembly.job_id, root_line_id=assembly.line_id,
        assembly_part_number=assembly.part_number, parent_part_number=assembly.part_number, has_job=True,
    )
    frame._all_rows.extend([component, nested, sibling])
    frame.refresh()
    return assembly, component, nested, sibling


def test_assembly_hierarchy_filters_ancestors_and_sorts_only_siblings(frame):
    assembly, component, nested, sibling = _add_assembly_rows(frame)
    tree = frame.tree
    assert tree.parent(nested.line_id) == ""
    assert tree.set(nested.line_id, "assembly") == "Line 1: PART-1 / HOUSING"
    assert tree.set(assembly.line_id, "readiness") == "1 of 3 ready"
    tree.selection_set(nested.line_id)
    frame.schedule_view.set("By PO")
    order_id = tree.parent(assembly.line_id)
    assert tree.parent(component.line_id) == assembly.line_id
    assert tree.parent(nested.line_id) == component.line_id
    assert tree.set(order_id, "status") == "0 of 3 lines complete"
    assert tree.selection() == (nested.line_id,)
    assert all(tree.item(iid, "open") for iid in (order_id, assembly.line_id, component.line_id))
    frame.search_var.set("INSERT")
    assert tree.get_children(order_id) == (assembly.line_id,)
    assert tree.get_children(assembly.line_id) == (component.line_id,)
    assert tree.get_children(component.line_id) == (nested.line_id,)
    assert not tree.exists(sibling.line_id)
    assert [r.line_id for r in frame.calendar_view.rows] == [nested.line_id]
    frame.search_var.set("")
    frame._sort_by("qty")
    frame._sort_by("qty")
    assert tree.get_children(assembly.line_id) == (component.line_id, sibling.line_id)
    assert tree.parent(nested.line_id) == component.line_id
    frame.schedule_view.set("By Job")
    assert tree.selection() == (nested.line_id,) and not tree.parent(nested.line_id)
    frame.schedule_view.set("By PO")
    assert tree.selection() == (nested.line_id,)
    frame._expand_orders(False)
    assert tree.selection() == (order_id,)
    assert all(not tree.item(iid, "open") for iid in (order_id, assembly.line_id, component.line_id))
    frame.refresh()
    assert not tree.item(assembly.line_id, "open")
    frame._expand_orders(True)
    assert all(tree.item(iid, "open") for iid in (order_id, assembly.line_id, component.line_id))


def test_component_actions_use_the_component_not_the_customer_line(frame, monkeypatch):
    from job_traveler.job_model import Job

    assembly, component, _, _ = _add_assembly_rows(frame)
    parts, jobs, invoices, folders = [], [], [], []
    frame._on_open_part = lambda *args: parts.append(args)
    frame._on_open_job = lambda *args: jobs.append(args)
    frame._on_deliver = lambda *args: invoices.append(args)
    monkeypatch.setattr("master_schedule.gui.JobStore.load", lambda identity: Job(
        entity_id=identity, parent_job_id=assembly.job_id, purchase_order_id=assembly.purchase_order_id,
        part_build_id=component.part_build_id,
    ))
    monkeypatch.setattr("master_schedule.gui.open_record_folder",
                        lambda parent, title, resolve: resolve("unused"))
    monkeypatch.setattr("master_schedule.gui.ensure_job_folder_by_id",
                        lambda root, identity: folders.append(identity))
    frame.tree.selection_set(component.line_id)
    frame._update_buttons()
    assert frame.tree.set(component.line_id, "billing") == "INTERNAL"
    assert all(button.instate(["disabled"]) for button in (
        frame.set_status_button, frame.payment_button, frame.close_button, frame.reopen_button,
    ))
    assert not next(entry[2] for entry in frame._open_entries() if entry and entry[0] == "Open in Invoice Builder...")
    frame._open_in_part_builder()
    frame._open_in_job_builder()
    frame._board_open_job(component)
    frame._open_job_folder()
    frame._deliver()
    assert parts == [(component.customer, component.part_number, component.revision, component.part_build_id)]
    assert jobs == [(component.purchase_order_id, component.job_id)] * 2
    assert folders == [component.job_id] and not invoices
    frame.billing_var.set("INTERNAL")
    assert {row.line_id for row in frame._visible_rows()} == {"component", "nested", "sibling"}
    frame.schedule_view.set("By PO")
    assert frame.tree.exists(assembly.line_id)
    assert "Component jobs 3" in frame.summary_label["text"]


def test_summary_wraps_to_the_window_width(frame):
    frame._wrap_summary(SimpleNamespace(width=500))
    assert str(frame.summary_label.cget("wraplength")) == "492"
    frame._wrap_summary(SimpleNamespace(width=100))
    assert str(frame.summary_label.cget("wraplength")) == "200"


def test_components_are_production_calendar_events_not_projected_invoices(frame):
    _, component, nested, _ = _add_assembly_rows(frame)
    production = group_due_rows(frame._rows)
    group = next(group for group in production if nested in group.rows)
    assert "Component of Line 1: PART-1 / HOUSING" in group.details
    assert nested.line_id in {row.line_id for group in production for row in group.rows}
    invoice_rows = [item.row for item in invoice_due_items(frame._rows)]
    assert component not in invoice_rows and nested not in invoice_rows


def test_drag_column_orders_persist_independently_and_reset_one_view(frame):
    root = frame.winfo_toplevel()
    root.geometry("1000x600")
    root.deiconify()
    root.update()
    tree = frame.tree
    initial_job = tree["displaycolumns"]

    def gesture(source, target=None, *, cancel=False):
        y = 7
        def middle(column):
            slot = "#0" if column == "#0" else f"#{tree['displaycolumns'].index(column) + 1}"
            points = [x for x in range(tree.winfo_width()) if tree.identify_region(x, y) == "heading"
                      and tree.identify_column(x) == slot]
            return points[len(points) // 2]
        start, end = middle(source), middle(target or source)
        tree.event_generate("<ButtonPress-1>", x=start, y=y)
        if target:
            tree.event_generate("<B1-Motion>", x=end, y=y)
        if cancel:
            tree.focus_force()
            root.update()
            tree.event_generate("<Escape>")
        tree.event_generate("<ButtonRelease-1>", x=end, y=y)
        root.update()

    tree.selection_set("line-2")
    gesture("customer", "due")
    job = tree["displaycolumns"]
    assert job == ("customer", "due", *initial_job[2:])
    assert frame._sort_column == "due" and not frame._sort_reverse
    gesture("customer")
    assert frame._sort_column == "customer" and not frame._sort_reverse
    frame.schedule_view.set("By PO")
    root.update()
    initial_po = tree["displaycolumns"]
    assert initial_po[:5] == ("due", "customer", "status", "billing", "invoice")
    gesture("status", "billing", cancel=True)
    gesture("#0", "due")
    assert tree["displaycolumns"] == initial_po
    gesture("status", "billing")
    po = tree["displaycolumns"]
    assert po == ("due", "customer", "billing", "status", *initial_po[4:])
    assert tree.selection() == ("line-2",)
    assert tree.set("line-2", "status") == "NEW" and tree.set("line-2", "billing") == "NOT INVOICED"

    reopened = MasterScheduleFrame(root)
    assert reopened.tree["displaycolumns"] == job
    reopened.schedule_view.set("By PO")
    assert reopened.tree["displaycolumns"] == po
    reopened.column_layout.reset()
    assert reopened.tree["displaycolumns"] == initial_po
    frame.schedule_view.set("By Job")
    assert tree["displaycolumns"] == job
    frame.schedule_view.set("By PO")
    assert tree["displaycolumns"] == initial_po


def test_header_separator_still_resizes_and_drag_scrolls_to_an_offscreen_column(frame):
    root = frame.winfo_toplevel()
    root.geometry("1000x600")
    root.deiconify()
    root.update()
    tree = frame.tree
    before = tree["displaycolumns"]
    width = tree.column("due", "width")
    y = 7
    edge = next(x for x in range(tree.winfo_width()) if tree.identify_region(x, y) == "separator")
    tree.event_generate("<ButtonPress-1>", x=edge, y=y)
    tree.event_generate("<B1-Motion>", x=edge + 24, y=y)
    tree.event_generate("<ButtonRelease-1>", x=edge + 24, y=y)
    assert tree.column("due", "width") > width and tree["displaycolumns"] == before

    x = tree.winfo_width() - 10
    assert tree.xview()[0] == 0
    tree.event_generate("<ButtonPress-1>", x=35, y=y)
    tree.event_generate("<B1-Motion>", x=x, y=y)
    elapsed = tk.BooleanVar(root)
    root.after(160, elapsed.set, True)
    root.wait_variable(elapsed)
    assert tree.xview()[0] > 0
    destination = int(tree.identify_column(x)[1:]) - 1
    tree.event_generate("<ButtonRelease-1>", x=x, y=y)
    assert destination > 0 and tree["displaycolumns"][destination] == "due"
    assert frame._sort_column == "due" and not frame._sort_reverse


def test_po_heading_uses_whole_orders_highest_priority_flat_view_style(frame):
    first, second, third = frame._rows[:3]
    for line in (first, second, third):
        line.board_location = "Delivered"
    frame._populate()
    tree = frame.tree
    delivered_style = tree.item(first.line_id, "tags")
    assert delivered_style == ("done",)
    frame.schedule_view.set("By PO")
    po = tree.parent(first.line_id)
    assert tree.item(po, "tags") == delivered_style

    third.board_location = "New"
    third.due_date = (date.today() - timedelta(days=1)).isoformat()
    frame.search_var.set(second.part_number)
    assert tree.get_children(po) == (second.line_id,)
    assert tree.item(second.line_id, "tags") == delivered_style
    assert tree.item(po, "tags") == ("late",)

    third.traveler_out_of_sync = True
    frame._populate()
    assert tree.item(po, "tags") == ("traveler_out_of_sync",)


def test_po_billing_and_invoice_numbers_cover_all_lines_even_when_filtered(frame, monkeypatch):
    a, b, c = frame._rows[:3]
    inv = invoice("inv-1", qty=a.quantity, paid="2026-10-10")
    a.invoices = [inv]
    b.invoices = [invoice("inv-1", qty=b.quantity, paid=inv.paid_date)]
    frame.schedule_view.set("By PO")
    frame.search_var.set(b.part_number)
    tree = frame.tree
    parent = tree.parent(b.line_id)
    assert tree.set(b.line_id, "billing") == "PAID"
    assert tree.set(parent, "billing") == "PARTIAL"
    assert tree.set(parent, "invoice") == "INV-1"
    c.invoices = [invoice("inv-2", day="2026-10-12", qty=c.quantity)]
    frame._populate()
    assert tree.set(parent, "billing") == "INVOICED"
    assert tree.set(parent, "invoice") == "INV-2, INV-1"
    tree.selection_set(parent)
    opened = []
    frame._on_open_invoice = opened.append
    monkeypatch.setattr("master_schedule.gui._ChoiceDialog", lambda *args: SimpleNamespace(
        result=next(label for label in args[3] if "INV-2" in label)))
    frame._populate_open_menu()
    frame.open_menu.invoke("Review Invoice...")
    assert opened == ["inv-2"]
    c.invoices[0].paid_date = inv.paid_date
    frame._populate()
    assert tree.set(parent, "billing") == "PAID"


def test_flat_bulk_close_preserves_selection_and_only_closes_confirmed_eligible(frame, monkeypatch):
    a, b = frame._rows[:2]
    a.board_location = "Delivered"
    a.invoices = [invoice(qty=a.quantity, paid="2026-10-10")]
    tree = frame.tree
    root = frame.winfo_toplevel()
    root.geometry("1000x600")
    root.deiconify()
    root.update()

    def click(item, modifier=""):
        x, y, width, height = tree.bbox(item, "due")
        for event in ("ButtonPress", "ButtonRelease"):
            tree.event_generate(f"<{modifier}{event}-1>", x=x + width // 2, y=y + height // 2)

    first, second, third = tree.get_children()[:3]
    click(first)
    click(third, "Shift-")
    assert set(tree.selection()) == {first, second, third}
    click(third, "Control-")
    assert set(tree.selection()) == {a.line_id, b.line_id}
    frame._sort_by("qty")
    assert set(tree.selection()) == {a.line_id, b.line_id}
    assert frame.close_button.instate(["!disabled"]) and frame.open_button.instate(["disabled"])
    assert frame.comment_button.instate(["disabled"]) and frame.payment_button.instate(["disabled"])
    prompts, closed = [], []
    monkeypatch.setattr(frame, "refresh", lambda: None)
    monkeypatch.setattr("master_schedule.gui.ScheduleStore.close_confirmed_lines", closed.append)
    monkeypatch.setattr("master_schedule.gui.messagebox.askyesno",
                        lambda title, prompt, **kw: prompts.append(prompt) or len(prompts) == 2)
    monkeypatch.setattr(MasterScheduleFrame, "_skip_close_confirmation", True)
    frame.close_button.invoke()
    assert closed == [] and "Stay open (not ready): 1" in prompts[0]
    menus = []
    monkeypatch.setattr(frame, "_popup_menu", lambda menu, _: menus.append(menu))
    monkeypatch.setattr(tree, "identify_row", lambda _: b.line_id)
    frame._show_context_menu(SimpleNamespace(y=0))
    menus[0].invoke("Close Selected Lines...")
    assert closed == [[a.line_id]] and len(prompts) == 2
    assert set(tree.selection()) == {a.line_id, b.line_id}


def test_right_click_order_close_includes_hidden_lines_but_no_other_order(frame, monkeypatch):
    a, b, c, already_closed, other = frame._all_rows
    already_closed.purchase_order_id = a.purchase_order_id
    other.po_number = a.po_number
    for line in (a, c, other):
        line.board_location = "Delivered"
        line.invoices = [invoice(qty=line.quantity, paid="2026-10-10")]
    frame.schedule_view.set("By PO")
    frame.search_var.set(b.part_number)
    parent = frame.tree.parent(b.line_id)
    menus, prompts, closed = [], [], []
    monkeypatch.setattr(frame.tree, "identify_row", lambda _: parent)
    monkeypatch.setattr(frame, "_popup_menu", lambda menu, _: menus.append(menu))
    monkeypatch.setattr("master_schedule.gui.ScheduleStore.close_confirmed_lines", closed.append)
    monkeypatch.setattr("master_schedule.gui.messagebox.askyesno",
                        lambda title, prompt, **kw: prompts.append(prompt) or True)
    frame._show_context_menu(SimpleNamespace(y=0))
    menus[0].invoke("Close Eligible PO Lines...")
    assert closed == [[a.line_id, c.line_id]]
    assert f"PO {a.display_number} (whole order): 4 lines" in prompts[0]
    assert "Stay open (not ready): 1" in prompts[0] and "Already closed: 1" in prompts[0]
    assert "Hidden by filters: 3 (2 will close)" in prompts[0]


def test_view_switch_click_keys_selection_and_parent_actions(frame, monkeypatch):
    root = frame.winfo_toplevel()
    root.deiconify()
    root.update()
    tree, switch = frame.tree, frame.view_switch
    line = frame._rows[0]
    tree.selection_set(line.line_id)
    monkeypatch.setattr("master_schedule.gui.ScheduleStore.load_rows",
                        lambda **kw: pytest.fail("Changing view must not reload the schedule"))
    switch.event_generate("<Button-1>", x=switch.winfo_width() * 3 // 4, y=switch.winfo_height() // 2)
    root.update()
    parent = tree.parent(line.line_id)
    assert parent and tree.selection() == (line.line_id,) and tree.item(parent, "open")
    assert frame.comment_button.instate(["!disabled"])
    expand, collapse = [child for child in frame.group_controls.winfo_children() if isinstance(child, ttk.Button)]
    collapse.invoke()
    assert tree.selection() == (parent,) and not tree.item(parent, "open")
    assert all(button.instate(["disabled"]) for button in
               (frame.set_status_button, frame.comment_button, frame.payment_button, frame.close_button,
                frame.reopen_button))
    opened = []
    monkeypatch.setattr(frame, "_on_open_po", opened.append)
    entries = frame._open_entries()
    assert [entry[0] for entry in entries] == ["Open in PO Builder...", "Open PO Folder"]
    entries[0][1]()
    assert opened == [line.purchase_order_id]
    expand.invoke()
    assert all(tree.item(group, "open") for group in tree.get_children())
    tree.selection_set(line.line_id)
    switch.focus_force()
    root.update()
    switch.event_generate("<Left>")
    assert frame.schedule_view.get() == "By Job"
    assert tree.selection() == (line.line_id,) and tree.parent(line.line_id) == ""
    switch.event_generate("<space>")
    assert tree.parent(line.line_id) == parent


def test_blankets_horizontal_scrollbar_is_visible_and_controls_table(frame):
    root = frame.winfo_toplevel()
    root.geometry("1000x600")
    root.deiconify()
    tree = frame.blanket_tree
    frame.notebook.select(tree.master.master)
    root.update()
    scrollbar = next(child for child in tree.master.winfo_children()
                     if isinstance(child, ttk.Scrollbar) and str(child.cget("orient")) == "horizontal")
    assert scrollbar.winfo_ismapped()
    assert scrollbar.winfo_y() >= tree.winfo_y() + tree.winfo_height()
    assert tree.xview()[1] < 1
    root.tk.call(scrollbar.cget("command"), "moveto", 1)
    root.update()
    assert tree.xview()[0] > 0
    assert tree.xview()[1] == 1
    assert scrollbar.get() == pytest.approx(tree.xview())
    root.tk.call(scrollbar.cget("command"), "moveto", 0)
    root.update()
    assert tree.xview()[0] == 0


def test_production_billing_columns_filters_search_and_sort_stay_independent(frame):
    from master_schedule.gui import _BILLING_STATUSES
    from master_schedule.schedule_model import ALL_STATUSES

    active = frame._rows[0]
    active.board_location = "Material"
    active.invoices = [invoice(qty=10)]
    frame._populate()
    assert not set(_BILLING_STATUSES).intersection(ALL_STATUSES)
    assert frame.tree.set(active.line_id, "status") == "IN PROCESS"
    assert frame.tree.set(active.line_id, "billing") == "INVOICED"
    frame.status_var.set("IN PROCESS")
    frame.billing_var.set("INVOICED")
    assert frame.tree.get_children() == (active.line_id,)
    assert frame.calendar_view.rows == [active]
    assert "Billing: INVOICED" in frame.calendar_view.groups[0].details
    assert [match.id for match in frame._search_records("INVOICED")] == [active.line_id]
    frame.billing_var.set("PAID")
    assert frame.calendar_view.rows == []
    frame.billing_var.set("(All)")
    frame.status_var.set("(All)")
    active.invoices[0].quantity = 4
    frame.search_var.set("PARTIAL")
    assert frame.tree.get_children() == (active.line_id,)
    frame.search_var.set("")
    frame._sort_by("billing")
    assert frame.tree.get_children()[-1] == active.line_id
    frame._sort_by("billing")
    assert frame.tree.get_children()[0] == active.line_id


def test_invoice_number_filters_schedule_and_respects_closed_toggle(frame):
    active, closed = frame._rows[0], next(row for row in frame._all_rows if row.closed)
    active.invoices = [
        invoice(identity="SMT261005", qty=4),
        invoice(identity="SMT261006", qty=6),
    ]
    closed.invoices = [invoice(identity="SMT261005", qty=10)]
    frame.search_var.set("smt261005")
    assert frame.tree.get_children() == (active.line_id,)
    assert frame.calendar_view.rows == [active]
    matches = frame._search_records("smt261005")
    assert [match.id for match in matches] == [active.line_id]
    frame._pick_record(matches[0])
    assert frame.tree.selection() == (active.line_id,)
    frame.search_var.set("smt261005")
    frame.show_closed_var.set(True)
    frame.refresh()
    assert set(frame.tree.get_children()) == {active.line_id, closed.line_id}
    assert {row.line_id for row in frame.calendar_view.rows} == {active.line_id, closed.line_id}
    frame.customer_var.set("Nobody")
    assert frame.tree.get_children() == ()


def test_paid_billing_does_not_enable_close_until_board_delivered(frame):
    active = frame._rows[0]
    active.invoices = [invoice(qty=10, paid="2026-10-02")]
    active.board_location = "Complete"
    active.board_has_steps = True
    active.board_unfinished = False
    frame._populate()
    frame.tree.selection_set(active.line_id)
    frame._update_buttons()
    assert frame.close_button.instate(["disabled"])
    assert frame.payment_button.instate(["disabled"])
    active.board_location = "Delivered"
    frame._populate()
    assert not frame.close_button.instate(["disabled"])


def test_billing_and_production_filters_reuse_board_snapshot(frame, monkeypatch):
    from master_schedule.board_model import STAGES, BoardCard

    active = frame._rows[0]
    active.board_location = "Material"
    active.invoices = [invoice(qty=10)]
    loads = []

    def load(rows):
        loads.append([entry.line_id for entry in rows])
        return STAGES, [BoardCard(entry, location=entry.board_location or "New") for entry in rows], []

    monkeypatch.setattr("master_schedule.board_view.BoardStore.load_state", load)
    frame.notebook.select(frame.board_view)
    frame.winfo_toplevel().update()
    assert len(loads) == 1
    frame.billing_var.set("INVOICED")
    frame.status_var.set("IN PROCESS")
    assert [card.row for card in frame.board_view.cards] == [active]
    frame.billing_var.set("PAID")
    assert frame.board_view.cards == []
    frame.billing_var.set("(All)")
    frame.status_var.set("(All)")
    assert len(frame.board_view.cards) == len(frame._rows)
    assert len(loads) == 1


def test_calendar_context_submenus_keep_correct_line_targets(frame, monkeypatch):
    opened = []
    frame._on_open_job = lambda po, line: opened.append((po, line))
    frame._on_open_po = lambda po: opened.append(po)
    captured = []
    monkeypatch.setattr(frame, "_popup_menu", lambda menu, event: captured.append(menu))
    group = next(group for group in frame.calendar_view.groups
                 if group.due == date(2026, 10, 20) and group.purchase_order_id == "po-1")
    frame._show_calendar_context(group, SimpleNamespace(x_root=0, y_root=0))
    menu = captured[0]
    menu.invoke(0)
    assert opened == ["po-1"]
    submenus = [frame.nametowidget(menu.entrycget(index, "menu"))
                for index in range(menu.index(tk.END) + 1) if menu.type(index) == "cascade"]
    assert len(submenus) == 2
    for submenu in submenus:
        index = next(index for index in range(submenu.index(tk.END) + 1)
                     if submenu.type(index) == "command"
                     and submenu.entrycget(index, "label") == "Open in Job Builder...")
        submenu.invoke(index)
    assert opened[1:] == [("po-1", "line-1"), ("po-1", "line-2")]
    menu.destroy()


def test_single_group_reuses_line_actions_and_tooltip(frame, monkeypatch):
    captured = []
    monkeypatch.setattr(frame, "_popup_menu", lambda menu, event: captured.append(menu))
    group = next(group for group in frame.calendar_view.groups if group.due == date(2026, 10, 21))
    frame._show_calendar_context(group, SimpleNamespace(x_root=0, y_root=0))
    menu = captured[0]
    labels = [menu.entrycget(index, "label") for index in range(menu.index(tk.END) + 1)
              if menu.type(index) == "command"]
    assert "Open in PO Builder..." in labels
    assert "Edit Comment..." in labels
    assert "Close Line" in labels
    assert frame._selected_row().line_id == "later"
    menu.destroy()
    root = frame.winfo_toplevel()
    root.geometry("1000x700")
    root.deiconify()
    frame.notebook.select(frame.calendar_view)
    root.update()
    listing = frame.calendar_view.day_lists[date(2026, 10, 20)]
    box = listing.bbox(0)
    listing.event_generate("<Motion>", x=5, y=box[1] + 2)
    tooltip = next(tip for tip in frame.calendar_view.tooltips if tip.widget is listing)
    assert "Example Customer" in tooltip.text
    tooltip.show()
    assert tooltip.window is not None
    frame.calendar_view.move_month(1)
    assert tooltip.window is None


@pytest.mark.parametrize("mode", [PO_DUE, INVOICE_DUE])
@pytest.mark.parametrize("line_count", [1, 2])
def test_calendar_open_invoice_direct_deduplicates_shared_invoice(frame, monkeypatch, mode, line_count):
    opened = []
    frame._on_open_invoice = opened.append
    entries = [row(f"line-{index}", invoices=[invoice()]) for index in range(1, line_count + 1)]
    group = group_due_rows(entries, mode)[0]
    captured = []
    monkeypatch.setattr(frame, "_popup_menu", lambda menu, event: captured.append(menu))
    monkeypatch.setattr("master_schedule.gui._ChoiceDialog",
                        lambda *a, **kw: pytest.fail("One unique invoice must open without a chooser"))
    frame._show_calendar_context(group, SimpleNamespace(x_root=0, y_root=0))
    menu = captured[0]
    menu.invoke("Review Invoice...")
    assert opened == ["inv"]
    menu.destroy()


def test_calendar_invoice_chooser_selects_correct_invoice_and_can_cancel(frame, monkeypatch):
    opened = []
    frame._on_open_invoice = opened.append
    entries = [row(invoices=[invoice()]),
               row("line-2", invoices=[invoice("second")])]
    # Duplicate display numbers/dates must still produce distinct choices.
    entries[1].invoices[0].invoice_number = "INV"
    group = group_due_rows(entries)[0]
    captured = []
    monkeypatch.setattr(frame, "_popup_menu", lambda menu, event: captured.append(menu))
    choices = []

    def choose(parent, title, prompt, labels, default):
        choices.append(labels)
        return SimpleNamespace(result=labels[-1])

    monkeypatch.setattr("master_schedule.gui._ChoiceDialog", choose)
    frame._show_calendar_context(group, SimpleNamespace(x_root=0, y_root=0))
    menu = captured[0]
    menu.invoke("Review Invoice...")
    assert opened == ["second"]
    assert len(choices[0]) == 2
    monkeypatch.setattr("master_schedule.gui._ChoiceDialog", lambda *a: SimpleNamespace(result=None))
    menu.invoke("Review Invoice...")
    assert opened == ["second"]
    menu.destroy()


@pytest.mark.parametrize("line_count", [1, 2])
def test_invoice_calendar_action_uses_only_clicked_date_and_disables_projection(frame, monkeypatch, line_count):
    opened = []
    frame._on_open_invoice = opened.append
    entries = [row(f"line-{index}", invoices=[invoice(), invoice("later-invoice", day="2026-10-10")],
                   terms="NET15") for index in range(1, line_count + 1)]
    captured = []
    monkeypatch.setattr(frame, "_popup_menu", lambda menu, event: captured.append(menu))
    for group in group_due_rows(entries, INVOICE_DUE):
        frame._show_calendar_context(group, SimpleNamespace(x_root=0, y_root=0))
        menu = captured[-1]
        expected = group.invoice_items[0].invoice
        assert menu.entrycget("Review Invoice...", "state") == ("normal" if expected else "disabled")
        menu.invoke("Review Invoice...")
        if expected:
            assert opened[-1] == expected.invoice_id
        menu.destroy()
    assert opened == ["inv", "later-invoice"]


def test_calendar_open_invoice_reports_failure(frame, monkeypatch):
    def fail(identity):
        raise ValueError("Invoice no longer exists.")

    frame._on_open_invoice = fail
    errors = []
    captured = []
    monkeypatch.setattr("master_schedule.gui.messagebox.showerror",
                        lambda *args, **kw: errors.append(args))
    monkeypatch.setattr(frame, "_popup_menu", lambda menu, event: captured.append(menu))
    group = group_due_rows([row(invoices=[invoice()]), row("line-2")])[0]
    frame._show_calendar_context(group, SimpleNamespace(x_root=0, y_root=0))
    captured[0].invoke("Review Invoice...")
    assert errors == [("Open Invoice", "Invoice no longer exists.")]
    captured[0].destroy()


def test_busy_day_scrolls_and_calendar_month_navigation(frame):
    rows = [row(str(index), str(index), f"PO-{index}") for index in range(30)]
    view = frame.calendar_view
    root = frame.winfo_toplevel()
    root.geometry("1000x600")
    root.deiconify()
    frame.notebook.select(view)
    root.update()
    view.set_rows(rows)
    root.update()
    listing = view.day_lists[date(2026, 10, 20)]
    assert listing.size() == 30
    listing.yview_moveto(1)
    root.update()
    assert listing.yview()[1] == 1
    assert listing.yview()[0] > 0
    scrollbar = next(child for child in listing.master.winfo_children()
                     if isinstance(child, ttk.Scrollbar))
    assert scrollbar.winfo_ismapped()
    empty = view.day_lists[date(2026, 10, 1)]
    scrollbar = next(child for child in empty.master.winfo_children()
                     if isinstance(child, ttk.Scrollbar))
    assert not scrollbar.winfo_ismapped()
    assert next(iter(view.day_lists)).weekday() == 6
    view.month = date(2026, 12, 1)
    view.move_month(1)
    assert view.month == date(2027, 1, 1)
    view.move_month(-1)
    assert view.month == date(2026, 12, 1)


def test_line_context_menu_order_matches_bottom_actions(frame):
    frame._on_open_part = frame._on_deliver = frame._on_open_invoice = lambda *args: None
    menu = frame._line_context_menu("line-1")
    items = [None if menu.type(index) == "separator" else menu.entrycget(index, "label")
             for index in range(menu.index(tk.END) + 1)]
    assert items == [
        "Open in Part Builder...", "Open in PO Builder...", "Open in Job Builder...",
        "Open in Invoice Builder...", "Review Invoice...", None,
        "Open PO Folder", "Open Part Folder", "Open Job Folder", "Gather Documents...", None,
        "Set Status...", "Edit Comment...", "Record Payment...", None,
        "Close Line", "Reopen Line",
    ]
    assert menu.entrycget("Open in Invoice Builder...", "state") == "normal"
    assert menu.entrycget("Record Payment...", "state") == "disabled"
    buttons = [child.cget("text") for child in frame.open_button.master.pack_slaves()
               if isinstance(child, (ttk.Button, ttk.Menubutton))]
    assert buttons == ["Open...", "Set Status...", "Edit Comment...", "Record Payment...",
                       "Close Line", "Reopen Line"]


def test_popup_stays_alive_until_next_context_menu(frame, monkeypatch):
    event = SimpleNamespace(x_root=0, y_root=0)
    first = frame._line_context_menu("line-1")
    monkeypatch.setattr(first, "tk_popup", lambda *args: None)
    frame._popup_menu(first, event)
    assert first.winfo_exists()
    second = frame._line_context_menu("line-2")
    monkeypatch.setattr(second, "tk_popup", lambda *args: None)
    frame._popup_menu(second, event)
    assert not first.winfo_exists()
    assert second.winfo_exists()


def invoice(identity="inv", day="2026-10-01", terms="NET30", qty=4, paid=""):
    return InvoiceRef(identity, identity.upper(), day, terms, paid, qty, 2.0)


@pytest.mark.parametrize("terms,expected,fallback", [
    ("NET15", date(2026, 11, 4), False),
    ("NET45", date(2026, 12, 4), False),
    ("Due on Receipt", date(2026, 10, 20), False),
    ("", date(2026, 11, 19), True),
    ("unknown", date(2026, 11, 19), True),
    ("NET999999999999999999999", date(2026, 11, 19), True),
])
def test_projected_dates_use_customer_terms_then_net30(terms, expected, fallback):
    groups = group_due_rows([row(terms=terms)], INVOICE_DUE)
    assert len(groups) == 1
    assert groups[0].due == expected
    item = groups[0].invoice_items[0]
    assert item.quantity == 10 and item.invoice is None
    assert item.fallback_terms == fallback
    assert "Projected invoice due date:" in groups[0].details
    assert expected.isoformat() in groups[0].details
    assert "PO due date: 2026-10-20" in groups[0].details
    if fallback:
        assert "NET30 fallback" in groups[0].details


def test_invoice_mode_splits_actual_and_remaining_and_preserves_po_grouping():
    entry = row(invoices=[invoice(), invoice("inv2", day="2026-10-10", qty=2)], terms="NET15")
    groups = group_due_rows([entry], INVOICE_DUE)
    assert [group.due for group in groups] == [date(2026, 10, 31), date(2026, 11, 4), date(2026, 11, 9)]
    assert [group.invoice_items[0].quantity for group in groups] == [4, 4, 2]
    assert groups[0].label == groups[1].label == groups[2].label == "PO-100"
    assert "Invoice INV" in groups[0].details
    assert "Projected" not in groups[0].details
    assert "Projected invoice due date" in groups[1].details
    assert [group.due for group in group_due_rows([entry], PO_DUE)] == [date(2026, 10, 20)]
    same_date = row(invoices=[invoice(qty=4), invoice("inv2", qty=6)])
    groups = group_due_rows([same_date], INVOICE_DUE)
    assert len(groups) == 1 and len(groups[0].rows) == 1
    assert len(groups[0].invoice_items) == 2


def test_invoice_mode_no_phantom_projection_for_paid_closed_or_blanket():
    assert invoice_due_items([row(order_type="Blanket")]) == []
    assert invoice_due_items([row(closed=True)]) == []
    assert invoice_due_items([row(manual_status="BLANKET")]) == []
    items = invoice_due_items([row(invoices=[invoice(qty=10, paid="2026-10-10")])])
    assert len(items) == 1 and items[0].invoice.is_paid
    assert group_due_rows([row(due="", terms="NET15")], INVOICE_DUE)[0].due is None
    actual_unknown = row(invoices=[invoice(qty=10, terms="unknown")])
    group = group_due_rows([actual_unknown], INVOICE_DUE)[0]
    assert group.due is None
    assert "NET30 fallback" not in group.details
    extreme = row(invoices=[invoice(qty=10, terms="NET999999999999999999")])
    assert group_due_rows([extreme], INVOICE_DUE)[0].due is None


def test_actual_and_projection_same_date_group_without_duplicate_actions():
    entry = row(due="2026-10-01", terms="NET30", invoices=[invoice()])
    groups = group_due_rows([entry], INVOICE_DUE)
    assert len(groups) == 1
    assert len(groups[0].rows) == 1
    assert len(groups[0].invoice_items) == 2
    assert [item.quantity for item in groups[0].invoice_items] == [4, 6]
    assert "Projected invoice due date" in groups[0].details
    assert "Invoice INV" in groups[0].details


def test_invoice_colors_do_not_change_schedule_or_po_due_colors(frame):
    today = date.today()
    recent = (today - timedelta(days=28)).isoformat()
    entry = row(due=(today + timedelta(days=20)).isoformat(), invoices=[invoice(day=recent)])
    assert entry.tag(today) == "invoice_soon"
    for tag, role in SCHEDULE_COLOR_ROLES.items():
        assert str(frame.tree.tag_configure(tag, "foreground")) == palette()[role]
    po = group_due_rows([entry])[0]
    assert po.color(palette()) == palette()["invoice_soon"]
    groups = group_due_rows([entry], INVOICE_DUE)
    actual = next(group for group in groups if group.invoice_items[0].invoice is not None)
    projected = next(group for group in groups if group.invoice_items[0].invoice is None)
    assert actual.color(palette()) == palette()["calendar_due_soon"]
    assert projected.color(palette()) != palette()["invoice_soon"]
    entry.invoices[0].paid_date = today.isoformat()
    assert actual.color(palette()) == palette()["calendar_paid"]
    entry.traveler_out_of_sync = True
    assert actual.color(palette()) == palette()["calendar_overdue"]


@pytest.mark.parametrize("offset,role", [
    (-1, "calendar_overdue"), (0, "calendar_due_soon"),
    (5, "calendar_due_soon"), (6, "note"),
])
@pytest.mark.parametrize("closed", [False, True])
def test_invoice_urgency_boundaries(offset, role, closed):
    day = (date.today() + timedelta(days=offset)).isoformat()
    entry = row(closed=closed, invoices=[invoice(day=day, terms="Due on Receipt", qty=10)])
    group = group_due_rows([entry], INVOICE_DUE)[0]
    if closed and offset == 6:
        role = "disabled_fg"
    from qms_common.theme import PALETTES
    for colors in PALETTES.values():
        assert group.color(colors) == colors[role]


@pytest.mark.parametrize("closed", [False, True])
def test_all_paid_groups_are_green_even_after_due_date(closed):
    entry = row(closed=closed, invoices=[invoice(day="2000-01-01", qty=10, paid="2000-02-01")])
    group = group_due_rows([entry], INVOICE_DUE)[0]
    from qms_common.theme import PALETTES
    for colors in PALETTES.values():
        assert group.color(colors) == colors["calendar_paid_closed" if closed else "calendar_paid"]


@pytest.mark.parametrize("offset,role", [
    (-1, "calendar_overdue"), (5, "calendar_due_soon"), (6, "note"),
])
def test_mixed_paid_unpaid_group_never_hides_unpaid_urgency(offset, role):
    day = (date.today() + timedelta(days=offset)).isoformat()
    entry = row(invoices=[
        invoice(day=day, terms="Due on Receipt", qty=4, paid=date.today().isoformat()),
        invoice("unpaid", day=day, terms="Due on Receipt", qty=6),
    ])
    group = group_due_rows([entry], INVOICE_DUE)[0]
    assert len(group.invoice_items) == 2
    assert group.color(palette()) == palette()[role]


def test_projection_in_paid_group_does_not_turn_green():
    day = date.today().isoformat()
    entry = row(due=day, terms="Due on Receipt", invoices=[
        invoice(day=day, terms="Due on Receipt", qty=4, paid=day),
    ])
    group = group_due_rows([entry], INVOICE_DUE)[0]
    assert group.color(palette()) == palette()["calendar_due_soon"]
    assert "Projected invoice due date" in group.details


def test_closed_paid_invoice_visible_without_changing_shared_filters(frame):
    closed = next(row for row in frame._all_rows if row.closed)
    closed.invoices = [invoice(qty=10, paid="2026-10-10")]
    closed.customer = "Closed Customer"
    frame.refresh()
    view = frame.calendar_view
    assert not frame.show_closed_var.get()
    assert not frame.tree.exists(closed.line_id)
    assert not any(closed in group.rows for group in view.groups)
    view.mode_var.set(INVOICE_DUE)
    group = next(group for group in view.groups if closed in group.rows)
    assert group.color(palette()) == palette()["calendar_paid_closed"]
    closed.invoices[0].paid_date = ""
    frame._populate()
    assert not any(closed in group.rows for group in view.groups)
    closed.invoices[0].paid_date = "2026-10-10"
    frame._populate()
    frame.status_var.set("NEW")
    assert not any(closed in group.rows for group in view.groups)
    frame.status_var.set("(All)")
    frame.customer_var.set("Closed Customer")
    assert len(view.groups) == 1
    frame.search_var.set("no match")
    assert not view.groups
    frame.search_var.set("")
    frame.billing_var.set("INVOICED")
    assert not view.groups
    frame.billing_var.set("PAID")
    assert len(view.groups) == 1
    opened = []
    frame._on_open_invoice = lambda identity: opened.append(identity)
    menu = frame._line_context_menu(closed.line_id)
    menu.invoke("Review Invoice...")
    assert opened == ["inv"]
    assert not frame.show_closed_var.get()
    menu.invoke("Show in Schedule...")
    assert frame.show_closed_var.get()
    assert frame.tree.selection() == (closed.line_id,)
    menu.destroy()
    frame.show_closed_var.set(False)
    frame.refresh()
    view.mode_var.set(PO_DUE)
    assert view.groups == []


def test_toggle_and_today_highlight(frame):
    view = frame.calendar_view
    view.today()
    listing = view.day_lists[date.today()]
    cell = listing.master.master
    label = next(child for child in cell.winfo_children() if isinstance(child, tk.Label))
    assert label.cget("background") == palette()["select_bg"]
    assert label.cget("foreground") == palette()["select_fg"]
    view.mode_var.set(INVOICE_DUE)
    assert all(group.invoice_items for group in view.groups)
    frame.search_var.set("PART-2")
    assert len(view.groups) == 1
    assert view.groups[0].rows[0].part_number == "PART-2"
    view.mode_var.set(PO_DUE)
    assert view.groups[0].due == date(2026, 10, 20)


def test_today_and_status_colors_follow_light_and_dark_themes(frame):
    from qms_common.theme import DARK, LIGHT, PALETTES, apply_theme

    root = frame.winfo_toplevel()
    view = frame.calendar_view
    try:
        for mode in (DARK, LIGHT):
            apply_theme(root, mode)
            view.today()
            label = next(child for child in view.day_lists[date.today()].master.master.winfo_children()
                         if isinstance(child, tk.Label))
            assert label.cget("background") == PALETTES[mode]["select_bg"]
            for tag, role in SCHEDULE_COLOR_ROLES.items():
                assert str(frame.tree.tag_configure(tag, "foreground")) == PALETTES[mode][role]
            view.mode_var.set(INVOICE_DUE)
            view.set_rows([
                row("paid", "paid", "PAID", invoices=[invoice(qty=10, paid="2026-10-10")]),
                row("closed-paid", "closed-paid", "CLOSED-PAID", closed=True,
                    invoices=[invoice(qty=10, paid="2026-10-10")]),
            ])
            view.month = date(2026, 10, 1)
            view.render()
            listing = view.day_lists[date(2026, 10, 31)]
            assert listing.itemcget(0, "foreground") == PALETTES[mode]["calendar_paid_closed"]
            assert listing.itemcget(1, "foreground") == PALETTES[mode]["calendar_paid"]
    finally:
        apply_theme(root, LIGHT)


def test_showing_the_tab_reloads_only_after_the_database_changes(frame, monkeypatch):
    reloads = []
    original = frame.refresh
    monkeypatch.setattr(frame, "refresh", lambda: reloads.append(1) or original())
    frame.refresh()
    frame._refresh_if_changed()
    assert reloads == [1]
    with database.open_connection() as connection:
        connection.execute("CREATE TABLE schedule_change_probe (value)")
    frame._refresh_if_changed()
    assert reloads == [1, 1]
    frame._refresh_if_changed()
    assert reloads == [1, 1]


def test_calendar_draws_once_on_open_and_again_on_theme_change(frame, monkeypatch):
    from master_schedule.calendar_view import ScheduleCalendar
    from qms_common.theme import DARK, LIGHT, apply_theme

    root = frame.winfo_toplevel()
    renders = []
    original = ScheduleCalendar.render
    monkeypatch.setattr(ScheduleCalendar, "render", lambda self: renders.append(self) or original(self))
    view = MasterScheduleFrame(root).calendar_view
    assert renders == [view]
    try:
        apply_theme(root, DARK)
        assert renders.count(view) == 2
    finally:
        apply_theme(root, LIGHT)
