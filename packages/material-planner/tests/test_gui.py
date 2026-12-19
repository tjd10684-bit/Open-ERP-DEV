import tkinter as tk

import fitz
import pytest

from material_planner import gui
from material_planner.model import MATERIAL_COLORS, UNASSIGNED, MaterialPlan, PlanLine
from material_planner.persistence import MaterialPlanStore
from material_planner.report import write_plan_pdf


@pytest.fixture
def screen(orders, monkeypatch):
    root = tk.Tk()
    root.withdraw()
    messages = {"error": [], "info": [], "ask": []}
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *a, **k: messages["error"].append(a))
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda *a, **k: messages["info"].append(a))
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: messages["ask"].append(a) or True)
    # Discarding unsaved work is the "No" answer of the shared Save? question.
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *a, **k: messages["ask"].append(a) or False)
    frame = gui.MaterialPlannerFrame(root)
    yield frame, messages, orders
    root.destroy()


def test_add_orders_assign_colour_save_and_reload(screen):
    frame, messages, (blanket, release, standard) = screen
    result = frame.add_purchase_orders([blanket.entity_id, release.entity_id, standard.entity_id])
    assert result[0] == "PO 78511 - Blanket: added 3 open line(s); 1 need max cut or bar length."
    assert "count its parts twice" in result[1]
    assert result[2].startswith("PO S-1: added 2")
    assert frame.name.get() == "Blanket PO 78511, Standard PO S-1"
    rows = frame.lines_tree.get_children("")
    assert list(rows) == [line.entity_id for line in frame.plan.lines] and len(rows) == 5
    first = dict(zip(frame.lines_tree["columns"], frame.lines_tree.item(rows[0], "values")))
    assert (first["part_number"], first["max_cut_in"], first["stock_note"]) == ("SHORT", "0.85", "MMC SHORT >> 6FT")
    assert frame.has_unsaved_changes()
    short = [line for line in frame.plan.lines if line.part_number == "SHORT"]
    frame.assign_material(short, " 1018  CRS ")
    tag = frame.lines_tree.item(short[0].entity_id, "tags")[0]
    assert str(frame.lines_tree.tag_configure(tag, "background")) == MATERIAL_COLORS[0]
    summary = frame.summary_tree.get_children("")
    assert frame.summary_tree.item(summary[0], "values")[0] == "1018 CRS"
    assert frame.summary_tree.item(summary[0], "tags") == (tag,)
    assert frame.summary_tree.item(summary[-1], "values")[0].startswith(UNASSIGNED)
    assert frame.summary_tree.item(summary[-1], "tags") == ""
    assert frame.save() and not frame.has_unsaved_changes()
    assert frame.plans_tree.get_children("") == (frame.plan.entity_id,)
    order = [line.entity_id for line in frame.plan.lines]
    frame.new_plan()
    assert frame.plan.lines == []
    frame.plans_tree.selection_set(MaterialPlanStore.list_summaries()[0]["id"])
    frame.open_selected_plan()
    assert [line.entity_id for line in frame.plan.lines] == order and not messages["error"]


def test_move_selected_lines_up_and_down_as_a_block(screen):
    frame, _, _ = screen
    frame.plan.lines = [PlanLine(part_number=name, quantity=1, max_cut_in=1, bar_length_in=72) for name in "ABCDE"]
    frame.render()
    ids = {line.part_number: line.entity_id for line in frame.plan.lines}

    def names():
        return "".join(line.part_number for line in frame.plan.lines)

    frame.lines_tree.selection_set([ids["B"], ids["D"]])
    frame.move_selected(-1)
    assert names() == "BADCE"
    frame.move_selected(-1)
    assert names() == "BDACE"
    frame.move_selected(1)
    assert names() == "ABDCE"
    frame.lines_tree.selection_set([ids["E"]])
    frame.move_selected(1)
    assert names() == "ABDCE" and frame.has_unsaved_changes()
    assert list(frame.lines_tree.get_children("")) == [line.entity_id for line in frame.plan.lines]


def test_unsaved_plan_requires_confirmation_and_name(screen, monkeypatch):
    frame, messages, (blanket, _, _) = screen
    assert frame.confirm_discard() and not messages["ask"]
    frame.add_purchase_orders([blanket.entity_id])
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *a, **k: None)
    assert not frame.confirm_discard()
    frame.new_plan()
    assert len(frame.plan.lines) == 3
    frame.name.set("")
    assert not frame.save() and "name" in str(messages["error"][-1])


def test_replace_and_build_line(screen):
    frame, _, _ = screen
    line = PlanLine(part_number="X", quantity=4, max_cut_in=2, bar_length_in=72)
    frame.plan.lines.append(line)
    frame.render()
    frame.lines_tree.selection_set(line.entity_id)
    assert frame.selected_lines() == [line]
    dialog = gui.LineDialog(frame, line, [])
    dialog.variables["quantity"].set("6")
    dialog.variables["material"].set("Brass")
    updated = dialog.build_line()
    dialog.window.destroy()
    assert updated.entity_id == line.entity_id and updated.quantity == 6
    frame.replace_line(updated)
    assert frame.plan.lines[-1].material == "Brass"


def test_session_draft_restore(screen):
    frame, _, (blanket, _, _) = screen
    frame.add_purchase_orders([blanket.entity_id])
    draft = frame.session_draft()
    assert frame.session_key == "material_planner.plan"
    frame.display(MaterialPlan(), persisted=False)
    frame.session_restore(draft)
    assert len(frame.plan.lines) == 3 and frame.has_unsaved_changes()
    assert frame.session_title() == "Material plan - Blanket PO 78511"


def test_cut_sheet_pdf_lists_materials_and_cuts(tmp_path):
    lines = [
        PlanLine(part_number="SMT520580", revision="A", customer="Acme", quantity=96, max_cut_in=1.4,
                 bar_length_in=72, material="1018 CRS", certificate_id="cert", stock_note="MMC 89075K17 >> 6FT"),
        PlanLine(part_number="NOCUT", quantity=2, bar_length_in=72),
    ]
    path = tmp_path / "plan.pdf"
    write_plan_pdf(MaterialPlan(name="Plan 78511", lines=lines), path, lambda _id: "CERT-9")
    with fitz.open(path) as document:
        text = " ".join(" ".join(page.get_text() for page in document).split())
    for expected in ("Plan 78511", "Material to Order", "1018 CRS", "SMT520580", "CERT-9", "Assign a material",
                     "Max cut missing", "MMC 89075K17 >> 6FT"):
        assert expected in text


def test_cut_sheet_pdf_splits_long_lists_of_missing_lengths(tmp_path):
    lines = [PlanLine(part_number=f"A{index:03}") for index in range(60)]
    path = write_plan_pdf(MaterialPlan(name="Weekly", lines=lines), tmp_path / "weekly.pdf")
    with fitz.open(path) as document:
        text = " ".join(page.get_text() for page in document)
    summary, details = text.split("Cut List by Material")
    assert summary.count("missing") == 2 * len(lines)
    for line in lines:
        assert summary.count(line.part_number) == 2
        assert details.count(line.part_number) == 1


def test_cut_sheet_is_saved_in_production_and_downloads(screen, tmp_path, monkeypatch):
    from qms_common import generated_files
    from qms_common.document_store import current_document_root

    frame, messages, (blanket, _, _) = screen
    frame.add_purchase_orders([blanket.entity_id])
    frame.name.set("Test Plan")
    notices, opened = [], []
    monkeypatch.setattr(generated_files, "downloads_folder", lambda: tmp_path / "Downloads")
    monkeypatch.setattr(generated_files, "show_generated_files",
                        lambda *args, **kwargs: notices.append((args, kwargs)))
    monkeypatch.setattr(generated_files, "open_file", opened.append)
    frame.cut_sheet_pdf()
    original = current_document_root() / "400 PRODUCTION" / "MATERIAL PLANS" / "Material Plan Test Plan.pdf"
    copy = tmp_path / "Downloads" / "Open ERP - Material Plans" / original.name
    assert not messages["error"]
    assert original.read_bytes() == copy.read_bytes()
    assert opened == [copy] and notices[-1][0][2] == copy

def _menu_labels(menu):
    return {menu.entrycget(index, "label"): menu.entrycget(index, "state")
            for index in range(menu.index("end") + 1) if menu.type(index) == "command"}


def test_right_click_opens_part_in_part_builder_and_refresh_picks_up_fixes(screen, save_build):
    frame, messages, (blanket, _, _) = screen
    assert "Open in Part Builder..." not in _menu_labels(frame.line_menu())
    opened = []
    frame._on_open_part = lambda *args: opened.append(args)
    frame.add_purchase_orders([blanket.entity_id])
    missing = next(line for line in frame.plan.lines if line.part_number == "NOBUILD")
    frame.lines_tree.selection_set(missing.entity_id)
    labels = _menu_labels(frame.line_menu())
    assert labels["Open in Part Builder..."] == "normal" and labels["Refresh from Part Builder"] == "normal"
    frame.open_in_part_builder()
    assert opened == [("SAMPLETON MATERIALS", "NOBUILD", "A", "")]

    frame.lines_tree.selection_set(list(frame.lines_tree.get_children("")))
    assert _menu_labels(frame.line_menu())["Open in Part Builder..."] == "disabled"

    assert frame.refresh_lines_from_part_builder() == []
    save_build("NOBUILD", 2.0, bar_ft=12)
    assert frame.refresh_lines_from_part_builder() == [missing]
    values = dict(zip(frame.lines_tree["columns"], frame.lines_tree.item(missing.entity_id, "values")))
    assert (values["max_cut_in"], values["bar_length_in"], values["stock_note"]) == ("2", "144", "MMC NOBUILD >> 6FT")
    assert values["check"] == "" and "Updated 1 line(s) from Part Builder: NOBUILD" in frame.status.get()
    assert not messages["error"]


def test_showing_the_planner_again_refreshes_from_part_builder(screen, save_build):
    frame, _, (blanket, _, _) = screen
    frame.winfo_toplevel().deiconify()
    frame.pack()
    frame.add_purchase_orders([blanket.entity_id])
    frame.update()
    save_build("NOBUILD", 2.0, bar_ft=12)
    frame.pack_forget()
    frame.update()
    frame.pack()
    frame.update()
    missing = next(line for line in frame.plan.lines if line.part_number == "NOBUILD")
    assert missing.max_cut_in == 2.0 and frame.has_unsaved_changes()


def test_material_to_order_bar_length_override(screen):
    frame, messages, (blanket, _, _) = screen
    frame.add_purchase_orders([blanket.entity_id])
    short, long_ = (next(line for line in frame.plan.lines if line.part_number == name) for name in ("SHORT", "LONG"))
    frame.assign_material([short, long_], "316L 3/4 SQ")
    rows = frame.summary_tree.get_children("")
    assert frame.summary_tree.item(rows[0], "values")[2] == "3"
    assert str(frame.summary_menu().entrycget(0, "state")) == "disabled"

    frame.summary_tree.selection_set(rows[-1])
    assert frame.selected_materials() == []
    frame.summary_tree.selection_set(rows[0])
    menu = frame.summary_menu()
    assert (menu.entrycget(0, "state"), menu.entrycget(1, "state")) == ("normal", "disabled")
    saved = frame.snapshot()
    frame.apply_bar_length(frame.selected_materials(), gui.parse_bar_length("12 ft"))
    values = dict(zip(frame.summary_tree["columns"], frame.summary_tree.item(frame.summary_tree.selection()[0], "values")))
    assert values["bar_length_in"] == "144 (override)" and values["bars"] == "2"
    assert "bar override; Part Builder bar 72 in" in values["check"]
    assert frame.snapshot() != saved and frame.summary_menu().entrycget(1, "state") == "normal"
    line_values = dict(zip(frame.lines_tree["columns"], frame.lines_tree.item(short.entity_id, "values")))
    assert line_values["bar_length_in"] == "72"

    assert frame.save()
    frame.new_plan()
    frame.plans_tree.selection_set(MaterialPlanStore.list_summaries()[0]["id"])
    frame.open_selected_plan()
    assert frame.plan.bar_overrides == {"316l 3/4 sq": 144.0}
    frame.summary_tree.selection_set(frame.summary_tree.get_children("")[0])
    frame.clear_bar_length()
    assert frame.plan.bar_overrides == {} and frame.summary_tree.item(
        frame.summary_tree.get_children("")[0], "values")[1] == "72"
    assert not messages["error"]


@pytest.mark.parametrize("text,inches", [("144", 144), ("144 in", 144), ('144"', 144), ("12 ft", 144),
                                         ("12'", 144), ("10.5FT", 126)])
def test_parse_bar_length(text, inches):
    assert gui.parse_bar_length(text) == inches


@pytest.mark.parametrize("text", ["", "0", "twelve", "-5", "12 m"])
def test_parse_bar_length_rejects(text):
    with pytest.raises(ValueError):
        gui.parse_bar_length(text)


def test_pdf_shows_bar_override(tmp_path):
    plan = MaterialPlan(name="Bulk", bar_overrides={"steel": 144}, lines=[
        PlanLine(part_number="P1", quantity=100, max_cut_in=1.4, bar_length_in=72, material="Steel"),
    ])
    path = write_plan_pdf(plan, tmp_path / "bulk.pdf")
    with fitz.open(path) as document:
        text = " ".join(" ".join(page.get_text() for page in document).split())
    assert "144 (override)" in text and "override; Part Builder bar 72 in" in text
    assert " 102 " in text
