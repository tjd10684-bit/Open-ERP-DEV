import tkinter as tk
from tkinter import ttk
from PIL import Image, ImageTk

from qms_common.company_profile import load_company_profile
from qms_common.database import create_database_file

from master_front_end import company_profile_dialog
from master_front_end.company_profile_dialog import CompanyProfileDialog


def test_dialog_edits_and_saves_profile(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "suite.sqlite3")
    logo = tmp_path / "logo.jpg"
    Image.new("RGB", (500, 200), "red").save(logo)
    bad = tmp_path / "logo.gif"
    bad.write_bytes(b"GIF89a")
    errors = []
    monkeypatch.setattr(company_profile_dialog.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))
    root = tk.Tk()
    try:
        dialog = CompanyProfileDialog(root, database_path=path)
        assert dialog.logo_var.get() == "No logo"
        dialog.name_var.set("Acme Machine")
        dialog.address_text.insert("1.0", "1 Main St\nSpringfield")
        assert dialog.set_logo_file(logo)
        assert dialog.logo_var.get().startswith("JPEG image, ")
        assert dialog._logo_image.width() == 220
        assert dialog._logo_image.height() == 90
        assert dialog.logo_preview.cget("image")
        assert not dialog.set_logo_file(bad)
        assert len(errors) == 1
        assert dialog.save()
        assert dialog.saved

        profile = load_company_profile(path)
        assert profile.letterhead_lines == ["Acme Machine", "1 Main St", "Springfield"]
        assert profile.logo == logo.read_bytes()

        reopened = CompanyProfileDialog(root, database_path=path)
        assert reopened.logo_preview.cget("image")
        assert reopened.name_var.get() == "Acme Machine"
        reopened.clear_logo()
        assert reopened.logo_var.get() == "No logo"
        assert not reopened.logo_preview.cget("image")
        reopened.save()
        assert load_company_profile(path).logo == b""
    finally:
        root.destroy()


def test_transparent_logo_preview_and_cancel_leave_profile_unchanged(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "suite.sqlite3")
    logo = tmp_path / "transparent.png"
    Image.new("RGBA", (100, 200), (255, 0, 0, 0)).save(logo)
    broken = tmp_path / "broken.jpg"
    broken.write_bytes(b"\xff\xd8\xff" + b"\x00" * 100)
    errors = []
    monkeypatch.setattr(company_profile_dialog.messagebox, "showerror",
                        lambda *args, **kwargs: errors.append(args))
    root = tk.Tk()
    try:
        dialog = CompanyProfileDialog(root, database_path=path)
        assert dialog.set_logo_file(logo)
        preview = dialog._logo_image
        assert ImageTk.getimage(preview).getpixel((110, 45))[:3] == (255, 255, 255)
        assert not dialog.set_logo_file(broken)
        assert errors
        assert dialog.logo == logo.read_bytes()
        assert dialog._logo_image is preview
        assert dialog.logo_preview.bind("<Button-3>")
        dialog.window.destroy()
        assert load_company_profile(path).logo == b""
    finally:
        root.destroy()


def test_logo_help_is_readonly_and_does_not_change_profile(tmp_path):
    path = create_database_file(tmp_path / "suite.sqlite3")
    root = tk.Tk()
    try:
        dialog = CompanyProfileDialog(root, database_path=path)
        dialog.name_var.set("Unsaved company")
        before = dialog.profile()
        assert dialog.logo_help_menu.entrycget(0, "label") == "Help: Company Logo"
        dialog.logo_help_menu.invoke(0)
        root.update()
        help_window = next(child for child in dialog.window.winfo_children()
                           if isinstance(child, tk.Toplevel))
        frame = next(child for child in help_window.winfo_children() if isinstance(child, ttk.Frame))
        text = next(child for child in frame.winfo_children() if isinstance(child, tk.Text))
        content = text.get("1.0", tk.END)
        for phrase in ("file path", "Existing PDFs and PNGs do not change", "fixed logo area",
                       "transparent", "300 pixels", "black and red", "Other reports do not"):
            assert phrase in content
        assert text.cget("state") == tk.DISABLED
        assert float(text.yview()[0]) > 0
        help_window.destroy()
        assert dialog.profile() == before
        assert not dialog.saved
        assert load_company_profile(path).name == ""
    finally:
        root.destroy()


def test_company_print_settings_choose_cancel_save_and_reopen(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "suite.sqlite3")
    root = tk.Tk()
    try:
        dialog = CompanyProfileDialog(root, database_path=path)
        assert dialog.report_color_var.get() == "#D71920"
        assert dialog.label_mode_var.get() == "Color"
        assert dialog.color_preview.cget("background") == "#D71920"
        assert dialog.color_preview.cget("foreground") == "#FFFFFF"
        monkeypatch.setattr(company_profile_dialog.colorchooser, "askcolor",
                            lambda **kw: ((18, 171, 239), "#12abef"))
        dialog.choose_report_color()
        assert dialog.report_color_var.get() == "#12ABEF"
        assert dialog.color_preview.cget("background") == "#12abef"
        assert dialog.color_preview.cget("foreground") == "#000000"
        monkeypatch.setattr(company_profile_dialog.colorchooser, "askcolor",
                            lambda **kw: (None, None))
        dialog.choose_report_color()
        assert dialog.report_color_var.get() == "#12ABEF"
        assert dialog.color_preview.cget("background") == "#12abef"
        dialog.label_mode_var.set("Monochrome")
        assert load_company_profile(path).report_color == "#D71920"
        assert dialog.save()
        reopened = CompanyProfileDialog(root, database_path=path)
        assert reopened.report_color_var.get() == "#12ABEF"
        assert reopened.label_mode_var.get() == "Monochrome"
        assert reopened.color_preview.cget("background") == "#12ABEF"
        assert reopened.color_preview.cget("foreground") == "#000000"
        root.update()
        preview = reopened.color_preview
        logo = reopened.logo_preview
        assert preview.winfo_rooty() >= logo.winfo_rooty() + logo.winfo_height()
        assert preview.winfo_width() >= 220
        monkeypatch.setattr(company_profile_dialog.colorchooser, "askcolor",
                            lambda **kw: ((0, 0, 0), "#000000"))
        reopened.choose_report_color()
        assert reopened.color_preview.cget("foreground") == "#FFFFFF"
        reopened.report_color_var.set("#000000")
        reopened.label_mode_var.set("Color")
        reopened.window.destroy()
        assert load_company_profile(path).report_color == "#12ABEF"
        assert load_company_profile(path).packing_label_mode == "Monochrome"
    finally:
        root.destroy()
