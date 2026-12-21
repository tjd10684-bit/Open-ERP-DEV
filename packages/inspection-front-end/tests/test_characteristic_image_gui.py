from pathlib import Path
import time
import tkinter as tk

import fitz
import pytest

from inspection_front_end.gui import characteristic_image, inspection, plan_setup
from inspection_front_end.modules import characteristic_images as images
from inspection_front_end.modules.excel_storage import (
    Batch, Characteristic, InspectionPlan, load_plan_workbook,
)
from qms_common import database


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "test.sqlite3"))
    monkeypatch.setattr(inspection, "load_asset_tag_options", lambda: [])
    window = tk.Tk()
    window.geometry("1000x720+0+0")
    yield window
    window.destroy()


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "Downloads" / "setup.png"
    path.parent.mkdir()
    with fitz.open() as document:
        page = document.new_page(width=200, height=100)
        page.draw_rect((20, 20, 180, 80), color=(0, 0, 1))
        page.get_pixmap().save(path)
    return path


def test_stock_picker_starts_at_a_suggestion_but_requires_explicit_assignment(root, tmp_path, source, monkeypatch):
    folder = tmp_path / "stock"
    stock = images.upload_image(source, folder / "Caliper").rename(folder / "Caliper" / "Depth.png")
    monkeypatch.setattr(characteristic_image, "stock_image_folder", lambda: folder)
    opened = []

    def choose(**kwargs):
        opened.append(kwargs)
        return str(stock)

    monkeypatch.setattr(characteristic_image.filedialog, "askopenfilename", choose)
    picker = characteristic_image.ImagePicker(
        root, balloon="2", description="Pocket depth", method="Caliper", current="",
        custom_folder=lambda parent: None,
    )
    picker.stock_button.invoke()
    assert Path(opened[0]["initialdir"]) == stock.parent
    assert opened[0]["initialfile"] == stock.name
    assert picker.preview.path == str(stock)
    assert picker.preview.error is None and picker.result is None
    picker.use_button.invoke()
    assert picker.result == str(stock)


def test_settings_uploads_to_shared_library_without_a_part_and_picker_can_use_it(root, tmp_path, source, monkeypatch):
    from inspection_front_end import app
    from qms_common import document_store

    documents = document_store.setup_document_root(tmp_path / "documents")
    library = documents / images.STOCK_IMAGE_FOLDER
    destination = library / "Caliper"
    uploaded = destination / source.name
    monkeypatch.setattr(characteristic_image.filedialog, "askopenfilename", lambda **kwargs: str(source))
    folders = []

    def choose_folder(**kwargs):
        folders.append(kwargs)
        return str(destination)

    monkeypatch.setattr(characteristic_image.filedialog, "askdirectory", choose_folder)
    opened = []
    monkeypatch.setattr(characteristic_image, "open_in_file_manager", lambda folder, *args: opened.append(folder))

    def manage(window):
        assert window.folder == library
        window.upload_image()
        assert window.preview.path == str(uploaded) and window.preview.error is None
        assert uploaded.read_bytes() == source.read_bytes()
        assert Path(folders[0]["initialdir"]) == library
        window.open_folder()
        window.destroy()

    monkeypatch.setattr(characteristic_image.StockImageManager, "run", manage)
    app.show_stock_images(root)
    assert uploaded.exists() and source.exists() and opened == [library]
    assert not list(documents.rglob("INSPECTION PLAN"))
    monkeypatch.setattr(characteristic_image.filedialog, "askopenfilename", lambda **kwargs: str(uploaded))
    picker = characteristic_image.ImagePicker(
        root, balloon="1", description="Setup", method="Caliper", current="", custom_folder=lambda parent: None,
    )
    picker.select_stock()
    picker.use_image()
    assert picker.result == str(uploaded)


def test_stock_manager_rejects_outside_uploads_and_keeps_selection_when_canceled(root, tmp_path, source, monkeypatch):
    library = tmp_path / "stock"
    current = images.upload_image(source, library)
    manager = characteristic_image.StockImageManager(root, library)
    monkeypatch.setattr(characteristic_image.filedialog, "askopenfilename", lambda **kwargs: str(current))
    manager.select_image()
    assert manager.preview.path == str(current)
    monkeypatch.setattr(characteristic_image.filedialog, "askopenfilename", lambda **kwargs: str(source))
    monkeypatch.setattr(characteristic_image.filedialog, "askdirectory", lambda **kwargs: "")
    manager.upload_image()
    assert manager.preview.path == str(current) and list(library.iterdir()) == [current]
    outside = tmp_path / "part"
    outside.mkdir()
    monkeypatch.setattr(characteristic_image.filedialog, "askdirectory", lambda **kwargs: str(outside))
    errors = []
    monkeypatch.setattr(characteristic_image.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))
    manager.upload_image()
    assert "not a part folder" in errors[-1][1] and not list(outside.iterdir())
    manager.select_image()
    assert "upload button" in errors[-1][1]
    bad = tmp_path / "broken.png"
    bad.write_bytes(b"not an image")
    monkeypatch.setattr(characteristic_image.filedialog, "askopenfilename", lambda **kwargs: str(bad))
    manager.upload_image()
    assert "Could not display" in errors[-1][1]
    assert manager.preview.path == str(current) and list(library.iterdir()) == [current]
    manager.destroy()


def test_stock_settings_require_a_shared_root_instead_of_writing_to_bundled_assets(root, monkeypatch):
    from inspection_front_end import app

    messages = []
    monkeypatch.setattr(characteristic_image.messagebox, "showinfo", lambda *args, **kwargs: messages.append(args))
    monkeypatch.setattr(app, "seed_stock_images", lambda folder: pytest.fail("Must not seed without a shared root"))
    monkeypatch.setattr(app, "StockImageManager", lambda *args: pytest.fail("Must not manage installation assets"))
    app.show_stock_images(root)
    assert messages and "document" in messages[0][1].lower()


def test_standalone_inspection_menus_keep_help_and_add_stock_settings(root, monkeypatch):
    from inspection_front_end import app, __main__ as launcher

    calls = []
    monkeypatch.setattr(app, "show_stock_images", lambda parent: calls.append("stock"))
    monkeypatch.setattr(app, "show_user_guide", lambda parent, topic: calls.append(topic))
    monkeypatch.setattr(launcher.tk, "Tk", lambda: root)
    monkeypatch.setattr(launcher, "apply_saved_theme", lambda parent: None)
    monkeypatch.setattr(launcher, "build_content", lambda parent: tk.Frame(parent))
    monkeypatch.setattr(root, "mainloop", lambda: None)
    launcher.main()
    bar = root.nametowidget(root.cget("menu"))
    menus = {
        bar.entrycget(index, "label"): bar.nametowidget(bar.entrycget(index, "menu"))
        for index in range(bar.index("end") + 1) if bar.type(index) == "cascade"
    }
    assert set(menus) == {"Settings", "Help"}
    for name in ("Settings", "Help"):
        menu = menus[name]
        index = next(index for index in range(menu.index("end") + 1) if menu.type(index) == "command")
        menu.invoke(index)
    assert calls == ["stock", "QUALITY BUILDER"]


def test_inspection_help_opens_the_shared_guide_at_its_section(root):
    from inspection_front_end import app
    from qms_common.user_guide import GUIDE_PATH

    root.update()
    bar = tk.Menu(root, tearoff=False)
    app.add_help_menu(bar, root)
    menu = bar.nametowidget(bar.entrycget(0, "menu"))
    assert menu.entrycget(0, "label") == "User Guide..."
    menu.invoke(0)
    root.update()
    window = next(child for child in root.winfo_children() if isinstance(child, tk.Toplevel))
    frame = next(child for child in window.winfo_children() if child.winfo_class() == "TFrame")
    text = next(child for child in frame.winfo_children() if isinstance(child, tk.Text))
    assert window.title() == "Open ERP User Guide"
    assert text.get("1.0", "end-1c") == GUIDE_PATH.read_text(encoding="utf-8")
    assert text.get("@0,0 linestart", "@0,0 lineend") == "QUALITY BUILDER"
    assert str(text.cget("state")) == "disabled"
    window.destroy()


def test_upload_cancel_then_select_custom_and_remove_never_delete_files(root, tmp_path, source, monkeypatch):
    frame = plan_setup.PlanSetupFrame(root)
    frame.part_number_var.set("P-1")
    frame.current_folder = str(tmp_path / "REV A")
    frame._show_characteristics([Characteristic(1)])
    item = frame.tree.get_children()[0]
    frame.tree.selection_set(item)
    monkeypatch.setattr(characteristic_image.filedialog, "askopenfilename", lambda **kwargs: str(source))
    uploaded = tmp_path / "REV A" / "INSPECTION PLAN" / source.name

    def upload_and_cancel(picker):
        picker.upload_button.invoke()
        assert uploaded.is_file() and picker.preview.path == str(uploaded)
        picker.destroy()
        return picker.result

    monkeypatch.setattr(characteristic_image.ImagePicker, "run", upload_and_cancel)
    frame.set_characteristic_image()
    assert frame.tree.set(item, "image") == "" and source.exists() and uploaded.exists()

    opened = []

    def choose_existing(**kwargs):
        opened.append(kwargs)
        return str(uploaded)

    monkeypatch.setattr(characteristic_image.filedialog, "askopenfilename", choose_existing)

    def select_and_use(picker):
        picker.custom_button.invoke()
        assert picker.result is None
        picker.use_button.invoke()
        return picker.result

    monkeypatch.setattr(characteristic_image.ImagePicker, "run", select_and_use)
    frame.open_cell_editor(item, "image_label")
    assert Path(opened[0]["initialdir"]) == uploaded.parent
    assert frame.tree.set(item, "image") == str(uploaded)
    assert frame.tree.set(item, "image_label") == source.name
    assert list(uploaded.parent.iterdir()) == [uploaded]
    saved = frame.persist_plan()
    assert load_plan_workbook(saved).characteristics[0].image == str(uploaded)
    assert not frame.has_unsaved_changes()

    def remove(picker):
        assert picker.preview.path == str(uploaded)
        picker.remove_image()
        return picker.result

    monkeypatch.setattr(characteristic_image.ImagePicker, "run", remove)
    frame.set_characteristic_image()
    assert frame.tree.set(item, "image") == "" and uploaded.exists()
    assert frame.has_unsaved_changes()


def test_picker_rejects_outside_and_corrupt_files_without_losing_current_choice(root, tmp_path, source, monkeypatch):
    folder = tmp_path / "custom"
    current = images.upload_image(source, folder)
    errors = []
    monkeypatch.setattr(characteristic_image.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))
    selected = [str(source)]
    monkeypatch.setattr(characteristic_image.filedialog, "askopenfilename", lambda **kwargs: selected[0])
    picker = characteristic_image.ImagePicker(
        root, balloon="1", description="Depth", method="Caliper", current=str(current),
        custom_folder=lambda parent: folder,
    )
    picker.select_custom()
    assert "upload button" in errors[-1][1]
    bad = tmp_path / "broken.png"
    bad.write_bytes(b"not an image")
    selected[0] = str(bad)
    picker.upload_custom()
    assert "Could not display" in errors[-1][1]
    assert picker.preview.path == str(current) and not (folder / bad.name).exists()
    current.unlink()
    picker.use_image()
    assert picker.result is None and picker.preview.error
    assert str(picker.use_button["state"]) == "disabled"
    picker.destroy()


def test_new_plan_custom_upload_requires_part_and_canceling_folder_choice_does_not_assign(root, source, monkeypatch):
    frame = plan_setup.PlanSetupFrame(root)
    with pytest.raises(ValueError, match="part number"):
        frame._custom_image_folder(root)
    frame.part_number_var.set("P-1")
    monkeypatch.setattr(plan_setup.filedialog, "askdirectory", lambda **kwargs: "")
    assert frame._custom_image_folder(root) is None
    assert frame.current_folder is None


def test_plan_image_draft_roundtrip_and_old_rows_without_an_image(root, tmp_path, source):
    frame = plan_setup.PlanSetupFrame(root)
    frame.part_number_var.set("P-1")
    frame.current_folder = str(tmp_path / "REV A")
    frame._show_characteristics([Characteristic(1, image=str(source))])
    draft = frame.session_draft()
    restored = plan_setup.PlanSetupFrame(root)
    restored.session_restore(draft)
    assert restored.get_current_plan().characteristics[0].image == str(source)
    saved = restored.persist_plan()
    filed = tmp_path / "REV A" / "INSPECTION PLAN" / source.name
    assert load_plan_workbook(saved).characteristics[0].image == str(filed)
    assert restored.get_current_plan().characteristics[0].image == str(filed)
    assert not restored.has_unsaved_changes()
    draft["tree"][0]["values"] = draft["tree"][0]["values"][:9]
    restored.session_restore(draft)
    assert restored.get_current_plan().characteristics[0].image == ""


def test_image_column_is_visible_at_normal_editor_width(root, source):
    frame = plan_setup.PlanSetupFrame(root)
    frame.pack(fill="both", expand=True)
    frame._show_characteristics([Characteristic(1, image=str(source))])
    root.update()
    x, y, width, height = frame.tree.bbox(frame.tree.get_children()[0], "image_label")
    assert width > 0 and height > 0 and x >= 0
    assert x + width <= frame.tree.winfo_width()


def test_grouped_plan_menus_route_actions_and_fit_on_one_row(root, monkeypatch):
    groups = {
        "drawing": [
            ("Scan PDF for Dimensions", "scan_pdf_dimensions"),
            ("Review Extracted Balloons", "review_extracted_balloons"),
            ("Set Location...", "set_balloon_location"),
        ],
        "balloons": [
            ("Refresh Balloons", "refresh_balloon_table"),
            ("Add Balloon", "add_balloon_row"),
            ("Remove Balloon", "remove_balloon_row"),
        ],
        "image": [
            ("Set Image...", "set_characteristic_image"),
            ("Clear Image", "clear_characteristic_image"),
        ],
    }
    calls = []
    for entries in groups.values():
        for label, method in entries:
            monkeypatch.setattr(
                plan_setup.PlanSetupFrame, method, lambda self, name=method: calls.append(name),
            )
    root.geometry("800x600+0+0")
    frame = plan_setup.PlanSetupFrame(root)
    frame.pack(fill="both", expand=True)
    root.update()
    buttons = []
    for name, entries in groups.items():
        button, menu = getattr(frame, f"{name}_button"), getattr(frame, f"{name}_menu")
        buttons.append(button)
        assert str(button["menu"]) == str(menu)
        indexes = [index for index in range(menu.index("end") + 1) if menu.type(index) == "command"]
        assert [menu.entrycget(index, "label") for index in indexes] == [label for label, method in entries]
        for index, (label, method) in zip(indexes, entries):
            menu.invoke(index)
            assert calls[-1] == method
    assert len({button.winfo_rooty() for button in buttons}) == 1
    assert buttons[-1].winfo_rootx() + buttons[-1].winfo_width() <= frame.winfo_rootx() + frame.winfo_width()


def test_clear_image_menu_saves_pending_edits_and_unlinks_only_the_selected_row(root, tmp_path, source):
    frame = plan_setup.PlanSetupFrame(root)
    frame.pack(fill="both", expand=True)
    frame.part_number_var.set("P-1")
    frame.current_folder = str(tmp_path / "REV A")
    frame._show_characteristics([Characteristic(1, image=str(source)), Characteristic(2, image=str(source))])
    saved = frame.persist_plan()
    first, second = frame.tree.get_children()
    filed = Path(frame.tree.set(first, "image"))
    original = filed.read_bytes()
    frame.tree.selection_set(first)
    root.update()
    frame.open_cell_editor(first, "description")
    frame._cell_editor[0].insert(0, "Updated feature")
    clear = next(
        index for index in range(frame.image_menu.index("end") + 1)
        if frame.image_menu.type(index) == "command" and frame.image_menu.entrycget(index, "label") == "Clear Image"
    )
    frame.image_menu.invoke(clear)
    assert frame.tree.set(first, "image") == "" and frame.tree.set(first, "image_label") == "None"
    assert frame.tree.set(first, "description") == "Updated feature"
    assert frame.tree.set(second, "image") == str(filed)
    assert filed.read_bytes() == original and source.exists()
    assert frame.has_unsaved_changes()
    frame.persist_plan()
    assert [item.image for item in load_plan_workbook(saved).characteristics] == ["", str(filed)]
    assert filed.read_bytes() == original


@pytest.mark.parametrize("selection", [(), (0, 1)])
def test_clear_image_requires_one_selected_characteristic(root, source, monkeypatch, selection):
    frame = plan_setup.PlanSetupFrame(root)
    frame._show_characteristics([Characteristic(1, image=str(source)), Characteristic(2, image=str(source))])
    items = frame.tree.get_children()
    frame.tree.selection_set([items[index] for index in selection])
    warnings = []
    monkeypatch.setattr(plan_setup.messagebox, "showwarning", lambda *args, **kwargs: warnings.append(args))
    frame.clear_characteristic_image()
    assert warnings == [("Inspection Image", "Select one balloon to clear its image.")]
    assert all(frame.tree.set(item, "image") == str(source) for item in items)
    assert source.exists()


def test_image_drop_requires_one_characteristic_and_files_the_selected_image(root, tmp_path, source, monkeypatch):
    frame = plan_setup.PlanSetupFrame(root)
    frame.part_number_var.set("P-1")
    frame.current_folder = str(tmp_path / "REV A")
    warnings = []
    monkeypatch.setattr(plan_setup.messagebox, "showwarning", lambda *args, **kwargs: warnings.append(args))
    frame.handle_dropped_files([source])
    assert "Select one balloon" in warnings[0][1]
    assert not (tmp_path / "REV A").exists()
    frame.add_balloon_row()
    item = frame.tree.get_children()[0]
    frame.tree.selection_set(item)
    frame.handle_dropped_files([source])
    filed = tmp_path / "REV A" / "INSPECTION PLAN" / source.name
    assert filed.is_file() and frame.tree.set(item, "image") == str(filed)


@pytest.mark.parametrize("width", [800, 1000])
def test_inspection_image_layout_and_lifecycle(root, source, width, tmp_path):
    root.geometry(f"{width}x720+0+0")
    frame = inspection.InspectionFrame(root)
    frame.pack(fill="both", expand=True)
    plan = InspectionPlan(part_number="P-1", characteristics=[
        Characteristic(1, description="A long description of the measurement across the two outer faces",
                       inspection_method="Caliper", image=str(source)),
        Characteristic(2),
        Characteristic(3, image=str(tmp_path / "missing.png")),
    ])
    frame.set_job(plan, Batch("PO-1"))
    frame.activate_job()
    root.update()
    panel = frame.image_panel
    deadline = time.monotonic() + 3
    while panel._redraw_id is not None and time.monotonic() < deadline:
        root.update()
        time.sleep(0.01)
    assert panel._redraw_id is None
    assert panel.path == str(source) and panel._photo is not None
    assert panel.master == frame.asset_tag_combo.master
    assert frame.asset_tag_combo.winfo_rootx() + frame.asset_tag_combo.winfo_width() <= panel.winfo_rootx()
    assert panel.winfo_rootx() + panel.winfo_width() <= frame.winfo_rootx() + frame.winfo_width()
    assert panel._photo.width() <= panel.canvas.winfo_width()
    assert panel._photo.height() <= panel.canvas.winfo_height()
    frame.current_index = 1
    frame.show_current_characteristic()
    assert panel.path == "" and panel._photo is None
    frame.current_index = 2
    frame.show_current_characteristic()
    assert panel._photo is None and "not found" in panel.error
    frame.current_index = 3
    frame.state = "Complete"
    frame.show_current_characteristic()
    assert panel.path == "" and panel.error is None
    frame.clear_job()
    assert panel.path == ""


def test_enlarged_image_closes_on_escape_and_returns_measurement_focus(root, source):
    frame = inspection.InspectionFrame(root)
    frame.pack(fill="both", expand=True)
    frame.set_job(InspectionPlan(characteristics=[Characteristic(1, image=str(source))]), Batch("PO-1"))
    frame.activate_job()
    root.focus_force()
    root.update()
    frame.image_panel.open_viewer()
    root.update()
    viewer = frame.image_panel._viewer
    assert viewer.winfo_exists() and viewer.view.path == str(source)
    viewer.focus_force()
    root.update()
    viewer.event_generate("<Escape>")
    root.update()
    assert not viewer.winfo_exists()
    assert root.focus_get() == frame.measurement_entry


def test_assigned_images_follow_job_creation_in_process_and_job_edits(root, source, tmp_path, monkeypatch):
    from inspection_front_end.app import build_content
    from inspection_front_end.gui.job_info import JobInfoFrame
    from inspection_front_end.modules.excel_storage import load_workbook_data

    notebook = build_content(root)
    tabs = [notebook.nametowidget(tab) for tab in notebook.tabs()]
    frame = next(tab for tab in tabs if isinstance(tab, plan_setup.PlanSetupFrame))
    job = next(tab for tab in tabs if isinstance(tab, JobInfoFrame))
    frame.current_folder = str(tmp_path / "standalone")
    frame.part_number_var.set("P-1")
    frame._show_characteristics([Characteristic(1, image=str(source))])
    job.po_number_var.set("1")
    job.quantity_var.set("2")
    errors = []
    monkeypatch.setattr(plan_setup.messagebox, "showinfo", lambda *args, **kwargs: None)
    monkeypatch.setattr(plan_setup.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))
    job.create_job()
    assert not errors
    filed = tmp_path / "standalone" / "INSPECTION PLAN" / source.name
    assert filed.is_file()
    source.unlink()
    assert load_workbook_data(job.current_job_path).plan.characteristics[0].image == str(filed)
    job.inspection_frame.activate_job()
    job.in_process_frame.activate_job()
    assert job.inspection_frame.image_panel.path == str(filed)
    assert job.in_process_frame.inspection.image_panel.path == str(filed)
    frame._set_image(frame.tree.get_children()[0], "")
    job.save_job()
    assert not errors
    assert load_workbook_data(job.current_job_path).plan.characteristics[0].image == ""
    assert load_plan_workbook(frame.current_plan_file).characteristics[0].image == ""
    assert filed.exists()
