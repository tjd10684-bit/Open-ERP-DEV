"""Standalone launcher for Crystal Ball.

The real screen lives in :mod:`crystal_ball.app`, which is also imported directly by the master
front end shell to embed this module inside its own window. Run this file (or the ``crystal-ball``
console script) to launch this module on its own.
"""

import tkinter as tk
from tkinter import messagebox

from qms_common.database import DatabaseRegistry, open_connection
from qms_common.database_picker import choose_database
from qms_common.theme import apply_saved_theme

from .app import add_menu, build_content
from .persistence import ensure_schema


def main() -> None:
    root = tk.Tk()
    apply_saved_theme(root)
    root.withdraw()
    try:
        database_path = choose_database(root, DatabaseRegistry())
    except (RuntimeError, OSError) as error:
        messagebox.showerror("Crystal Ball Startup Failed", str(error), parent=root)
        root.destroy()
        return
    if database_path is None:
        root.destroy()
        return
    try:
        with open_connection(database_path) as connection:
            ensure_schema(connection)
    except (RuntimeError, OSError) as error:
        messagebox.showerror("Crystal Ball Startup Failed", str(error), parent=root)
        root.destroy()
        return

    root.title("Crystal Ball")
    root.geometry("1500x850")

    content = build_content(root)
    content.pack(fill="both", expand=True)

    menu_bar = tk.Menu(root)
    add_menu(menu_bar, root, content)
    root.configure(menu=menu_bar)

    root.deiconify()
    root.mainloop()


if __name__ == "__main__":
    main()
