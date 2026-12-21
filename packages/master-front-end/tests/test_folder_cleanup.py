import tkinter as tk
from tkinter import messagebox, simpledialog

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from master_front_end import folder_cleanup as ui
from master_front_end.shell import MasterShell
from part_builder import lifecycle
from part_builder.folders import ensure_part_build_folder
from part_builder.part_model import PartBuild
from part_builder.persistence import PartBuildStore
from qms_common import database, document_store
from qms_common.document_cleanup import reminder_due


@pytest.fixture
def screen(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setenv("OPEN_ERP_DISABLE_DRAG_AND_DROP", "1")
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "shop.sqlite3"))
    CustomerStore.save(Customer(name="Example", customer_code="EX"))
    documents = document_store.setup_document_root(tmp_path / "Documents")
    build = PartBuild(customer="Example", part_number="TEST", revision="A")
    PartBuildStore.save(build)
    folder = ensure_part_build_folder(documents, build)
    lifecycle.delete_unused(build.entity_id)
    orphan = folder.parent.with_name("OLD") / "NO REV"
    orphan.mkdir(parents=True)
    root = tk.Tk()
    monkeypatch.setattr(tk, "_default_root", root)
    root.withdraw()
    errors, infos = [], []
    monkeypatch.setattr(messagebox, "showerror", lambda *a, **k: errors.append(a))
    monkeypatch.setattr(messagebox, "showinfo", lambda *a, **k: infos.append(a))
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: True)
    monkeypatch.setattr(simpledialog, "askstring", lambda *a, **k: "DELETE")
    yield root, documents, folder, orphan, errors, infos
    root.destroy()


def test_searchable_list_delete_selected_retains_unselected_orphan(screen):
    root, documents, folder, orphan, errors, infos = screen
    dialog = ui.FolderCleanupDialog(root, documents)
    assert len(dialog.records.tree.get_children()) == 2
    dialog.records.search_var.set("deleted")
    assert dialog.records.tree.get_children() == (str(folder),)
    dialog.records.tree.selection_set(str(folder))
    dialog.delete_selected()
    assert not folder.exists() and orphan.is_dir()
    assert not errors and infos


def test_delete_all_uses_only_eligible_folders_even_with_orphan_search_filter(screen):
    root, documents, folder, orphan, errors, _infos = screen
    dialog = ui.FolderCleanupDialog(root, documents)
    dialog.records.search_var.set("orphaned")
    dialog.delete_all()
    assert not folder.exists() and orphan.is_dir()
    assert not errors


def test_orphans_cannot_be_deleted_and_can_be_prefixed_after_confirmation(screen):
    root, documents, folder, orphan, errors, _infos = screen
    dialog = ui.FolderCleanupDialog(root, documents)
    dialog.records.tree.selection_set(str(orphan))
    dialog.delete_selected()
    assert errors and orphan.is_dir()
    dialog.rename_selected()
    assert not orphan.exists()
    assert orphan.with_name("ORPHANED - NO REV").is_dir() and folder.is_dir()


def test_cancel_confirmation_does_not_change_any_folders(screen, monkeypatch):
    root, documents, folder, orphan, errors, _infos = screen
    dialog = ui.FolderCleanupDialog(root, documents)
    monkeypatch.setattr(simpledialog, "askstring", lambda *a, **k: None)
    dialog.delete_all()
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: False)
    dialog.records.tree.selection_set(str(orphan))
    dialog.rename_selected()
    assert folder.is_dir() and orphan.is_dir() and not errors


def test_batch_reports_blocked_folders_instead_of_success(screen):
    root, documents, folder, _orphan, errors, _infos = screen
    dialog = ui.FolderCleanupDialog(root, documents)
    (folder / "inspection.xlsx").write_bytes(b"history added after scan")
    dialog.delete_all()
    assert folder.exists() and errors
    assert "0 of 1" in errors[-1][1]


def test_monthly_banner_and_manual_menu_are_wired_and_review_dismisses_reminder(screen):
    root, documents, _folder, _orphan, errors, _infos = screen
    shell = MasterShell(root)
    shell._cancel_backup()
    shell._check_folder_cleanup()
    assert shell._cleanup_notice is not None
    menu_name = shell._menu_model.entrycget("Database", "menu")
    menu = shell._menu_model.nametowidget(menu_name)
    labels = [menu.entrycget(i, "label") for i in range(menu.index("end") + 1) if menu.type(i) != "separator"]
    assert "Folder Cleanup..." in labels
    shell._show_folder_cleanup()
    assert shell._cleanup_notice is None
    assert not reminder_due(ui.cleanup.root_identity(documents))
    assert not errors
    shell._cancel_backup()


def test_monthly_notice_dismissal_retains_documents(screen):
    root, documents, folder, orphan, errors, _infos = screen
    shell = MasterShell(root)
    shell._cancel_backup()
    shell._check_folder_cleanup()
    shell._dismiss_cleanup_notice()
    assert shell._cleanup_notice is None
    assert not reminder_due(ui.cleanup.root_identity(documents))
    assert folder.is_dir() and orphan.is_dir() and not errors
    shell._cancel_backup()
