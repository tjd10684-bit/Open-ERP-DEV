"""Standalone launcher using the same selected database and theme as Open ERP."""

import tkinter as tk
from tkinter import messagebox

from qms_common.database import DatabaseRegistry
from qms_common.database_picker import choose_database
from qms_common.theme import apply_saved_theme

from .app import add_menu, build_content


def main() -> None:
    root = tk.Tk()
    root.withdraw()
    apply_saved_theme(root)
    try:
        path = choose_database(root, DatabaseRegistry())
        if path is None:
            root.destroy()
            return
        content = build_content(root)
    except (RuntimeError, OSError) as error:
        messagebox.showerror("Expense Tracker Startup Failed", str(error), parent=root)
        root.destroy()
        return
    root.title("Expense Tracker")
    root.geometry("1200x850")
    content.pack(fill="both", expand=True)
    menu = tk.Menu(root)
    add_menu(menu, root, content)
    root.configure(menu=menu)

    def close() -> None:
        if content.confirm_discard():
            root.destroy()

    root.protocol("WM_DELETE_WINDOW", close)
    root.deiconify()
    root.mainloop()


if __name__ == "__main__":
    main()
