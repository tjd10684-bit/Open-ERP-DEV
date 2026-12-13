"""Standalone launcher for Quality Builder (the inspection_front_end package).

The real screens live in :mod:`inspection_front_end.app`, which is also imported directly by
the master front end shell to embed this module inside its own window. Run this file (or the
``inspection-front-end`` console script) to launch this module on its own.
"""

import logging
import tkinter as tk

from .app import add_help_menu, add_menu, build_content, confirm_close
from qms_common.measurement_modules.host import start_measurement_modules, stop_measurement_modules
from qms_common.theme import apply_saved_theme


def main() -> None:
    root = tk.Tk()
    apply_saved_theme(root)
    try:
        start_measurement_modules()
    except Exception:  # noqa: BLE001 - device modules must never stop Inspection from opening.
        logging.getLogger("open_erp").exception("Could not start measurement modules")

    root.title("Quality Builder")
    root.geometry("1200x700")

    menu_bar = tk.Menu(root)
    add_menu(menu_bar, root)
    add_help_menu(menu_bar, root)
    root.configure(menu=menu_bar)

    notebook = build_content(root)
    notebook.pack(fill="both", expand=True)

    def close():
        if confirm_close(notebook):
            root.destroy()

    root.protocol("WM_DELETE_WINDOW", close)
    try:
        root.mainloop()
    finally:
        stop_measurement_modules()


if __name__ == "__main__":
    main()
