"""Smoke tests for the master front end shell.

These construct a real (offscreen) Tk window, so they only run where a display is available -
which is fine for this project, since it's used interactively on Windows machines, not in a
headless CI pipeline.
"""

import tkinter as tk
import pytest

from master_front_end.module_registry import GROUPS, MODULES
from master_front_end.shell import MasterShell
from qms_common import database
from qms_common.theme import DARK, LIGHT, PALETTES, apply_theme


@pytest.fixture(autouse=True)
def isolated_database(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "shell.sqlite3"))


@pytest.mark.parametrize("module_id", [
    "part_builder", "quote_builder", "po_builder", "job_traveler",
    "inspection_front_end", "invoicing", "customer_registry", "material_certificates", "material_planner",
    "master_schedule", "time_tracker",
])
def test_module_controls_fit_scrollable_viewport_on_scaled_display(module_id, tmp_path, monkeypatch):
    from qms_common import database

    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "erp.sqlite3"))
    root = tk.Tk()
    try:
        root.tk.call("tk", "scaling", 2.0)
        shell = MasterShell(root)
        root.geometry("1000x600")
        shell.open_module(module_id)
        root.update()
        viewport = shell._viewports[module_id]
        content = shell._containers[module_id]
        assert content.winfo_height() >= content.winfo_reqheight()
        # Screens scroll vertically only; wide tables keep their own horizontal scrollbars.
        assert content.winfo_width() == viewport.canvas.winfo_width()
        assert not viewport.horizontal_scrollbar.winfo_ismapped()
        viewport.canvas.yview_moveto(1)
        root.update()
        assert content.winfo_rooty() + content.winfo_height() <= viewport.canvas.winfo_rooty() + viewport.canvas.winfo_height()
        if module_id == "part_builder":
            assert viewport.scrollbar.winfo_ismapped()
            frame = content.winfo_children()[0]
            assert frame.part_cost_label.winfo_rooty() >= viewport.canvas.winfo_rooty()
            assert (
                frame.part_cost_label.winfo_rooty() + frame.part_cost_label.winfo_height()
                <= viewport.canvas.winfo_rooty() + viewport.canvas.winfo_height()
            )
        shell.open_module("customer_registry" if module_id == "master_schedule" else "master_schedule")
        root.update()
        assert not viewport.winfo_ismapped()
        shell.open_module(module_id)
        root.update()
        assert viewport.winfo_ismapped()
    finally:
        root.destroy()


def test_part_builder_is_the_first_module():
    """Part Builder must be first, since MasterShell opens on the first module in MODULES."""
    assert MODULES[0].module_id == "part_builder"
    assert MODULES[0].label == "Part Builder"


def test_ctrl_s_saves_active_builder_without_saving_hidden_edits():
    from part_builder.persistence import PartBuildStore
    from quote_builder.persistence import QuoteStore

    root = tk.Tk()
    try:
        shell = MasterShell(root)
        part = shell._containers["part_builder"].winfo_children()[0]
        part.part_number_var.set("UNSAVED-PART")
        shell.open_module("quote_builder")
        quote = shell._containers["quote_builder"].winfo_children()[0]
        quote.quote_number_var.set("SHORTCUT-QUOTE")
        quote.requested_by_var.set("Before save")
        quote.date_requested_entry.focus_force()
        root.update()
        quote.date_requested_entry.event_generate("<Control-s>")

        assert quote.current_quote_id is not None
        assert QuoteStore.load(quote.current_quote_id).requested_by == "Before save"
        assert part.current_build_id is None
        assert PartBuildStore.list_summaries() == []
        quote.requested_by_var.set("After save")
        quote.date_requested_entry.event_generate("<Control-s>")
        assert QuoteStore.load(quote.current_quote_id).requested_by == "Before save"
        quote.date_requested_entry.event_generate("<KeyRelease-s>")
        quote.date_requested_entry.event_generate("<Control-s>")
        assert QuoteStore.load(quote.current_quote_id).requested_by == "After save"
        assert len(QuoteStore.list_summaries()) == 1
        quote.date_requested_entry.event_generate("<KeyRelease-s>")

        shell.open_module("part_builder")
        part.focus_force()
        root.update()
        part.event_generate("<Control-s>")
        assert PartBuildStore.load(part.current_build_id).part_number == "UNSAVED-PART"
    finally:
        root.destroy()


def test_ctrl_s_keeps_normal_save_validation(monkeypatch):
    from part_builder import gui
    from part_builder.persistence import PartBuildStore

    errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))
    root = tk.Tk()
    try:
        shell = MasterShell(root)
        part = shell._containers["part_builder"].winfo_children()[0]
        part.part_number_var.set("")
        part.focus_force()
        root.update()
        part.event_generate("<Control-s>")
        assert errors == [("Save Part Build", "Part # is required before saving.")]
        assert part.current_build_id is None
        assert PartBuildStore.list_summaries() == []
    finally:
        root.destroy()


def test_rankings_chart_fits_shell_and_uses_two_thirds_of_available_pane(tmp_path, monkeypatch):
    from crystal_ball.gui import CrystalBallFrame
    from crystal_ball.persistence import CrystalBallStore
    from crystal_ball.projection_model import HistoryEntry, PartRecord
    from qms_common import database

    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "erp.sqlite3"))
    monkeypatch.setattr(CrystalBallStore, "load_parts", lambda: [
        PartRecord("Customer with a long name", "Part with a long description", "A",
                   history={2024: HistoryEntry(2024, 10, 200), 2025: HistoryEntry(2025, 20, 440)})
    ])
    root = tk.Tk()
    try:
        root.tk.call("tk", "scaling", 2.0)
        shell = MasterShell(root)
        shell.open_module("crystal_ball")
        frame = shell._containers["crystal_ball"].winfo_children()[0]
        assert isinstance(frame, CrystalBallFrame)
        frame.notebook.select(1)
        chart = frame.ranking_trend
        chart.metric_var.set("Average price / part")
        chart._change_metric()
        chart.adjusted_var.set(True)
        chart.render()
        for size in ("1300x800", "1000x600", "1400x950"):
            root.geometry(size)
            root.update()
            viewport = shell._viewports["crystal_ball"]
            assert not viewport.scrollbar.winfo_ismapped()
            assert viewport.canvas.yview() == (0.0, 1.0)
            assert chart.chart.winfo_height() >= 90
            for widget in (chart.chart, chart):
                assert widget.winfo_rooty() >= viewport.canvas.winfo_rooty()
                assert (widget.winfo_rooty() + widget.winfo_height()
                        <= viewport.canvas.winfo_rooty() + viewport.canvas.winfo_height())
            panes = frame.ranking_panes
            assert panes.sashpos(0) / panes.winfo_height() == pytest.approx(1 / 3, abs=.03)
        panes.sashpos(0, int(panes.winfo_height() * .25))
        frame._remember_ranking_split(None)
        root.geometry("1300x800")
        root.update()
        assert panes.sashpos(0) / panes.winfo_height() == pytest.approx(.25, abs=.03)
        frame.notebook.select(0)
        root.update()
        assert frame.pack_propagate()
        frame.notebook.select(1)
        root.update()
        assert not frame.pack_propagate()
        assert not viewport.scrollbar.winfo_ismapped()
    finally:
        root.destroy()


def test_module_ids_are_unique():
    module_ids = [entry.module_id for entry in MODULES]
    assert len(module_ids) == len(set(module_ids))


def test_help_toolbar_manual_update_check_and_close_cancellation(tmp_path, monkeypatch):
    from qms_common import database

    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "erp.sqlite3"))
    root = tk.Tk()
    try:
        shell = MasterShell(root)
        calls = []
        monkeypatch.setattr(shell.update_checker, "check", lambda *, manual=False: calls.append(manual))
        for module in ("part_builder", "master_schedule"):
            shell.open_module(module)
            root.update()
            button = next(child for child in shell.menu_ribbon.winfo_children()
                          if child.cget("text") == "Help")
            menu = root.nametowidget(button.cget("menu"))
            index = next(index for index in range(menu.index("end") + 1)
                         if menu.entrycget(index, "label") == "Check for Updates...")
            menu.invoke(index)
        assert calls == [True, True]
        shell.update_checker.schedule_startup()
        shell._cancel_backup()
        assert shell.update_checker._stopped
        assert shell.update_checker._after_id is None
    finally:
        root.destroy()


def test_expense_tracker_is_embedded_with_menu_and_close_guard(tmp_path, monkeypatch):
    from qms_common import database as suite_database
    from qms_common.database import create_database_file
    from expense_tracker.gui import ExpenseTrackerFrame
    from expense_tracker import gui as expense_gui

    monkeypatch.setattr(suite_database, "_database_path", create_database_file(tmp_path / "erp.sqlite3"))
    root = tk.Tk()
    try:
        shell = MasterShell(root)
        shell.open_module("expense_tracker")
        root.update()
        frame = shell._containers["expense_tracker"].winfo_children()[0]
        assert isinstance(frame, ExpenseTrackerFrame)
        assert [frame.notebook.tab(tab, "text") for tab in frame.notebook.tabs()] == ["Expense Entry", "Overview"]
        labels = [child.cget("text") for child in shell.menu_ribbon.winfo_children()
                  if child.winfo_class() == "TMenubutton"]
        assert "Expense Tracker" in labels
        frame.notes_var.set("Do not discard")
        monkeypatch.setattr(expense_gui.messagebox, "askyesnocancel", lambda *args, **kwargs: None)
        shell._close()
        assert root.winfo_exists()
        for size in ("1300x800", "1000x600"):
            root.geometry(size)
            for tab in (frame.entry_tab, frame.overview_tab):
                frame.notebook.select(tab)
                root.update()
                assert all(child.winfo_ismapped() for child in tab.content.winfo_children())
                tab.canvas.yview_moveto(1)
                root.update()
                bottom = tab.content.winfo_children()[-1]
                assert bottom.winfo_rooty() + bottom.winfo_height() <= tab.winfo_rooty() + tab.winfo_height()
    finally:
        root.destroy()


def test_every_module_belongs_to_a_known_group():
    for entry in MODULES:
        assert entry.group in GROUPS


def test_close_hides_the_window_before_the_slow_recovery_snapshot(monkeypatch):
    from master_front_end import shell as shell_module

    root = tk.Tk()
    try:
        shell = MasterShell(root)
        root.update()
        states, destroyed = [], []
        monkeypatch.setattr(shell_module, "create_recovery_snapshot", lambda: states.append(root.state()))
        monkeypatch.setattr(root, "destroy", lambda: destroyed.append(True))
        shell._close()
        assert states == ["withdrawn"] and destroyed
    finally:
        tk.Tk.destroy(root)


def test_failed_close_snapshot_shows_the_window_again_when_staying_open(monkeypatch):
    from master_front_end import shell as shell_module

    root = tk.Tk()
    try:
        shell = MasterShell(root)
        root.update()

        def fail():
            raise OSError("drive offline")

        asked = []
        monkeypatch.setattr(shell_module, "create_recovery_snapshot", fail)
        monkeypatch.setattr(shell_module.messagebox, "askyesno",
                            lambda *args, **kwargs: asked.append(root.state()) or False)
        shell._close()
        assert asked == ["normal"] and root.winfo_exists() and root.state() == "normal"
    finally:
        root.destroy()


def test_material_certificates_embed_and_guard_unsaved_changes(tmp_path, monkeypatch):
    from material_certificates import gui
    from qms_common import database

    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "erp.sqlite3"))
    root = tk.Tk()
    root.withdraw()
    try:
        shell = MasterShell(root)
        shell.open_module("material_certificates")
        frame = shell._containers["material_certificates"].winfo_children()[0]
        assert isinstance(frame, gui.CertificateRegistryFrame)
        entry = next(entry for entry in MODULES if entry.module_id == "material_certificates")
        assert entry.group == "Quality & Tooling"
        frame.variables["cert_number"].set("Unsaved")
        monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *a, **k: None)
        shell._close()
        assert root.winfo_exists()
    finally:
        root.destroy()


def test_po_builder_and_invoicing_are_in_job_pipeline():
    by_id = {entry.module_id: entry for entry in MODULES}
    assert by_id["po_builder"].group == "Job Pipeline"
    assert by_id["invoicing"].group == "Job Pipeline"


def test_metrology_library_and_tooling_library_are_in_quality_and_tooling():
    by_id = {entry.module_id: entry for entry in MODULES}
    assert by_id["metrology_library"].group == "Quality & Tooling"
    assert by_id["tooling_library"].group == "Quality & Tooling"


def test_shell_launches_with_part_builder_active():
    root = tk.Tk()
    try:
        shell = MasterShell(root)
        root.update()
        assert shell._active_module_id == "part_builder"
        assert shell._containers["part_builder"].winfo_ismapped()
    finally:
        root.destroy()


def test_sidebar_rows_include_group_headers_and_all_modules():
    root = tk.Tk()
    try:
        shell = MasterShell(root)
        module_ids_in_rows = [module_id for module_id in shell._row_module_ids if module_id is not None]
        assert module_ids_in_rows == [entry.module_id for entry in MODULES]
        # Every group header row must map to None (not selectable as a module).
        assert None in shell._row_module_ids
    finally:
        root.destroy()


def test_selecting_a_header_row_falls_back_to_the_active_module():
    root = tk.Tk()
    try:
        shell = MasterShell(root)
        root.update()
        header_row = shell._row_module_ids.index(None)
        shell.sidebar_list.selection_clear(0, "end")
        shell.sidebar_list.selection_set(header_row)
        shell.sidebar_list.event_generate("<<ListboxSelect>>")
        root.update()
        assert shell._active_module_id == "part_builder"
    finally:
        root.destroy()


def test_top_ribbon_is_themed_and_not_native_menu_bar():
    root = tk.Tk()
    try:
        apply_theme(root, DARK)
        shell = MasterShell(root)
        root.update()
        assert str(root.cget("menu")) == ""
        buttons = [child for child in shell.menu_ribbon.winfo_children() if child.winfo_class() == "TMenubutton"]
        labels = [button.cget("text") for button in buttons]
        assert labels[:3] == ["Database", "View", "Part Builder"]
        database_menu = root.nametowidget(buttons[0].cget("menu"))
        assert str(database_menu.cget("background")) == PALETTES[DARK]["field"]
    finally:
        apply_theme(root, LIGHT)
        root.destroy()


def test_toggling_dark_mode_rethemes_ribbon_dropdowns():
    root = tk.Tk()
    try:
        apply_theme(root, DARK)
        shell = MasterShell(root)
        root.update()
        buttons = [child for child in shell.menu_ribbon.winfo_children() if child.winfo_class() == "TMenubutton"]
        database_menu = root.nametowidget(buttons[0].cget("menu"))
        assert str(database_menu.cget("background")) == PALETTES[DARK]["field"]

        shell.dark_mode_var.set(False)
        shell._toggle_dark_mode()
        root.update()
        buttons = [child for child in shell.menu_ribbon.winfo_children() if child.winfo_class() == "TMenubutton"]
        database_menu = root.nametowidget(buttons[0].cget("menu"))
        assert str(database_menu.cget("background")) == PALETTES[LIGHT]["field"]
    finally:
        apply_theme(root, LIGHT)
        root.destroy()


def test_master_schedule_deliver_opens_the_line_in_invoice_builder(tmp_path, monkeypatch):
    from po_builder.persistence import PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder
    from qms_common import database as suite_database
    from qms_common.database import create_database_file

    monkeypatch.setattr(suite_database, "_database_path", create_database_file(tmp_path / "erp.sqlite3"))
    po = PurchaseOrder(po_number="77001", customer="Sampleton", date_received="2026-09-01")
    po.add_line_item("FIRST", "A", 10, "2026-10-15")
    po.add_line_item("SECOND", "B", 25, "2026-10-20")
    PurchaseOrderStore.save(po)
    second = po.line_items[1]
    from customer_registry.customer_model import Contact, Customer
    from customer_registry.persistence import CustomerStore

    CustomerStore.save(
        Customer(
            name="SAMPLETON",
            customer_code="SMT",
            default_terms="NET45",
            contacts=[Contact(name="Jane Smith", title="AP Clerk", invoice_attn=True)],
        ),
        as_new=True,
    )

    root = tk.Tk()
    try:
        shell = MasterShell(root)
        shell.open_module("master_schedule")
        root.update()
        schedule = shell._containers["master_schedule"].winfo_children()[0]
        schedule.tree.selection_set(second.entity_id)
        schedule._update_buttons()
        schedule._populate_open_menu()
        assert schedule.open_menu.entrycget(2, "state") == "normal"

        schedule._deliver()
        root.update()

        assert shell._active_module_id == "invoicing"
        selected_row = shell.sidebar_list.curselection()[0]
        assert shell._row_module_ids[selected_row] == "invoicing"
        invoicing = shell._containers["invoicing"].winfo_children()[0]
        assert invoicing.customer_po_var.get() == "77001"
        assert invoicing.po_lines_tree.selection() == (second.entity_id,)
        assert invoicing.invoice_quantity_var.get() == "25"
        assert invoicing.terms_var.get() == "NET45"  # from the customer's Default Terms
        assert invoicing.attn_var.get() == "Jane Smith, AP Clerk"
        assert invoicing.due_label.cget("text")  # date defaults to today, so the due date shows
    finally:
        root.destroy()


def test_inspection_settings_and_single_shared_guide(monkeypatch):
    from inspection_front_end import app
    from master_front_end import shell as shell_module

    calls = []
    monkeypatch.setattr(app, "show_stock_images", lambda parent: calls.append("stock"))
    monkeypatch.setattr(shell_module, "show_user_guide", lambda parent: calls.append("guide"))
    root = tk.Tk()
    root.withdraw()
    try:
        shell = MasterShell(root)
        for _ in range(2):
            shell.open_module("inspection_front_end")
            buttons = [child for child in shell.menu_ribbon.winfo_children()
                       if child.winfo_class() == "TMenubutton"]
            labels = [button.cget("text") for button in buttons]
            assert labels.count("Help") == 1 and labels.count("Settings") == 1
            menus = {button.cget("text"): root.nametowidget(button.cget("menu")) for button in buttons}
            entries = {}
            for name in ("Settings", "Help"):
                menu = menus[name]
                entries[name] = {
                    menu.entrycget(index, "label"): index
                    for index in range(menu.index("end") + 1) if menu.type(index) == "command"
                }
            assert {"User Guide...", "Guided Tour...", "Check for Updates..."} <= entries["Help"].keys()
            help_labels = [
                menus["Help"].entrycget(index, "label")
                for index in range(menus["Help"].index("end") + 1)
                if menus["Help"].type(index) == "command"
            ]
            assert sum("User Guide" in label for label in help_labels) == 1
            menus["Settings"].invoke(entries["Settings"]["Stock Inspection Images..."])
            menus["Help"].invoke(entries["Help"]["User Guide..."])
            shell.open_module("customer_registry")
            assert all(child.cget("text") != "Settings" for child in shell.menu_ribbon.winfo_children()
                       if child.winfo_class() == "TMenubutton")
        assert calls == ["stock", "guide", "stock", "guide"]
    finally:
        root.destroy()


def test_job_builder_starts_on_newest_po_and_preserves_selected_review(tmp_path, monkeypatch):
    from part_builder.part_model import PartBuild
    from part_builder.persistence import PartBuildStore
    from po_builder.persistence import PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder
    from qms_common import database as suite_database
    from qms_common.database import create_database_file

    monkeypatch.setattr(suite_database, "_database_path", create_database_file(tmp_path / "erp.sqlite3"))
    older = PurchaseOrder(po_number="90000", customer="Acme")
    older.add_line_item("OLD", "A", 5, "2026-10-01")
    PurchaseOrderStore.save(older)
    newest = PurchaseOrder(po_number="10000", customer="Acme")
    newest.add_line_item("NEW", "B", 12, "2026-11-01")
    PurchaseOrderStore.save(newest)

    root = tk.Tk()
    try:
        shell = MasterShell(root)
        shell.open_module("job_traveler")
        root.update()
        job_builder = shell._containers["job_traveler"].winfo_children()[0]
        assert job_builder.po_number_var.get() == "10000"
        assert job_builder.part_number_var.get() == "NEW"
        assert job_builder.quantity_var.get() == "12"
        assert len(job_builder.po_lines.tree.get_children()) == 1

        # User browses elsewhere; coming back doesn't yank them to the same PO again...
        job_builder.open_po_line(older.entity_id, older.line_items[0].entity_id)
        shell.open_module("po_builder")
        shell.open_module("job_traveler")
        root.update()
        assert job_builder.po_number_var.get() == "90000"

        # Newly entered POs also must not replace a deliberate review selection.
        brand_new = PurchaseOrder(po_number="55555", customer="Acme")
        build = PartBuild(part_number="NEWEST", revision="C", customer="Acme")
        PartBuildStore.save(build)
        brand_new.add_line_item("NEWEST", "C", 3, "2026-12-01", build.entity_id)
        PurchaseOrderStore.save(brand_new)
        shell.open_module("po_builder")
        shell.open_module("job_traveler")
        root.update()
        assert job_builder.po_number_var.get() == "90000"
        assert job_builder.open_po_line(brand_new.entity_id, brand_new.line_items[0].entity_id)
        assert job_builder.po_number_var.get() == "55555"

        shell.open_module("master_schedule")
        root.update()
        schedule = shell._containers["master_schedule"].winfo_children()[0]
        schedule.tree.selection_set(brand_new.line_items[0].entity_id)
        assert "Open in Job Builder..." in [entry[0] for entry in schedule._open_entries() if entry]
        schedule._open_in_job_builder()
        root.update()
        assert job_builder._review_line_id == brand_new.line_items[0].entity_id
        assert job_builder.quantity_var.get() == "3"
    finally:
        root.destroy()

def test_traveler_save_prepares_and_refreshes_inspection_without_losing_pending_edits(tmp_path, monkeypatch):
    from tkinter import messagebox
    from customer_registry.customer_model import Customer
    from customer_registry.persistence import CustomerStore
    from inspection_front_end.gui.job_info import JobInfoFrame
    from inspection_front_end.modules.excel_storage import (
        Characteristic, InspectionPlan, create_plan_workbook, load_workbook_data,
    )
    from job_traveler.scanning import scan_payload
    from part_builder.folders import ensure_part_build_folder
    from part_builder.part_model import PartBuild, OperationLine
    from part_builder.persistence import PartBuildStore
    from po_builder.persistence import PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder
    from qms_common import database, document_store

    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setenv("OPEN_ERP_DISABLE_DRAG_AND_DROP", "1")
    db = database.create_database_file(tmp_path / "erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", db)
    documents = document_store.setup_document_root(tmp_path / "Documents", database_path=db)
    CustomerStore.save(Customer(name="Example", customer_code="EX"))
    build = PartBuild(part_number="P-1", revision="A", customer="Example",
                      operation_lines=[OperationLine(op_type="Inspect")])
    PartBuildStore.save(build)
    order = PurchaseOrder(po_number="123", customer="Example")
    order.add_line_item("P-1", "A", 5, "2026-12-01", build.entity_id)
    PurchaseOrderStore.save(order)
    folder = ensure_part_build_folder(documents, build)
    create_plan_workbook(folder / "inspection_plan_A.xlsx", InspectionPlan(
        part_number="P-1", revision="A", customer="Example",
        characteristics=[Characteristic(balloon=1, nominal=1)],
    ))
    errors = []
    monkeypatch.setattr(messagebox, "showerror", lambda *a, **k: errors.append(a))
    monkeypatch.setattr(messagebox, "showinfo", lambda *a, **k: None)
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: True)
    monkeypatch.setattr("job_traveler.review_screen.offer_folder_move", lambda *a: None)
    root = tk.Tk()
    try:
        shell = MasterShell(root)
        shell.open_module("job_traveler")
        traveler = shell._containers["job_traveler"].winfo_children()[0]
        traveler.open_po_line(order.entity_id, order.line_items[0].entity_id)
        traveler._save_selected()
        path = folder / "P-1 INSPECTION PO 123.xlsx"
        assert path.is_file() and not errors
        shell.open_module("inspection_front_end")
        notebook = shell._containers["inspection_front_end"].winfo_children()[0]
        editor = next(child for child in notebook.winfo_children() if isinstance(child, JobInfoFrame))
        editor.traveler_scan_var.set(scan_payload(traveler.current_traveler_id))
        editor.scan_traveler()
        assert editor.current_job_path == path
        assert not editor.has_unsaved_changes() and not editor.plan_frame.has_unsaved_changes()
        order.line_items[0].quantity = 8
        PurchaseOrderStore.save(order)
        traveler._refresh_review()
        traveler._save_selected()
        assert not errors
        assert editor.quantity_var.get() == "8"
        editor.inspector_var.set("Pending inspector edit")
        order.line_items[0].quantity = 9
        PurchaseOrderStore.save(order)
        traveler._refresh_review()
        traveler._save_selected()
        assert errors and "pending changes" in errors[-1][1]
        assert editor.inspector_var.get() == "Pending inspector edit"
        assert load_workbook_data(path).batch.expected_quantity == 8
        assert len(list(folder.glob("*INSPECTION PO*.xlsx"))) == 1
    finally:
        root.destroy()


def test_po_builder_auto_loads_the_newest_po_into_a_blank_form(tmp_path, monkeypatch):
    from po_builder.persistence import PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder
    from qms_common import database as suite_database
    from qms_common.database import create_database_file

    monkeypatch.setattr(suite_database, "_database_path", create_database_file(tmp_path / "erp.sqlite3"))
    PurchaseOrderStore.save(PurchaseOrder(po_number="111", customer="Acme"))
    newest = PurchaseOrder(po_number="222", customer="Acme")
    newest.add_line_item("P1", "A", 4, "2026-11-01")
    PurchaseOrderStore.save(newest)
    PurchaseOrderStore.save(PurchaseOrder(po_number="INT261002-01", customer="Acme"))

    root = tk.Tk()
    try:
        shell = MasterShell(root)
        shell.open_module("po_builder")
        root.update()
        po_builder = shell._containers["po_builder"].winfo_children()[0]
        assert po_builder.current_po_id == newest.entity_id
        assert po_builder.po_number_var.get() == "222"
        assert len(po_builder.purchase_order.line_items) == 1

        # A deliberately blank "New PO" form isn't overwritten when coming back.
        monkeypatch.setattr("tkinter.messagebox.askyesno", lambda *args, **kwargs: True)
        po_builder._new_po()
        shell.open_module("part_builder")
        shell.open_module("po_builder")
        root.update()
        assert po_builder.current_po_id is None
        assert po_builder.po_number_var.get() == ""

        # A PO entered elsewhere since then is loaded into the blank form on the next visit.
        later = PurchaseOrder(po_number="333", customer="Acme")
        PurchaseOrderStore.save(later)
        shell.open_module("part_builder")
        shell.open_module("po_builder")
        root.update()
        assert po_builder.current_po_id == later.entity_id
    finally:
        root.destroy()

def test_master_schedule_open_in_part_builder_loads_or_starts_the_build(tmp_path, monkeypatch):
    from part_builder.part_model import PartBuild
    from part_builder.persistence import PartBuildStore
    from po_builder.persistence import PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder
    from qms_common import database as suite_database
    from qms_common.database import create_database_file

    monkeypatch.setattr(suite_database, "_database_path", create_database_file(tmp_path / "erp.sqlite3"))
    built = PartBuild(part_number="BUILT", revision="A", customer="SAMPLETON MATERIALS", description="Sleeve")
    PartBuildStore.save(built, as_new=True)
    po = PurchaseOrder(po_number="78051", customer="SAMPLETON MATERIALS", date_received="2026-07-10")
    has_build = po.add_line_item("built", "a", 10, "2026-12-31")
    no_build = po.add_line_item("NEWPART", "B", 5, "2026-12-31")
    PurchaseOrderStore.save(po)

    root = tk.Tk()
    try:
        shell = MasterShell(root)
        shell.open_module("master_schedule")
        root.update()
        schedule = shell._containers["master_schedule"].winfo_children()[0]

        schedule.tree.selection_set(has_build.entity_id)
        schedule._open_in_part_builder()
        root.update()
        assert shell._active_module_id == "part_builder"
        part_builder = shell._containers["part_builder"].winfo_children()[0]
        assert part_builder.current_build_id == built.entity_id
        assert part_builder.description_var.get() == "Sleeve"

        shell.open_module("master_schedule")
        root.update()
        schedule.tree.selection_set(no_build.entity_id)
        monkeypatch.setattr("part_builder.gui.messagebox.askyesno", lambda *args, **kwargs: True)
        schedule._open_in_part_builder()
        root.update()
        assert shell._active_module_id == "part_builder"
        assert part_builder.current_build_id is None
        assert (
            part_builder.customer_var.get(),
            part_builder.part_number_var.get(),
            part_builder.revision_var.get(),
        ) == ("SAMPLETON MATERIALS", "NEWPART", "B")
    finally:
        root.destroy()


def test_material_planner_opens_part_in_part_builder_and_picks_up_the_fix(tmp_path, monkeypatch):
    from part_builder.part_model import ExpenseLine, PartBuild
    from part_builder.persistence import PartBuildStore
    from po_builder.persistence import PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder
    from qms_common import database as suite_database
    from qms_common.database import create_database_file

    monkeypatch.setattr(suite_database, "_database_path", create_database_file(tmp_path / "erp.sqlite3"))
    build = PartBuild(part_number="P1", revision="A", customer="ACME")
    PartBuildStore.save(build, as_new=True)
    po = PurchaseOrder(po_number="B-1", customer="ACME", order_type="Blanket")
    po.add_line_item("P1", "A", 40, "2026-12-31")
    PurchaseOrderStore.save(po)

    root = tk.Tk()
    try:
        shell = MasterShell(root)
        shell.open_module("material_planner")
        root.update()
        planner = shell._containers["material_planner"].winfo_children()[0]
        planner.add_purchase_orders([po.entity_id])
        line = planner.plan.lines[0]
        assert line.problems() == ["Max cut missing", "Bar length missing"]
        assert planner.line_menu().entrycget(0, "label") == "Open in Part Builder..."

        planner.lines_tree.selection_set(line.entity_id)
        planner.open_in_part_builder()
        root.update()
        assert shell._active_module_id == "part_builder"
        part_builder = shell._containers["part_builder"].winfo_children()[0]
        assert part_builder.current_build_id == build.entity_id

        saved = PartBuildStore.load(build.entity_id)
        saved.expense_lines = [ExpenseLine(name="Bar", stock_kind="bar", bar_length_ft=6, cut_length_in=1.25)]
        PartBuildStore.save(saved)
        shell.open_module("material_planner")
        root.update()
        assert (line.max_cut_in, line.bar_length_in, line.problems()) == (1.25, 72.0, [])
    finally:
        root.destroy()


def test_database_menu_offers_document_folder_actions():
    root = tk.Tk()
    try:
        shell = MasterShell(root)
        root.update()
        buttons = [child for child in shell.menu_ribbon.winfo_children() if child.winfo_class() == "TMenubutton"]
        database_menu = root.nametowidget(buttons[0].cget("menu"))
        labels = [
            database_menu.entrycget(index, "label")
            for index in range(database_menu.index("end") + 1)
            if database_menu.type(index) == "command"
        ]
        assert labels[-10:] == [
            "Document Folder...", "Open Document Folder", "Document Inbox...",
            "Folder Cleanup...",
            "Company Profile...", "Session Timeout...", "Unsaved Drafts...",
            "Users & Permissions...", "Backup Settings...", "To Do Settings...",
        ]
    finally:
        root.destroy()


def test_document_folder_dialog_sets_up_and_finds_the_root(tmp_path, monkeypatch):
    from master_front_end import document_folder
    from qms_common.database import create_database_file
    from qms_common.document_store import DocumentRootRegistry, load_root_setting, read_root_marker

    database = create_database_file(tmp_path / "erp.sqlite3")
    registry = DocumentRootRegistry(tmp_path / "config" / "document_roots.json")
    folder = tmp_path / "Example Shop ERP"
    confirmations = []
    monkeypatch.setattr(
        document_folder.messagebox, "askyesno", lambda *args, **kwargs: confirmations.append(args[0]) or True
    )
    root = tk.Tk()
    try:
        dialog = document_folder.DocumentFolderDialog(root, database_path=database, registry=registry)
        assert "Not set up" in dialog.status_var.get()
        assert dialog.setup_button.winfo_manager() == "pack"
        dialog.folder_var.set(str(folder))

        dialog.set_up()

        assert confirmations == ["Set Up Document Folder"]
        assert read_root_marker(folder).root_id == load_root_setting(database).root_id
        assert dialog.root_path == folder.resolve()
        assert "Found on this computer" in dialog.status_var.get()
        assert dialog.setup_button.winfo_manager() == ""
        assert dialog.open_button.winfo_manager() == "pack"

        other_pc = document_folder.DocumentFolderDialog(
            root, database_path=database, registry=DocumentRootRegistry(tmp_path / "pc2" / "roots.json")
        )
        monkeypatch.setattr(
            document_folder, "current_document_root",
            lambda **kwargs: (_ for _ in ()).throw(document_folder.DocumentRootUnavailable("missing")),
        )
        other_pc.refresh()
        assert "not found on this computer" in other_pc.status_var.get()
        assert other_pc.search_button.winfo_manager() == "pack"
        assert other_pc.open_button.winfo_manager() == ""
    finally:
        root.destroy()


def test_document_folder_dialog_cancelled_setup_creates_nothing(tmp_path, monkeypatch):
    from master_front_end import document_folder
    from qms_common.database import create_database_file
    from qms_common.document_store import DocumentRootRegistry, load_root_setting

    database = create_database_file(tmp_path / "erp.sqlite3")
    folder = tmp_path / "Documents"
    monkeypatch.setattr(document_folder.messagebox, "askyesno", lambda *args, **kwargs: False)
    root = tk.Tk()
    try:
        dialog = document_folder.DocumentFolderDialog(
            root, database_path=database, registry=DocumentRootRegistry(tmp_path / "roots.json")
        )
        dialog.folder_var.set(str(folder))
        dialog.set_up()
        assert not folder.exists()
        assert load_root_setting(database) is None
    finally:
        root.destroy()


def test_open_document_folder_offers_settings_when_not_set_up(tmp_path, monkeypatch):
    from master_front_end import shell as shell_module
    from qms_common import database as suite_database
    from qms_common.database import create_database_file

    monkeypatch.setattr(suite_database, "_database_path", create_database_file(tmp_path / "erp.sqlite3"))
    asked = []
    monkeypatch.setattr(
        shell_module.messagebox, "askyesno", lambda *args, **kwargs: asked.append(args[1]) or False
    )
    root = tk.Tk()
    try:
        MasterShell(root)._open_document_folder()
        assert len(asked) == 1
        assert "Database > Document Folder" in asked[0]
    finally:
        root.destroy()
