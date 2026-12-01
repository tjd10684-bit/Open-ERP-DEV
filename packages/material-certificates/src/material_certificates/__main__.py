import tkinter as tk
from tkinter import messagebox

from qms_common.database import DatabaseRegistry
from qms_common.database_picker import choose_database
from qms_common.theme import apply_saved_theme

from .gui import CertificateRegistryFrame


def main() -> None:
    root = tk.Tk()
    root.withdraw()
    apply_saved_theme(root)
    try:
        path = choose_database(root, DatabaseRegistry())
    except (RuntimeError, OSError) as error:
        messagebox.showerror("Material Certificates Startup Failed", str(error), parent=root)
        root.destroy()
        return
    if path is None:
        root.destroy()
        return
    root.title("Material Certificates")
    root.geometry("1100x750")
    frame = CertificateRegistryFrame(root)
    frame.pack(fill=tk.BOTH, expand=True)
    root.protocol("WM_DELETE_WINDOW", lambda: root.destroy() if frame.confirm_discard() else None)
    root.deiconify()
    root.mainloop()
