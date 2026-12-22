"""Database > Company Profile: report branding and a separate application window icon."""

from __future__ import annotations

import tkinter as tk
from io import BytesIO
from pathlib import Path
from tkinter import colorchooser, filedialog, messagebox, ttk
from typing import TYPE_CHECKING

from PIL import Image, ImageTk

from qms_common.company_profile import (
    CompanyProfile,
    load_company_profile,
    logo_kind,
    read_logo_file,
    save_company_profile,
)
from qms_common.database import DatabaseError, get_database_path
from qms_common import desktop_api
from qms_common.gui_helpers import center_window
from qms_common.report_widgets import ScrollableTab
from qms_common.save_shortcut import SaveButton
from qms_common.theme import theme_menu

from qms_common.user_guide import show_user_guide
from .application_icon import set_window_icon
from .icon_crop_dialog import IconCropDialog

if TYPE_CHECKING:
    from erp_api.client import ApiClient

_INTRO = (
    "Company details and logo are printed on quotes, invoices, job travelers and inspection reports. "
    "The optional application icon is separate. Saved in the database and shared by every computer."
)


class CompanyProfileDialog:
    def __init__(
        self, parent: tk.Misc, *, database_path: Path | None = None, api_client: ApiClient | None = None,
    ) -> None:
        self.parent = parent
        self.api_client = api_client
        self.database_path = Path(database_path) if database_path else (
            None if api_client is not None or desktop_api.current() is not None else get_database_path()
        )
        profile = api_client.company_profile() if api_client is not None else load_company_profile(self.database_path)
        self.logo = profile.logo
        self.application_icon = profile.application_icon
        self.saved = False

        self.window = tk.Toplevel(parent)
        self.window.title("Company Profile")
        self.window.transient(parent)
        self.window.resizable(False, True)
        self.body = ScrollableTab(self.window, padding=16)
        self.body.pack(fill=tk.BOTH, expand=True)
        frame = self.body.content
        frame.columnconfigure(1, weight=1)

        ttk.Label(frame, text=_INTRO, wraplength="4.6i", justify=tk.LEFT, style="Hint.TLabel").grid(
            row=0, column=0, columnspan=2, sticky=tk.W, pady=(0, 12)
        )
        self.name_var = tk.StringVar(master=self.window, value=profile.name)
        self.phone_var = tk.StringVar(master=self.window, value=profile.phone)
        self.email_var = tk.StringVar(master=self.window, value=profile.email)
        self.logo_var = tk.StringVar(master=self.window)
        self.report_color_var = tk.StringVar(master=self.window, value=profile.report_color)
        self.label_mode_var = tk.StringVar(master=self.window, value=profile.packing_label_mode)

        ttk.Label(frame, text="Company Name").grid(row=1, column=0, sticky=tk.W, padx=(0, 10), pady=3)
        self.name_entry = ttk.Entry(frame, textvariable=self.name_var, width=44)
        self.name_entry.grid(row=1, column=1, sticky=tk.EW, pady=3)
        ttk.Label(frame, text="Mailing Address").grid(row=2, column=0, sticky=tk.NW, padx=(0, 10), pady=3)
        self.address_text = tk.Text(frame, width=44, height=3, wrap=tk.NONE, font="TkDefaultFont")
        self.address_text.grid(row=2, column=1, sticky=tk.EW, pady=3)
        self.address_text.insert("1.0", profile.address)
        ttk.Label(frame, text="Main Phone").grid(row=3, column=0, sticky=tk.W, padx=(0, 10), pady=3)
        ttk.Entry(frame, textvariable=self.phone_var, width=44).grid(row=3, column=1, sticky=tk.EW, pady=3)
        ttk.Label(frame, text="Email").grid(row=4, column=0, sticky=tk.W, padx=(0, 10), pady=3)
        ttk.Entry(frame, textvariable=self.email_var, width=44).grid(row=4, column=1, sticky=tk.EW, pady=3)

        logo_label = ttk.Label(frame, text="Logo")
        logo_label.grid(row=5, column=0, sticky=tk.W, padx=(0, 10), pady=3)
        logo_row = ttk.Frame(frame)
        logo_row.grid(row=5, column=1, sticky=tk.EW, pady=3)
        self._logo_image: ImageTk.PhotoImage | None = None
        self.logo_preview = ttk.Label(
            logo_row, textvariable=self.logo_var, compound=tk.TOP, anchor=tk.CENTER,
        )
        self.logo_preview.pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(logo_row, text="Clear", command=self.clear_logo).pack(side=tk.RIGHT)
        ttk.Button(logo_row, text="Choose...", command=self.choose_logo).pack(side=tk.RIGHT, padx=(0, 6))
        self.logo_help_menu = tk.Menu(self.window, tearoff=False)
        self.logo_help_menu.add_command(label="Help: Company Logo", command=self.show_logo_help)

        def popup(event: tk.Event) -> None:
            theme_menu(self.logo_help_menu)
            previous_grab = self.window.grab_current()
            try:
                self.logo_help_menu.tk_popup(event.x_root, event.y_root)
            finally:
                self.logo_help_menu.grab_release()
                if previous_grab is not None and previous_grab.winfo_exists():
                    previous_grab.grab_set()

        for widget in (logo_label, logo_row, *logo_row.winfo_children()):
            widget.bind("<Button-3>", popup, add="+")
        self._show_logo_status()

        ttk.Label(frame, text="Company Color").grid(row=6, column=0, sticky=tk.W, pady=3)
        color_row = ttk.Frame(frame)
        color_row.grid(row=6, column=1, sticky=tk.EW, pady=3)
        self.color_preview = tk.Label(
            color_row, text="Sample Report Header", background=profile.report_color,
            foreground=profile.header_text_color, font="TkDefaultFont", padx=8, pady=6,
        )
        self.color_preview.pack(fill=tk.X, pady=(0, 4))
        color_controls = ttk.Frame(color_row)
        color_controls.pack(fill=tk.X)
        ttk.Label(color_controls, textvariable=self.report_color_var).pack(side=tk.LEFT)
        ttk.Button(color_controls, text="Choose...", command=self.choose_report_color).pack(side=tk.RIGHT)
        ttk.Label(frame, text="Accent bars and table headers; inspection status colors stay unchanged.",
                  wraplength="4i", style="Hint.TLabel").grid(row=7, column=1, sticky=tk.W)
        ttk.Label(frame, text="Packing labels").grid(row=8, column=0, sticky=tk.W, pady=3)
        ttk.Combobox(frame, textvariable=self.label_mode_var, values=("Color", "Monochrome"),
                     state="readonly", width=18).grid(row=8, column=1, sticky=tk.W, pady=3)
        ttk.Label(frame, text="Monochrome uses black text and a grayscale logo. Shared by this database.",
                  wraplength="4i", style="Hint.TLabel").grid(row=9, column=1, sticky=tk.W)

        ttk.Label(frame, text="Application icon").grid(row=10, column=0, sticky=tk.NW, pady=(12, 3))
        icon_row = ttk.Frame(frame)
        icon_row.grid(row=10, column=1, sticky=tk.EW, pady=(12, 3))
        self.icon_var = tk.StringVar(self.window)
        self._icon_image: ImageTk.PhotoImage | None = None
        self.icon_preview = ttk.Label(icon_row, textvariable=self.icon_var, compound=tk.TOP)
        self.icon_preview.pack(side=tk.LEFT, padx=(0, 12))
        icon_buttons = ttk.Frame(icon_row)
        icon_buttons.pack(side=tk.LEFT)
        self.use_logo_button = ttk.Button(icon_buttons, text="Use company logo...", command=self.use_logo_for_icon)
        self.use_logo_button.pack(anchor=tk.W, pady=2)
        ttk.Button(icon_buttons, text="Choose image...", command=self.choose_icon).pack(anchor=tk.W, pady=2)
        ttk.Button(icon_buttons, text="Use default", command=self.clear_icon).pack(anchor=tk.W, pady=2)
        ttk.Label(frame, text="PNG/JPEG up to 5 MB. Crop and preview before saving; 256 pixels or larger is best.\n"
                  "Shared by this database. Changes app windows and dialogs, not installed shortcuts or reports.",
                  wraplength="4i", style="Hint.TLabel").grid(row=11, column=1, sticky=tk.W)
        self._show_icon_status()
        buttons = ttk.Frame(self.window, padding=(16, 0, 16, 12))
        buttons.pack(side=tk.BOTTOM, fill=tk.X)
        ttk.Button(buttons, text="Cancel", command=self.window.destroy).pack(side=tk.RIGHT, padx=(6, 0))
        self.save_button = SaveButton(buttons, text="Save", command=self.save)
        self.save_button.pack(side=tk.RIGHT)
        self.window.bind("<Escape>", lambda _event: self.window.destroy())
        self.body.bind_wheel()
        self.window.update_idletasks()
        width = frame.winfo_reqwidth() + 20
        height = min(680, frame.winfo_reqheight() + buttons.winfo_reqheight())
        self.window.geometry(f"{width}x{height}")
        self.window.minsize(width, 400)
        center_window(self.window, parent)
        self.name_entry.focus_set()

    def show(self) -> None:
        self.window.grab_set()
        self.window.wait_window()

    def _show_logo_status(self) -> None:
        self._logo_image = None
        self.logo_preview.configure(image="")
        if self.logo:
            self.logo_var.set(f"{logo_kind(self.logo)} image, {max(1, len(self.logo) // 1024)} KB")
            try:
                self._logo_image = self._preview_image(self.logo)
            except (OSError, ValueError) as error:
                self.logo_var.set("Logo preview unavailable")
                messagebox.showerror("Company Logo", f"Could not preview the saved logo:\n{error}",
                                     parent=self.window)
            else:
                self.logo_preview.configure(image=self._logo_image)
        else:
            self.logo_var.set("No logo")
        if hasattr(self, "use_logo_button"):
            self.use_logo_button.state(["!disabled"] if self.logo else ["disabled"])

    def _show_icon_status(self) -> None:
        self._icon_image = None
        self.icon_preview.configure(image="")
        self.icon_var.set("Custom icon" if self.application_icon else "Default Open ERP icon")
        if self.application_icon:
            with Image.open(BytesIO(self.application_icon)) as image:
                self._icon_image = ImageTk.PhotoImage(image.resize((64, 64), Image.Resampling.LANCZOS),
                                                     master=self.window)
            self.icon_preview.configure(image=self._icon_image)
        self.use_logo_button.state(["!disabled"] if self.logo else ["disabled"])

    def _crop_icon(self, data: bytes) -> bool:
        try:
            result = IconCropDialog(self.window, data).show()
        except (OSError, ValueError) as error:
            messagebox.showerror("Application Icon", str(error), parent=self.window)
            return False
        if result is None:
            return False
        self.application_icon = result
        self._show_icon_status()
        return True

    def use_logo_for_icon(self) -> None:
        if self.logo:
            self._crop_icon(self.logo)
        else:
            messagebox.showinfo("Application Icon", "Choose a company logo first, or use Choose image.",
                                parent=self.window)

    def set_icon_file(self, path: str | Path) -> bool:
        try:
            data = read_logo_file(path)
        except ValueError as error:
            messagebox.showerror("Application Icon", str(error), parent=self.window)
            return False
        return self._crop_icon(data)

    def choose_icon(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.window, title="Choose Application Icon Image",
            filetypes=[("Images", "*.png *.jpg *.jpeg"), ("All files", "*.*")],
        )
        if path:
            self.set_icon_file(path)

    def clear_icon(self) -> None:
        self.application_icon = b""
        self._show_icon_status()

    def _preview_image(self, data: bytes) -> ImageTk.PhotoImage:
        with Image.open(BytesIO(data)) as original:
            image = original.convert("RGBA")
            image.thumbnail((220, 90), Image.Resampling.LANCZOS)
            background = Image.new("RGBA", (220, 90), "white")
            background.alpha_composite(image, ((220 - image.width) // 2, (90 - image.height) // 2))
            return ImageTk.PhotoImage(background.convert("RGB"), master=self.window)

    def set_logo_file(self, path: str | Path) -> bool:
        try:
            data = read_logo_file(path)
            self._preview_image(data)
        except (OSError, ValueError) as error:
            messagebox.showerror("Company Logo", str(error), parent=self.window)
            return False
        self.logo = data
        self._show_logo_status()
        return True

    def choose_logo(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.window,
            title="Choose Company Logo",
            filetypes=[("Images", "*.png *.jpg *.jpeg"), ("All files", "*.*")],
        )
        if path:
            self.set_logo_file(path)

    def clear_logo(self) -> None:
        self.logo = b""
        self._show_logo_status()

    def show_logo_help(self) -> None:
        show_user_guide(self.window, "COMPANY LOGO: CHOOSING AN IMAGE")

    def choose_report_color(self) -> None:
        _rgb, color = colorchooser.askcolor(
            color=self.report_color_var.get(), title="Company Color", parent=self.window,
        )
        if color:
            self.report_color_var.set(color.upper())
            self.color_preview.configure(
                background=color, foreground=CompanyProfile(report_color=color).header_text_color,
            )

    def profile(self) -> CompanyProfile:
        return CompanyProfile(
            name=self.name_var.get(),
            address=self.address_text.get("1.0", tk.END),
            phone=self.phone_var.get(),
            email=self.email_var.get(),
            logo=self.logo,
            report_color=self.report_color_var.get(),
            packing_label_mode=self.label_mode_var.get(),
            application_icon=self.application_icon,
        )

    def save(self) -> bool:
        try:
            if self.api_client is not None:
                self.api_client.save_company_profile(self.profile())
            else:
                save_company_profile(self.profile(), self.database_path)
        except (DatabaseError, OSError, ValueError, RuntimeError) as error:
            messagebox.showerror("Company Profile", f"Could not save the company profile:\n{error}", parent=self.window)
            return False
        self.saved = True
        if self.api_client is None and not set_window_icon(self.parent._root(), self.application_icon):
            messagebox.showwarning("Company Profile", "The profile was saved, but its window icon could not be applied. "
                                   "Check the application log and try reopening Open ERP.", parent=self.window)
        self.window.destroy()
        return True
