"""Browser-style Back/Forward module navigation in the master shell."""

import tkinter as tk

import pytest

from master_front_end.shell import MasterShell
from qms_common import database


@pytest.fixture(autouse=True)
def isolated_database(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "shell.sqlite3"))


@pytest.fixture
def shell():
    root = tk.Tk()
    root.withdraw()
    window = MasterShell(root)
    yield window
    root.destroy()


def active(shell):
    return shell._active_module_id


def test_back_forward_walks_module_history_and_new_jump_truncates_forward(shell):
    assert active(shell) == "part_builder"
    assert str(shell.back_button["state"]) == "disabled"
    assert str(shell.forward_button["state"]) == "disabled"

    shell.open_module("master_schedule")
    shell.open_module("expense_tracker")
    assert str(shell.back_button["state"]) == "normal"
    assert str(shell.forward_button["state"]) == "disabled"

    shell._go_back()
    assert active(shell) == "master_schedule"
    shell._go_back()
    assert active(shell) == "part_builder"
    assert str(shell.back_button["state"]) == "disabled"
    assert str(shell.forward_button["state"]) == "normal"

    shell._go_forward()
    assert active(shell) == "master_schedule"
    # A fresh jump clears the forward stack, like a browser.
    shell.open_module("invoicing")
    assert active(shell) == "invoicing"
    assert str(shell.forward_button["state"]) == "disabled"
    shell._go_back()
    assert active(shell) == "master_schedule"


def test_sidebar_selection_records_history_once_per_change(shell):
    shell.open_module("quote_builder")
    shell.open_module("quote_builder")  # no-op reselection
    assert shell._nav_back == ["part_builder"]
    shell._go_back()
    assert active(shell) == "part_builder"
    assert shell._nav_back == []


def test_back_returns_to_the_exact_screen_including_unsaved_work(shell):
    from part_builder.part_model import PartBuild
    from part_builder.persistence import PartBuildStore

    entity_id = PartBuildStore.save(PartBuild(part_number="NAV-1", revision="B", customer="Nav Co"))
    frame = shell._containers["part_builder"].winfo_children()[0]
    assert frame._load_part_build(entity_id)
    frame.description_var.set("Unsaved routing note")
    assert frame.has_unsaved_changes()

    shell.open_module("master_schedule")
    shell._go_back()

    assert active(shell) == "part_builder"
    assert frame.part_build.entity_id == entity_id
    assert frame.description_var.get() == "Unsaved routing note"
    assert frame.has_unsaved_changes()
    shell._go_forward()
    assert active(shell) == "master_schedule"


def test_alt_keyboard_shortcuts_navigate(shell):
    # Key bindings do not fire on a withdrawn window; the real shell is never withdrawn.
    shell.root.deiconify()
    shell.root.update()
    shell.root.focus_force()
    shell.root.update()
    shell.open_module("customer_registry")
    shell.root.event_generate("<Alt-Left>", when="tail")
    shell.root.update()
    assert active(shell) == "part_builder"
    shell.root.event_generate("<Alt-Right>", when="tail")
    shell.root.update()
    assert active(shell) == "customer_registry"


def test_modal_dialog_blocks_navigation(shell):
    shell.open_module("master_schedule")
    dialog = tk.Toplevel(shell.root)
    dialog.grab_set()
    try:
        shell._go_back()
        assert active(shell) == "master_schedule"
    finally:
        dialog.grab_release()
        dialog.destroy()
    shell._go_back()
    assert active(shell) == "part_builder"


def test_history_is_capped(shell):
    modules = ("master_schedule", "expense_tracker")
    for index in range(60):
        shell.open_module(modules[index % 2])
    assert len(shell._nav_back) == 50
    shell._go_back()
    assert active(shell) == "master_schedule"


def test_nav_buttons_survive_ribbon_re_render(shell):
    shell.open_module("master_schedule")
    shell._toggle_dark_mode()
    # The withdrawn test window never truly maps children; winfo_manager proves the
    # buttons are still packed in the ribbon after the menu buttons were rebuilt.
    assert shell.back_button.winfo_exists() and shell.back_button.winfo_manager() == "pack"
    assert shell.forward_button.winfo_exists() and shell.forward_button.winfo_manager() == "pack"
    assert str(shell.back_button["state"]) == "normal"
    shell._toggle_dark_mode()
    shell._go_back()
    assert active(shell) == "part_builder"


def test_backs_in_a_row_open_the_easter_egg(shell, monkeypatch):
    from master_front_end import shell as shell_module

    opened = []
    monkeypatch.setattr(shell_module.webbrowser, "open", opened.append)
    streak = 3  # Test with a low streak regardless of the production setting.
    monkeypatch.setattr(shell_module, "EASTER_EGG_BACKS", streak)

    def visit(count):
        for _ in range(count):
            shell.open_module("employee_registry")
            shell.open_module("customer_registry")

    def back(count):
        for _ in range(count):
            shell._go_back()

    visit(10)
    back(streak - 1)
    shell._go_forward()  # Forward breaks the streak.
    back(streak - 1)
    assert opened == []
    visit(10)  # So does a fresh jump.
    back(streak - 1)
    assert opened == []
    back(1)
    assert opened == [shell_module.EASTER_EGG_URL]
    back(streak - 1)
    assert opened == [shell_module.EASTER_EGG_URL]  # Count starts over.
    back(1)
    assert opened == [shell_module.EASTER_EGG_URL] * 2
