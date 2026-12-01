"""Standalone launcher for Quote Builder.

The real screen lives in :mod:`quote_builder.app`, which is also imported directly by the
master front end shell to embed this module inside its own window. Run this file (or the
``quote-builder`` console script) to launch this module on its own.
"""

import tkinter as tk
from tkinter import messagebox

from qms_common.database import DatabaseRegistry, open_connection
from qms_common.database_picker import choose_database
from .app import add_menu, build_content
from part_builder.operation_rates import OperationRates
from .persistence import ensure_schema
from qms_common.theme import apply_saved_theme


def main() -> None:
    root = tk.Tk()
    apply_saved_theme(root)
    root.withdraw()
    try:
        database_path = choose_database(root, DatabaseRegistry())
    except (RuntimeError, OSError) as error:
        messagebox.showerror("Quote Builder Startup Failed", str(error), parent=root)
        root.destroy()
        return
    if database_path is None:
        root.destroy()
        return
    try:
        with open_connection(database_path) as connection:
            ensure_schema(connection)
        OperationRates().load()
    except (RuntimeError, OSError) as error:
        messagebox.showerror("Quote Builder Startup Failed", str(error), parent=root)
        root.destroy()
        return

    root.title("Quote Builder")
    root.geometry("1200x800")

    menu_bar = tk.Menu(root)
    add_menu(menu_bar, root)
    root.configure(menu=menu_bar)

    content = build_content(root)
    content.pack(fill="both", expand=True)

    root.deiconify()
    root.mainloop()


if __name__ == "__main__":
    main()
