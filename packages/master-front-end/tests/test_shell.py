"""Smoke tests for the master front end shell.

These construct a real (offscreen) Tk window, so they only run where a display is available -
which is fine for this project, since it's used interactively on Windows machines, not in a
headless CI pipeline.
"""

import tkinter as tk
import queue
import threading
import time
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


def test_crystal_ball_uses_remote_store_when_api_is_enabled(monkeypatch):
    from erp_api.client import ApiClient, RemoteCrystalBallStore
    from crystal_ball import app as crystal_ball_app
    from master_front_end import module_registry

    calls = {}

    class Frame:
        def pack(self, **_kwargs):
            pass

    monkeypatch.setattr(module_registry, "_api_client", ApiClient("http://localhost", "x" * 32))
    monkeypatch.setattr(module_registry, "_content", {})
    monkeypatch.setattr(
        crystal_ball_app, "build_content",
        lambda parent, store=None: calls.update(parent=parent, store=store) or Frame(),
    )

    module_registry._build_crystal_ball(object())

    assert isinstance(calls["store"], RemoteCrystalBallStore)


@pytest.mark.parametrize("api_enabled", [False, True])
def test_expense_tracker_store_matches_api_mode(monkeypatch, api_enabled):
    from erp_api.client import ApiClient, RemoteExpenseStore
    from expense_tracker import app as expense_app
    from master_front_end import module_registry

    class Frame:
        def pack(self, **_kwargs):
            pass

    calls = {}
    client = ApiClient("http://localhost", "x" * 32) if api_enabled else None
    monkeypatch.setattr(module_registry, "_api_client", client)
    monkeypatch.setattr(module_registry, "_content", {})
    monkeypatch.setattr(
        expense_app, "build_content", lambda parent, *, store: calls.update(store=store) or Frame(),
    )
    module_registry._build_expense_tracker(object())

    if api_enabled:
        assert isinstance(calls["store"], RemoteExpenseStore)
    else:
        assert calls["store"] is None


@pytest.mark.parametrize("api_enabled", [False, True])
def test_finance_switches_all_stores_together(monkeypatch, api_enabled):
    from erp_api.client import ApiClient, RemoteExpenseStore, RemoteFinanceStore, RemoteReconciliationStore
    from finance import app as finance_app
    from master_front_end import module_registry

    class Frame:
        def pack(self, **_kwargs):
            pass

    calls = {}
    client = ApiClient("http://localhost", "x" * 32) if api_enabled else None
    monkeypatch.setattr(module_registry, "_api_client", client)
    monkeypatch.setattr(finance_app, "build_content", lambda parent, **kwargs: calls.update(kwargs) or Frame())
    module_registry._build_finance(object())

    for key, store_type in (
        ("store", RemoteFinanceStore), ("reconciliation_store", RemoteReconciliationStore),
        ("expense_store", RemoteExpenseStore),
    ):
        if api_enabled:
            assert isinstance(calls[key], store_type)
        else:
            assert key not in calls


def test_agent_api_part_navigation_runs_on_the_ui_thread(monkeypatch):
    from master_front_end import module_registry

    shell = object.__new__(MasterShell)
    shell.root = type("Root", (), {"grab_current": lambda _self: None})()
    shell._agent_api_actions = queue.Queue(maxsize=10)
    shell._agent_api_server = None
    shell._agent_api_poll_id = None
    shell._agent_api_review_open = False
    request = {
        "part_build_id": "build-1",
        "customer": "Acme",
        "part_number": "P-10",
        "revision": "B",
    }
    ui_thread_id = threading.get_ident()
    calls = []
    monkeypatch.setattr(
        module_registry,
        "open_part_build",
        lambda *args: calls.append((threading.get_ident(), args)) or True,
    )
    result = []
    worker = threading.Thread(target=lambda: result.append(shell._queue_agent_api_part_open(request)))
    worker.start()
    deadline = time.monotonic() + 5
    while shell._agent_api_actions.empty() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not shell._agent_api_actions.empty()

    shell._process_agent_api_actions()
    worker.join(timeout=3)

    assert not worker.is_alive()
    assert result == [True]
    assert calls == [(ui_thread_id, ("Acme", "P-10", "B", "build-1"))]


def test_agent_api_actions_wait_while_a_combobox_list_is_open():
    from tkinter import ttk

    root = tk.Tk()
    try:
        combo = ttk.Combobox(root, values=("A", "B"), state="readonly")
        combo.pack()
        root.update()
        shell = object.__new__(MasterShell)
        shell.root = root
        shell._agent_api_actions = queue.Queue(maxsize=10)
        shell._agent_api_server = object()
        shell._agent_api_poll_id = None
        shell._agent_api_review_open = False
        opened = []
        shell.open_module = lambda module: opened.append(module) or True
        completed, result = threading.Event(), {}
        shell._agent_api_actions.put(({"action": "open_module", "module": "crystal_ball"}, completed, result))

        combo.tk.call("ttk::combobox::Post", str(combo))
        root.update()
        try:
            shell._process_agent_api_actions()
            assert not completed.is_set() and shell._agent_api_poll_id is not None
        finally:
            combo.tk.call("ttk::combobox::Unpost", str(combo))
        root.update()

        root.after_cancel(shell._agent_api_poll_id)
        shell._agent_api_poll_id = None
        shell._process_agent_api_actions()
        assert completed.is_set() and result == {"opened": True} and opened == ["crystal_ball"]
        root.after_cancel(shell._agent_api_poll_id)
    finally:
        root.destroy()


def test_agent_api_part_navigation_waits_until_user_editor_closes(monkeypatch):
    from part_builder import gui as part_builder_gui
    from part_builder.part_model import OperationLine, PartBuild
    from part_builder.persistence import PartBuildStore

    original_build = PartBuild(
        part_number="PART-A",
        revision="A",
        customer="Example",
        operation_lines=[OperationLine(op_type="Mill", description="Original A")],
    )
    other_build = PartBuild(
        part_number="PART-B",
        revision="A",
        customer="Example",
        operation_lines=[OperationLine(op_type="Mill", description="Original B")],
    )
    PartBuildStore.save(original_build, as_new=True)
    PartBuildStore.save(other_build, as_new=True)

    root = tk.Tk()
    shell = None
    try:
        shell = MasterShell(root)
        shell._agent_api_actions = queue.Queue(maxsize=10)
        part_builder = shell._containers["part_builder"].winfo_children()[0]
        assert part_builder.open_part_for(
            "Example", "PART-A", "A", original_build.entity_id, require_existing=True,
        )
        part_builder.op_tree.selection_set("0")
        monkeypatch.setattr(part_builder, "_confirm_discard_changes", lambda _title: True)
        original_dialog = part_builder_gui._OperationLineDialog
        action_state = {}

        def editor_with_queued_navigation(parent, rates, line=None):
            dialog = original_dialog.__new__(original_dialog)

            def edit_and_queue_navigation():
                dialog.description.delete(0, tk.END)
                dialog.description.insert(0, "Edited A")
                completed = threading.Event()
                result = {}
                shell._agent_api_actions.put(({
                    "action": "open_part",
                    "customer": "Example",
                    "part_number": "PART-B",
                    "revision": "A",
                    "part_build_id": other_build.entity_id,
                }, completed, result))
                shell._process_agent_api_actions()
                action_state["deferred"] = not completed.is_set()
                action_state["still_editing_a"] = part_builder.current_build_id == original_build.entity_id
                dialog._save()

            root.after(100, edit_and_queue_navigation)
            original_dialog.__init__(dialog, parent, rates, line)
            return dialog

        monkeypatch.setattr(part_builder_gui, "_OperationLineDialog", editor_with_queued_navigation)
        part_builder._edit_operation()

        assert action_state == {"deferred": True, "still_editing_a": True}
        assert part_builder.current_build_id == original_build.entity_id
        assert part_builder.part_build.operation_lines[0].description == "Edited A"

        shell._process_agent_api_actions()
        assert part_builder.current_build_id == other_build.entity_id
        assert part_builder.part_build.operation_lines[0].description == "Original B"
    finally:
        if shell is not None:
            shell.stop_agent_api()
        root.destroy()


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
    from crystal_ball.ranking_trend import CPI_ADJUSTED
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
        chart.dollars_var.set(CPI_ADJUSTED)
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


@pytest.mark.parametrize("save_outcome", ["saved", "retry", "cancel"])
def test_normal_close_finishes_inspection_writes_or_keeps_results_open(tmp_path, monkeypatch, save_outcome):
    from inspection_front_end.modules import excel_storage
    from inspection_front_end.modules.excel_storage import (
        Batch, Characteristic, InspectionPlan, InspectionWorkbook, create_workbook, load_workbook_data,
    )
    from master_front_end import shell as shell_module
    from qms_common.session import find_participants

    root = tk.Tk()
    root.withdraw()
    try:
        shell = MasterShell(root)
        shell.open_module("inspection_front_end")
        frame = next(participant for participant in find_participants(shell._containers["inspection_front_end"])
                     if participant.session_key == "inspection_front_end.inspection")
        plan = InspectionPlan("TEST", characteristics=[Characteristic(1, measurement_type="visual")])
        batch = Batch("B", part_number="TEST")
        path = create_workbook(tmp_path / "job.xlsx", InspectionWorkbook(plan, batch))
        frame.set_job(plan, batch, path)
        frame.activate_job()
        write = excel_storage._save_workbook_now
        failures = [] if save_outcome == "saved" else [PermissionError("workbook locked")]

        def save(*args):
            if failures:
                raise failures.pop()
            return write(*args)

        monkeypatch.setattr(excel_storage, "_save_workbook_now", save)
        prompts, destroyed = [], []
        monkeypatch.setattr(shell_module, "create_recovery_snapshot", lambda: None)
        monkeypatch.setattr(shell_module.messagebox, "askretrycancel",
                            lambda *args, **kwargs: prompts.append(args[1]) or save_outcome == "retry")
        monkeypatch.setattr(root, "destroy", lambda: destroyed.append(True))
        assert frame.record_measurement(frame.characteristics[0], None, "PASS")
        shell._close()

        if save_outcome == "cancel":
            assert not destroyed
            assert frame._save_error is not None and len(frame._workbook.measurements) == 1
            assert "keeps Open ERP open" in prompts[0]
            monkeypatch.setattr(shell_module.messagebox, "askretrycancel", lambda *args, **kwargs: True)
            shell._close()
        assert destroyed == [True]
        assert frame._save_future is None and frame._save_error is None
        assert len(load_workbook_data(path).measurements) == 1
    finally:
        tk.Tk.destroy(root)


@pytest.mark.parametrize("close_path", ["normal", "timeout"])
def test_close_stops_agent_api_and_pending_navigation_before_window_destruction(monkeypatch, close_path):
    import socket

    from master_schedule.agent_api import AgentApiServer

    root = tk.Tk()
    shell = None
    try:
        shell = MasterShell(root)
        server = AgentApiServer(database.get_database_path(), shell.access)
        shell._agent_api_server = server
        token = server._pair({"code": server.pairing_code})["access_token"]
        shell._agent_api_actions = queue.Queue()
        completed = threading.Event()
        result = {}
        shell._agent_api_actions.put(({}, completed, result))
        shell._schedule_agent_api_action_poll()

        def verify_stopped():
            with pytest.raises(OSError):
                socket.create_connection(("127.0.0.1", server.port), timeout=1)
            assert not server._authorized(f"Bearer {token}")
            assert shell._agent_api_server is None
            assert shell._agent_api_poll_id is None
            assert shell._agent_api_actions is None
            assert completed.is_set() and "stopped" in result["error"]

        if close_path == "normal":
            destroyed = []

            def destroy():
                verify_stopped()
                destroyed.append(True)

            monkeypatch.setattr(root, "destroy", destroy)
            shell._finish_close()
            assert destroyed == [True]
        else:
            shell.session_timeout.before_close()
            verify_stopped()
    finally:
        if shell is not None:
            shell.stop_agent_api()
        tk.Tk.destroy(root)


def test_start_assistant_launches_the_chosen_program_with_a_fresh_pairing_code(tmp_path, monkeypatch):
    from master_front_end import assistant_launcher
    from master_front_end import shell as shell_module

    program = tmp_path / "Start Assistant.cmd"
    program.write_text("@echo off\r\n", encoding="ascii")
    assistant_launcher.save_assistant_program(program)
    launches = []
    monkeypatch.setattr(assistant_launcher, "launch_assistant", lambda *args: launches.append(args))
    questions = []
    prompts = []
    monkeypatch.setattr(shell_module.messagebox, "askyesno",
                        lambda title, message, *a, **k: questions.append(title) or prompts.append(message) or True)
    root = tk.Tk()
    shell = None
    try:
        shell = MasterShell(root)
        shell.open_module("master_schedule")

        shell._start_assistant()
        first = shell._agent_api_server
        assert questions == ["Enable Agent API?"]
        assert "record identifiers and timestamps" in prompts[0]
        assert "Time Tracker employee names and session times" in prompts[0]
        assert launches == [(program, f"http://127.0.0.1:{first.port}", first.pairing_code)]
        first._pair({"code": launches[0][2]})

        # The used code can't pair the new assistant, so Open ERP offers a restart instead of handing it over.
        shell._start_assistant()
        second = shell._agent_api_server
        assert questions == ["Enable Agent API?", "Restart Agent API?", "Enable Agent API?"]
        assert second is not first and second.pairing_available
        assert launches[1] == (program, f"http://127.0.0.1:{second.port}", second.pairing_code)
    finally:
        if shell is not None:
            shell.stop_agent_api()
        tk.Tk.destroy(root)


def test_cancelled_close_keeps_agent_api_running(monkeypatch):
    import socket

    from master_schedule.agent_api import AgentApiServer

    root = tk.Tk()
    shell = None
    try:
        shell = MasterShell(root)
        server = AgentApiServer(database.get_database_path(), shell.access)
        shell._agent_api_server = server
        monkeypatch.setattr(shell, "_confirm_close", lambda **_kwargs: False)

        shell._close()

        assert shell._agent_api_server is server
        with socket.create_connection(("127.0.0.1", server.port), timeout=1):
            pass
    finally:
        if shell is not None:
            shell.stop_agent_api()
        root.destroy()


def test_close_finishes_when_agent_api_stop_fails(monkeypatch):
    class FailingServer:
        def stop(self):
            raise OSError("socket already gone")

    root = tk.Tk()
    try:
        shell = MasterShell(root)
        shell._agent_api_server = FailingServer()
        destroyed = []
        monkeypatch.setattr(root, "destroy", lambda: destroyed.append(True))

        shell._finish_close()

        assert destroyed == [True]
        assert shell._agent_api_server is None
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


def test_master_shell_routes_api_screens_to_injected_api(tmp_path, monkeypatch):
    from erp_api.client import (
        ApiClient, RemoteBoardStore, RemoteCertificateStore, RemoteCustomerStore, RemoteEmployeeRegistryStore,
        RemoteCrystalBallStore, RemoteEmployeeStore, RemoteMaterialPlannerStore, RemoteMetrologyStore, RemoteToolingStore,
        RemoteInvoiceStore, RemoteJobReviewStore, RemoteMachineCapacityStore,
        RemotePurchaseOrderDeletion, RemoteOperationRates, RemotePartBuildDeletion, RemotePartBuildStore,
        RemotePurchaseOrderStore, RemoteQuoteFollowUpStore, RemoteQuoteSettingsStore, RemoteQuoteStore,
        RemoteScheduleStore, RemoteSessionStore,
    )
    from master_schedule.persistence import ScheduleStore

    ScheduleStore.load_rows()
    root = tk.Tk()
    loader = lambda: []
    saved = []
    saver = lambda line_id, comment: saved.append((line_id, comment))
    client = ApiClient("http://127.0.0.1:9", "x" * 43)
    monkeypatch.setattr(client, "master_schedule_rows", loader)
    monkeypatch.setattr(client, "set_master_schedule_comment", saver)
    monkeypatch.setattr(client, "sent_quote_follow_ups", lambda: [])
    monkeypatch.setattr(client, "customer_summaries", lambda **_kwargs: [])
    monkeypatch.setattr(client, "purchase_order_summaries", lambda **_kwargs: [])
    monkeypatch.setattr(client, "newest_purchase_order_id", lambda **_kwargs: None)
    monkeypatch.setattr(client, "invoice_summaries", lambda: [])
    monkeypatch.setattr(client, "closed_purchase_order_line_ids", lambda: set())
    monkeypatch.setattr(client, "employees", lambda **_kwargs: [])
    monkeypatch.setattr(client, "employee_choices", lambda **_kwargs: [])
    monkeypatch.setattr(client, "time_sessions", lambda *_args: [])
    monkeypatch.setattr(client, "crystal_ball_stock_counts", lambda: {})
    from qms_common.company_profile import CompanyProfile
    from quote_builder.margin import MarginLimits
    monkeypatch.setattr(client, "company_profile", CompanyProfile)
    monkeypatch.setattr(client, "timeout_minutes", lambda: 60)
    monkeypatch.setattr(client, "crystal_ball_margin_limits", MarginLimits)
    monkeypatch.setattr(client, "document_root_setting", lambda: None)
    from part_builder.operation_rates import OperationRates
    monkeypatch.setattr(client, "operation_rates", lambda: OperationRates().load())
    try:
        shell = MasterShell(root, api_client=client)
        shell.open_module("master_schedule")
        root.update()
        schedule = shell._containers["master_schedule"].winfo_children()[0]

        assert schedule._schedule_rows_loader is loader
        assert schedule._schedule_comment_saver is saver
        assert isinstance(schedule._schedule_store, RemoteScheduleStore)
        assert isinstance(schedule._invoice_store, RemoteInvoiceStore)
        assert isinstance(schedule.board_view.board_store, RemoteBoardStore)
        assert isinstance(schedule.board_view.capacity_store, RemoteMachineCapacityStore)
        assert isinstance(schedule.quotes_view._quote_store, RemoteQuoteStore)
        assert isinstance(schedule.quotes_view._follow_up_store, RemoteQuoteFollowUpStore)
        assert isinstance(schedule._stock_store, RemoteCrystalBallStore)

        shell.open_module("customer_registry")
        root.update()
        contacts = shell._containers["customer_registry"].winfo_children()[0]
        assert isinstance(contacts._store, RemoteCustomerStore)

        shell.open_module("part_builder")
        root.update()
        part_builder = shell._containers["part_builder"].winfo_children()[0]
        assert isinstance(part_builder.store, RemotePartBuildStore)
        assert isinstance(part_builder.tooling_store, RemoteToolingStore)
        assert isinstance(part_builder.deletion, RemotePartBuildDeletion)
        assert part_builder.delete_enabled

        shell.open_module("po_builder")
        root.update()
        po_builder = shell._containers["po_builder"].winfo_children()[0]
        assert isinstance(po_builder._store, RemotePurchaseOrderStore)
        assert isinstance(po_builder._deletion, RemotePurchaseOrderDeletion)
        assert po_builder._customer_store is not None
        assert isinstance(po_builder._part_store, RemotePartBuildStore)
        assert isinstance(po_builder._quote_store, RemoteQuoteStore)

        shell.open_module("job_traveler")
        root.update()
        job_builder = shell._containers["job_traveler"].winfo_children()[0]
        assert isinstance(job_builder._review_store, RemoteJobReviewStore)
        assert isinstance(job_builder._part_store, RemotePartBuildStore)
        assert isinstance(job_builder._stock_store, RemoteCrystalBallStore)

        shell.open_module("invoicing")
        root.update()
        invoicing = shell._containers["invoicing"].winfo_children()[0]
        assert isinstance(invoicing._store, RemoteInvoiceStore)
        assert isinstance(invoicing._purchase_order_store, RemotePurchaseOrderStore)
        assert isinstance(invoicing._customer_store, RemoteCustomerStore)
        assert isinstance(invoicing._quote_store, RemoteQuoteStore)
        assert isinstance(invoicing._part_build_store, RemotePartBuildStore)
        assert isinstance(invoicing._operation_rates, RemoteOperationRates)
        assert isinstance(invoicing._quote_settings_store, RemoteQuoteSettingsStore)

        shell.open_module("employee_registry")
        root.update()
        registry = shell._containers["employee_registry"].winfo_children()[0]
        assert isinstance(registry._store, RemoteEmployeeRegistryStore)

        shell.open_module("time_tracker")
        root.update()
        tracker = shell._containers["time_tracker"].winfo_children()[0]
        assert isinstance(tracker._employee_store, RemoteEmployeeStore)
        assert isinstance(tracker._session_store, RemoteSessionStore)

        shell.open_module("sales")
        root.update()
        sales_screen = shell._containers["sales"].winfo_children()[0]
        assert isinstance(sales_screen._store, RemoteCustomerStore)

        remote_metrology_reads = []
        monkeypatch.setattr(RemoteMetrologyStore, "list_tools", lambda self: remote_metrology_reads.append(self) or [])
        shell.open_module("metrology_library")
        root.update()
        metrology_frames = []

        def find_metrology_tabs(widget):
            for child in widget.winfo_children():
                if hasattr(child, "store") and isinstance(child.store, RemoteMetrologyStore):
                    metrology_frames.append(child)
                find_metrology_tabs(child)

        find_metrology_tabs(shell._containers["metrology_library"])
        assert metrology_frames and remote_metrology_reads

        monkeypatch.setattr(client, "material_certificates", lambda **_kwargs: [])
        shell.open_module("material_certificates")
        root.update()
        certificates = shell._containers["material_certificates"].winfo_children()[0]
        assert isinstance(certificates.store, RemoteCertificateStore)
        assert certificates.list.store is certificates.store

        monkeypatch.setattr(client, "material_plan_summaries", lambda: [])
        shell.open_module("material_planner")
        root.update()
        planner = shell._containers["material_planner"].winfo_children()[0]
        assert isinstance(planner.store, RemoteMaterialPlannerStore)
        assert isinstance(planner.purchase_order_store, RemotePurchaseOrderStore)
        assert isinstance(planner.part_build_store, RemotePartBuildStore)
        assert isinstance(planner.certificate_store, RemoteCertificateStore)

        monkeypatch.setattr(client, "tooling_items", lambda: {})
        monkeypatch.setattr(client, "tooling_assemblies", lambda: [])
        monkeypatch.setattr(client, "tooling_usage", lambda: {})
        monkeypatch.setattr(client, "tooling_machines", lambda: [])
        monkeypatch.setattr(client, "tooling_machine_by_name", lambda _name: None)
        monkeypatch.setattr(client, "tooling_custom_types", lambda: {})
        monkeypatch.setattr(client, "tooling_stored_series", lambda: {})
        monkeypatch.setattr(client, "tooling_churn_profiles", lambda: [])
        shell.open_module("tooling_library")
        root.update()
        tooling = shell._containers["tooling_library"].winfo_children()[0]
        assert isinstance(tooling.store, RemoteToolingStore)
        assert isinstance(tooling.supplier_store, RemoteCustomerStore)

        from erp_api.client import RemoteMetrologyLookups, RemoteProductionLookups
        from inspection_front_end import stores

        quality = stores.active()
        assert isinstance(quality.production, RemoteProductionLookups)
        assert isinstance(quality.metrology, RemoteMetrologyLookups)
        assert isinstance(quality.part_builds, RemotePartBuildStore)
        assert isinstance(quality.purchase_orders, RemotePurchaseOrderStore)
        assert isinstance(quality.certificates, RemoteCertificateStore)
        assert isinstance(quality.customers, RemoteCustomerStore)
        assert isinstance(quality.employees, RemoteEmployeeStore)
    finally:
        root.destroy()
        from master_front_end.module_registry import set_api_client

        set_api_client(None)
    from inspection_front_end import stores
    from part_builder.persistence import PartBuildStore

    assert stores.active().part_builds is PartBuildStore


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


def test_agent_api_opens_offered_modules_but_never_employee_registry():
    root = tk.Tk()
    shell = None
    try:
        shell = MasterShell(root)
        modules = shell._agent_api_modules()
        assert "employee_registry" not in modules
        assert modules["material_planner"] == "Material Planner"
        assert set(modules) == {entry.module_id for entry in MODULES} - {"employee_registry"}

        shell._agent_api_actions = queue.Queue(maxsize=10)
        shell._agent_api_server = object()
        shell._schedule_agent_api_action_poll()
        results = []
        worker = threading.Thread(target=lambda: results.append(shell._queue_agent_api_module_open("material_planner")))
        worker.start()
        deadline = time.monotonic() + 5
        while worker.is_alive() and time.monotonic() < deadline:
            root.update()
            time.sleep(0.01)
        worker.join(timeout=1)

        assert results == [True]
        assert shell._active_module_id == "material_planner"
    finally:
        if shell is not None:
            shell._agent_api_server = None
            shell.stop_agent_api()
        root.destroy()


def test_agent_api_opens_the_exact_saved_part_in_part_builder(tmp_path, monkeypatch):
    import json
    import queue
    import threading
    import time
    from urllib.request import Request, urlopen

    from master_front_end.access import Access
    from part_builder.part_model import OperationLine, PartBuild
    from part_builder.persistence import PartBuildStore
    from qms_common import database as suite_database
    from qms_common.database import create_database_file
    from master_schedule.agent_api import AgentApiServer

    database_path = create_database_file(tmp_path / "erp.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", database_path)
    build = PartBuild(
        part_number="P-10",
        revision="B",
        customer="Acme",
        operation_lines=[OperationLine(op_type="Saw", description="Cut to 1.0 in.")],
    )
    PartBuildStore.save(build, as_new=True)

    root = tk.Tk()
    shell = None
    server = None
    try:
        shell = MasterShell(root)
        shell._agent_api_actions = queue.Queue(maxsize=10)
        server = AgentApiServer(database_path, Access(), open_part=shell._queue_agent_api_part_open)
        shell._agent_api_server = server
        shell._schedule_agent_api_action_poll()
        pair_request = Request(
            f"http://127.0.0.1:{server.port}/v1/pair",
            data=json.dumps({"code": server.pairing_code}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(pair_request, timeout=5) as paired_response:
            paired = json.loads(paired_response.read())
        request_payload = {
            "build_ref": build.entity_id,
            "part_number": "P-10",
            "revision": "B",
            "customer": "Acme",
        }
        response = []
        failures = []

        def request_open() -> None:
            request = Request(
                f"http://127.0.0.1:{server.port}/v1/parts/open",
                data=json.dumps(request_payload).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {paired['access_token']}",
                },
                method="POST",
            )
            try:
                with urlopen(request, timeout=5) as result:
                    response.append(json.loads(result.read()))
            except Exception as error:
                failures.append(error)

        worker = threading.Thread(target=request_open)
        worker.start()
        deadline = time.monotonic() + 5
        while worker.is_alive() and time.monotonic() < deadline:
            root.update()
            time.sleep(0.01)
        worker.join(timeout=1)

        assert not worker.is_alive()
        assert not failures
        assert response == [{
            "opened": True,
            "cancelled": False,
            "part_number": "P-10",
            "revision": "B",
            "customer": "Acme",
        }]
        part_builder = shell._containers["part_builder"].winfo_children()[0]
        assert shell._active_module_id == "part_builder"
        assert part_builder.current_build_id == build.entity_id
        assert part_builder.part_build.operation_lines[0].description == "Cut to 1.0 in."
    finally:
        if shell is not None:
            shell.stop_agent_api()
        elif server is not None:
            server.stop()
        root.destroy()


def test_agent_api_step_edit_is_reviewed_in_part_builder_and_left_unsaved(tmp_path, monkeypatch):
    from part_builder import gui as part_builder_gui
    from part_builder.part_model import OperationLine, PartBuild
    from part_builder.persistence import PartBuildStore

    build = PartBuild(
        part_number="P-10", revision="B", customer="Acme",
        operation_lines=[
            OperationLine(op_type="Saw", description="Cut to 1.0 in.", total_minutes=2),
            OperationLine(op_type="Mill", description="Mill flats", total_minutes=5),
        ],
    )
    PartBuildStore.save(build, as_new=True)
    reviewed = []
    shell = None

    class Reviewer:
        def __init__(self, parent, rates, line=None, title="", instructions=""):
            # Another request while the review is open must get a clear answer, not wait silently.
            try:
                shell._queue_agent_api_part_open({"part_build_id": build.entity_id})
                busy = None
            except TimeoutError as error:
                busy = str(error)
            reviewed.append((line, title, parent.op_tree.selection(), instructions, busy))
            self.result = line

    monkeypatch.setattr(part_builder_gui, "_OperationLineDialog", Reviewer)
    root = tk.Tk()
    try:
        shell = MasterShell(root)
        shell._agent_api_actions = queue.Queue(maxsize=10)
        request = {
            "part_build_id": build.entity_id, "customer": "Acme", "part_number": "P-10", "revision": "B",
            "position": 2,
            "current": {"op_type": "Mill", "description": "Mill flats"},
            "changes": {"description": "Mill both flats", "total_minutes": 7.5},
        }

        def run_on_worker(payload):
            outcome = []

            def call():
                try:
                    outcome.append(shell._queue_agent_api_step_edit(payload))
                except Exception as error:  # noqa: BLE001 - the test inspects the raised error.
                    outcome.append(error)

            worker = threading.Thread(target=call)
            worker.start()
            deadline = time.monotonic() + 5
            while shell._agent_api_actions.empty() and time.monotonic() < deadline:
                time.sleep(0.01)
            shell._process_agent_api_actions()
            worker.join(timeout=3)
            assert not worker.is_alive()
            return outcome[0]

        assert run_on_worker(request) is True
        part_builder = shell._containers["part_builder"].winfo_children()[0]
        line, title, selection, instructions, busy = reviewed[0]
        assert (line.description, line.total_minutes, line.entity_id) == (
            "Mill both flats", 7.5, build.operation_lines[1].entity_id,
        )
        assert "Review" in title and selection == ("1",)
        assert "Save in Part Builder" in instructions
        assert busy is not None and "still waiting for you" in busy
        assert shell._agent_api_review_open is False
        assert part_builder.part_build.operation_lines[1].description == "Mill both flats"
        assert part_builder.has_unsaved_changes()
        assert PartBuildStore.load(build.entity_id).operation_lines[1].description == "Mill flats"

        stale = run_on_worker(request)
        assert isinstance(stale, ValueError) and "changed since it was read" in str(stale)
        assert len(reviewed) == 1
    finally:
        if shell is not None:
            shell.stop_agent_api()
        root.destroy()


def test_agent_api_plan_lines_save_and_show_without_replacing_unsaved_work(tmp_path):
    from datetime import date
    from types import SimpleNamespace

    from material_planner.model import MaterialPlan
    from material_planner.persistence import MaterialPlanStore
    from po_builder.persistence import PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder
    from qms_common.database import get_database_target

    order = PurchaseOrder(po_number="9002", customer="Acme")
    order.add_line_item("P-10", "B", 3, "2026-12-20")
    PurchaseOrderStore.save(order)
    root = tk.Tk()
    shell = None
    try:
        shell = MasterShell(root)
        shell._agent_api_actions = queue.Queue(maxsize=10)
        shell._agent_api_server = SimpleNamespace(database_path=get_database_target().resolve())
        request = {
            "week_of": date(2026, 12, 4), "line_refs": [(order.entity_id, order.line_items[0].entity_id)],
            "material": "", "notes": "",
        }

        def run_on_worker():
            outcome = []

            def call():
                try:
                    outcome.append(shell._queue_agent_api_plan_lines(request))
                except Exception as error:  # noqa: BLE001 - the test inspects the raised error.
                    outcome.append(error)

            worker = threading.Thread(target=call)
            worker.start()
            deadline = time.monotonic() + 5
            while shell._agent_api_actions.empty() and time.monotonic() < deadline:
                time.sleep(0.01)
            shell._process_agent_api_actions()
            worker.join(timeout=3)
            assert not worker.is_alive()
            return outcome[0]

        shell.open_module("material_planner")
        planner = shell._containers["material_planner"].winfo_children()[0]
        planner.name.set("2026-49 material list")
        refused = run_on_worker()
        assert isinstance(refused, ValueError) and "unsaved changes to 2026-49 Material List" in str(refused)
        assert MaterialPlanStore.list_summaries() == []

        planner.display(MaterialPlan(), persisted=False)
        shell.open_module("part_builder")
        result = run_on_worker()
        assert result["saved"] and result["shown"] and shell._active_module_id == "material_planner"
        assert planner.persisted and planner.plan.name == "2026-49 Material List"
        assert len(planner.plan.lines) == 1 and not planner.has_unsaved_changes()

        shell._agent_api_server = SimpleNamespace(database_path=tmp_path / "other.sqlite3")
        moved = run_on_worker()
        assert isinstance(moved, ValueError) and "database changed" in str(moved)
    finally:
        if shell is not None:
            shell._agent_api_server = None
            shell.stop_agent_api()
        root.destroy()


def test_agent_api_opens_a_saved_po_in_po_builder():
    from types import SimpleNamespace

    from po_builder.persistence import PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder
    from qms_common.database import get_database_target

    order = PurchaseOrder(po_number="9003", customer="Acme")
    order.add_line_item("P-10", "B", 3, "2026-12-20")
    PurchaseOrderStore.save(order)
    root = tk.Tk()
    shell = None
    try:
        shell = MasterShell(root)
        shell._agent_api_actions = queue.Queue(maxsize=10)
        shell._agent_api_server = SimpleNamespace(database_path=get_database_target().resolve())
        results = []
        worker = threading.Thread(target=lambda: results.append(
            shell._queue_agent_api_record_open({"kind": "po", "record_id": order.entity_id})))
        worker.start()
        deadline = time.monotonic() + 5
        while shell._agent_api_actions.empty() and time.monotonic() < deadline:
            time.sleep(0.01)
        shell._process_agent_api_actions()
        worker.join(timeout=3)

        assert results == [True] and shell._active_module_id == "po_builder"
        assert shell._containers["po_builder"].winfo_children()[0].current_po_id == order.entity_id
    finally:
        if shell is not None:
            shell._agent_api_server = None
            shell.stop_agent_api()
        root.destroy()


def test_agent_api_limits_crystal_ball_to_listed_parts():
    from types import SimpleNamespace

    from po_builder.persistence import PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder
    from qms_common.database import get_database_target

    order = PurchaseOrder(po_number="9004", customer="Acme")
    order.add_line_item("P-10", "B", 3, "2026-12-20")
    PurchaseOrderStore.save(order)
    root = tk.Tk()
    shell = None
    try:
        shell = MasterShell(root)
        shell._agent_api_actions = queue.Queue(maxsize=10)
        shell._agent_api_server = SimpleNamespace(database_path=get_database_target().resolve())
        results = []
        request = {"parts": [["Acme", "P-10", "B"], ["Acme", "MISSING", ""]], "label": "ordered together"}
        worker = threading.Thread(target=lambda: results.append(shell._queue_agent_api_crystal_ball(request)))
        worker.start()
        deadline = time.monotonic() + 5
        while shell._agent_api_actions.empty() and time.monotonic() < deadline:
            time.sleep(0.01)
        shell._process_agent_api_actions()
        worker.join(timeout=3)

        assert results == [{"opened": True, "found": 1}] and shell._active_module_id == "crystal_ball"
        crystal = shell._containers["crystal_ball"].winfo_children()[0]
        assert crystal.schedule_notice.cget("text").startswith("From Edgar (ordered together): 1 of 2")
    finally:
        if shell is not None:
            shell._agent_api_server = None
            shell.stop_agent_api()
        root.destroy()


def test_saved_quote_pdf_is_selected_in_file_explorer_without_creating_folders(tmp_path, monkeypatch):
    import os

    from customer_registry.customer_model import Customer
    from customer_registry.folders import ensure_quotes_folder
    from customer_registry.persistence import CustomerStore
    from master_front_end import module_registry
    from qms_common import documents
    from qms_common.document_store import setup_document_root
    from quote_builder.persistence import QuoteStore
    from quote_builder.quote_model import Quote

    shown = []
    monkeypatch.setattr(documents, "show_in_file_manager", shown.append)
    root = setup_document_root(tmp_path / "ERP")
    CustomerStore.save(Customer(name="Acme", customer_code="ACM"))
    CustomerStore.save(Customer(name="Beta", customer_code="BET"))
    quote = Quote(customer="Acme", quote_number="Q-1")
    QuoteStore.save(quote)
    other = Quote(customer="Beta", quote_number="Q-2")
    QuoteStore.save(other)
    old = ensure_quotes_folder(root, "Acme", 2025) / "QUOTE Q-1.pdf"
    new = ensure_quotes_folder(root, "Acme", 2026) / "QUOTE Q-1.pdf"
    for path in (old, new):
        path.write_bytes(b"%PDF")
    os.utime(old, (1, 1))
    (new.parent / "~$working").mkdir()
    (new.parent / "~$working" / "QUOTE Q-1.pdf").write_bytes(b"%PDF")

    result = module_registry.show_saved_document_pdf("quote", quote.entity_id)
    assert result == {"found": True, "file_name": "QUOTE Q-1.pdf", "path": str(new), "other_copies": 1}
    assert shown == [new]

    missing = module_registry.show_saved_document_pdf("quote", other.entity_id)
    assert not missing["found"] and missing["file_name"] == "QUOTE Q-2.pdf"
    assert not any((root / "100 CUSTOMERS").glob("BET*")) and shown == [new]
    with pytest.raises(ValueError):
        module_registry.show_saved_document_pdf("quote", "missing")


def test_agent_api_lists_and_opens_only_allowed_files_in_a_saved_po_folder(tmp_path, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace

    from master_front_end import module_registry
    from master_front_end.access import Access
    from po_builder.persistence import PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder
    from qms_common import documents
    from qms_common.database import get_database_target
    from qms_common.document_store import setup_document_root
    from qms_common.record_folders import ensure_record_folder

    opened = []
    monkeypatch.setattr(documents, "open_file", opened.append)
    root = setup_document_root(tmp_path / "ERP")
    orders = []
    for number in ("9005", "9006"):
        order = PurchaseOrder(po_number=number, customer="Acme")
        order.add_line_item("P-10", "B", 3, "2026-12-20")
        PurchaseOrderStore.save(order)
        orders.append(order)
    folder = ensure_record_folder(root, "purchase_order", orders[0].entity_id, "ORDERS/PO 9005")
    (folder / "PO 9005.pdf").write_bytes(b"%PDF")
    (folder / "setup.exe").write_bytes(b"MZ")
    tk_root = tk.Tk()
    try:
        shell = object.__new__(MasterShell)
        shell.root = tk_root
        shell._agent_api_actions = queue.Queue(maxsize=10)
        shell._agent_api_server = SimpleNamespace(database_path=get_database_target().resolve())
        shell._agent_api_poll_id = None
        shell._agent_api_review_open = False

        def run(action, order, **request):
            completed, result = threading.Event(), {}
            request = {"action": action, "record_type": "purchase_order", "record_id": order.entity_id, **request}
            shell._agent_api_actions.put((request, completed, result))
            shell._process_agent_api_actions()
            tk_root.after_cancel(shell._agent_api_poll_id)
            shell._agent_api_poll_id = None
            assert completed.is_set()
            return result

        listing = run("list_documents", orders[0], subfolder="")["listing"]
        assert {file["path"]: file["openable"] for file in listing["files"]} == {"PO 9005.pdf": True, "setup.exe": False}
        assert listing["found"] and Path(listing["folder"]).samefile(folder)
        assert run("open_document", orders[0], path="PO 9005.pdf")["opened_document"] == {
            "file_name": "PO 9005.pdf", "path": "PO 9005.pdf",
        }
        assert [path.name for path in opened] == ["PO 9005.pdf"]
        assert run("list_documents", orders[1], subfolder="")["listing"] == {"found": False}
        for order, path, message in ((orders[0], "setup.exe", "not a document type"),
                                     (orders[1], "PO 9006.pdf", "does not have a document folder")):
            error = run("open_document", order, path=path)["error"]
            assert isinstance(error, ValueError) and message in str(error)
        monkeypatch.setattr(module_registry, "_access", Access(permissions=frozenset({"master_schedule"})))
        assert isinstance(run("open_document", orders[0], path="PO 9005.pdf")["error"], PermissionError)
        shell._agent_api_server = SimpleNamespace(database_path=tmp_path / "other.sqlite3")
        assert "database changed" in str(run("list_documents", orders[0], subfolder="")["error"])
        assert len(opened) == 1
    finally:
        tk_root.destroy()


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
        assert labels[-14:] == [
            "Document Folder...", "Open Document Folder", "Document Inbox...",
            "Folder Cleanup...", "Agent API...", "Start Assistant", "Assistant Program...",
            "Company Profile...", "Session Timeout...", "Unsaved Drafts...",
            "Users & Permissions...", "Backup Settings...", "To Do Settings...", "Margin Colors...",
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
