"""Embeddable content for Quality Builder (the inspection_front_end package).

Split out of ``__main__`` so the master front end (or any other host window) can embed this
module's screens inside its own window/menu, while ``__main__.main()`` still launches this
module standalone exactly as before.
"""

from __future__ import annotations

import logging
from tkinter import Menu, Widget, messagebox, ttk

from qms_common.folder_actions import resolve_record_folder
from qms_common.measurement_accessory import Equipment, get_accessory
from qms_common.measurement_modules import current_manager
from qms_common.measurement_modules.host import start_measurement_modules, sync_registration
from qms_common.measurement_modules.window import show_modules_window
from qms_common.session import find_participants
from qms_common.user_guide import show_user_guide

from .gui.plan_setup import PlanSetupFrame
from .gui.job_info import JobInfoFrame
from .gui.inspection import InspectionFrame
from .gui.results import ResultsFrame
from .gui.in_process import InProcessFrame
from .gui.characteristic_image import StockImageManager
from .modules.characteristic_images import seed_stock_images
from .modules.tool_lookup import load_asset_tag_options


def build_content(parent: Widget) -> ttk.Notebook:
    """Build this module's screens (its own horizontal tabs) inside ``parent``.

    Returns the ``ttk.Notebook`` widget; callers are responsible for packing/gridding it.
    """
    notebook = ttk.Notebook(parent)

    plan_tab = PlanSetupFrame(notebook)
    inspection_tab = InspectionFrame(notebook)
    inspection_tab.plan_frame = plan_tab
    results_tab = ResultsFrame(notebook)
    in_process_tab = InProcessFrame(notebook, plan_provider=plan_tab.get_current_plan)
    job_tab = JobInfoFrame(
        notebook,
        plan_tab,
        inspection_tab,
        results_tab,
        in_process_tab,
    )
    plan_tab.plan_change_handler = job_tab.confirm_and_clear_for_plan_change

    notebook.add(job_tab, text="Job Info")
    notebook.add(plan_tab, text="Inspection Plan")
    notebook.add(in_process_tab, text="In Process")
    notebook.add(inspection_tab, text="Inspection")
    notebook.add(results_tab, text="Results")

    def on_tab_changed(_event=None):
        if notebook.select() == str(in_process_tab):
            in_process_tab.start_inspection()
        elif notebook.select() == str(inspection_tab):
            inspection_tab.start_inspection()
        elif notebook.select() == str(results_tab):
            results_tab.refresh()

    notebook.bind("<<NotebookTabChanged>>", on_tab_changed)
    return notebook


def confirm_close(parent: Widget) -> bool:
    """Finish recorded measurement writes before either host closes Quality Builder."""
    return all(
        participant.confirm_close()
        for participant in find_participants(parent) if isinstance(participant, InspectionFrame)
    )


def add_help_menu(menu_bar: Menu, dialog_parent: Widget) -> None:
    """Add shared help for standalone Inspection; the suite supplies its own Help menu."""
    help_menu = Menu(menu_bar, tearoff=False)
    help_menu.add_command(
        label="User Guide...",
        command=lambda:         show_user_guide(dialog_parent, "QUALITY BUILDER"),
    )
    menu_bar.add_cascade(label="Help", menu=help_menu)


def show_stock_images(parent: Widget) -> None:
    folder = resolve_record_folder(parent, "Stock Inspection Images", seed_stock_images)
    if folder is not None:
        StockImageManager(parent.winfo_toplevel(), folder).run()


def add_menu(menu_bar: Menu, dialog_parent: Widget) -> None:
    settings = Menu(menu_bar, tearoff=False)
    settings.add_command(label="Stock Inspection Images...", command=lambda: show_stock_images(dialog_parent))
    settings.add_command(label="Measurement Devices...", command=lambda: show_measurement_devices(dialog_parent))
    menu_bar.add_cascade(label="Settings", menu=settings)


def show_measurement_devices(parent: Widget) -> None:
    """Open the registered provider's setup, or the installed-module list when none is registered."""
    inspections = [
        participant for participant in find_participants(parent.nametowidget("."))
        if isinstance(participant, InspectionFrame)
    ]
    for inspection in inspections:
        inspection.capture_controls.invalidate("Device setup opened; capture again after setup.")
    try:
        equipment = tuple(
            Equipment(option["id"], option["tag"], option["name"], option["category"])
            for option in load_asset_tag_options()
        )
        registration = get_accessory()
        if registration is not None:
            registration.configure(parent, equipment)
        else:
            show_modules_window(parent, start_measurement_modules(), equipment)
    except (OSError, RuntimeError, ValueError, TypeError) as error:
        logging.getLogger("open_erp").error("Measurement device setup failed", exc_info=True)
        messagebox.showerror("Measurement Devices", str(error), parent=parent)
    finally:
        manager = current_manager(create=False)
        if manager is not None:
            sync_registration(manager)
        for inspection in inspections:
            if inspection.winfo_exists():
                inspection.capture_controls.refresh()
