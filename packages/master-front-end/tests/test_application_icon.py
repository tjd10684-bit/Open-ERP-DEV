import sys
import tkinter as tk
from io import BytesIO

import pytest
from PIL import Image, ImageTk

from master_front_end import application_icon
from master_front_end.icon_crop_dialog import IconCropDialog, crop_application_icon, load_icon_source
from master_front_end.shell import MasterShell
from qms_common import database
from qms_common.company_profile import CompanyProfile, save_company_profile


def png(size=(256, 256), color=(0, 255, 0, 255)):
    output = BytesIO()
    Image.new("RGBA", size, color).save(output, format="PNG")
    return output.getvalue()


@pytest.fixture
def root():
    window = tk.Tk()
    window.withdraw()
    yield window
    window.destroy()


def test_crop_keeps_the_chosen_region_alpha_and_original_image():
    image = Image.new("RGBA", (600, 300), (0, 0, 255, 0))
    image.paste((255, 0, 0, 128), (300, 0, 600, 300))
    image.info["exif"] = b"original metadata"
    icon = crop_application_icon(image, (300, 0, 600, 300))
    with Image.open(BytesIO(icon)) as result:
        assert result.format == "PNG" and result.size == (256, 256)
        assert result.getpixel((128, 128)) == (255, 0, 0, 128)
        assert "exif" not in result.info
    assert image.size == (600, 300) and image.getpixel((0, 0)) == (0, 0, 255, 0)
    assert image.info["exif"] == b"original metadata"
    with pytest.raises(ValueError, match="square crop"):
        crop_application_icon(image, (0, 0, 400, 300))
    with pytest.raises(ValueError, match="inside"):
        crop_application_icon(image, (-1, 0, 299, 300))


def test_source_loader_honors_jpeg_orientation_and_rejects_bad_or_huge_images(monkeypatch):
    from master_front_end import icon_crop_dialog

    image = Image.new("RGB", (300, 100), "red")
    exif = Image.Exif()
    exif[274] = 6
    output = BytesIO()
    image.save(output, format="JPEG", exif=exif)
    source = load_icon_source(output.getvalue())
    assert source.size == (100, 300) and source.mode == "RGBA"
    with pytest.raises(ValueError, match="PNG or JPEG"):
        load_icon_source(b"GIF89a")
    with pytest.raises(ValueError, match="Could not read"):
        load_icon_source(b"\x89PNG\r\n\x1a\nbroken")
    monkeypatch.setattr(icon_crop_dialog, "MAX_SOURCE_PIXELS", 100)
    with pytest.raises(ValueError, match="too large"):
        load_icon_source(png((11, 10)))


@pytest.mark.parametrize("size", [(600, 300), (300, 600)])
def test_crop_dialog_mouse_drag_size_preview_and_use(root, size):
    root.attributes("-alpha", 0)
    root.deiconify()
    dialog = IconCropDialog(root, png(size))
    dialog.window.attributes("-alpha", 0)
    root.update()
    dialog.crop_percent.set(50)
    dialog._draw_crop()
    left, top, right, bottom = dialog.crop_box()
    assert right - left == bottom - top == 150
    x = round(dialog.offset[0] + dialog.center[0] * dialog.scale)
    y = round(dialog.offset[1] + dialog.center[1] * dialog.scale)
    dialog.canvas.event_generate("<Button-1>", x=x, y=y)
    dialog.canvas.event_generate("<B1-Motion>", x=0, y=0)
    root.update()
    assert dialog.crop_box() == (0, 0, 150, 150)
    assert [image.width() for image in dialog._preview_images] == [16, 32, 64]
    assert "Small crop" in dialog.notice.get()
    dialog._use_crop()
    with Image.open(BytesIO(dialog.result)) as result:
        assert result.size == (256, 256)
        assert result.getpixel((0, 0)) == (0, 255, 0, 255)


def test_cancel_restores_the_parent_dialog_grab(root):
    parent = tk.Toplevel(root)
    parent.grab_set()
    dialog = IconCropDialog(parent, png())
    dialog.window.after(10, dialog.window.destroy)
    assert dialog.show() is None
    assert parent.grab_current() is parent
    parent.destroy()


def test_shell_loads_company_icon_and_default_restore_updates_existing_dialogs(root, tmp_path, monkeypatch):
    path = database.create_database_file(tmp_path / "company.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    save_company_profile(CompanyProfile(application_icon=png()), path)
    MasterShell(root)
    images = getattr(root, "_open_erp_icon_images")
    assert [image.width() for image in images] == list(application_icon.ICON_SIZES)
    assert ImageTk.getimage(images[0]).getpixel((8, 8)) == (0, 255, 0, 255)
    dialog = tk.Toplevel(root)
    seen = []
    real_iconphoto = dialog.iconphoto

    def apply(default, *photos):
        seen.append((default, photos))
        return real_iconphoto(default, *photos)

    monkeypatch.setattr(dialog, "iconphoto", apply)
    save_company_profile(CompanyProfile(), path)
    application_icon.apply_company_icon(root)
    assert len(seen) == 1 and seen[0][0] is False
    assert seen[0][1] == tuple(getattr(root, "_open_erp_icon_images"))
    assert ImageTk.getimage(getattr(root, "_open_erp_icon_images")[0]).tobytes() != ImageTk.getimage(images[0]).tobytes()
    dialog.destroy()


def test_failed_icon_application_is_reported(root, caplog):
    assert not application_icon.set_window_icon(root, b"broken")
    assert "Could not apply the application window icon" in caplog.text


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows icon inheritance")
def test_windows_native_icon_changes_for_existing_and_new_dialogs():
    import subprocess

    # Tk's Windows class icons persist across interpreters; the app uses one interpreter.
    code = """
import runpy
import sys
import tkinter as tk
checks = runpy.run_path(sys.argv[1])
root = tk.Tk()
root.withdraw()
try:
    checks["_check_native_icons"](root)
finally:
    root.destroy()
"""
    result = subprocess.run([sys.executable, "-c", code, __file__], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def _check_native_icons(root):
    import ctypes
    from ctypes import wintypes

    class IconInfo(ctypes.Structure):
        _fields_ = [("icon", wintypes.BOOL), ("x", wintypes.DWORD), ("y", wintypes.DWORD),
                    ("mask", wintypes.HBITMAP), ("color", wintypes.HBITMAP)]

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    user32.GetAncestor.argtypes, user32.GetAncestor.restype = [wintypes.HWND, wintypes.UINT], wintypes.HWND
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = ctypes.c_ssize_t
    user32.GetClassLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetClassLongPtrW.restype = ctypes.c_size_t
    user32.GetIconInfo.argtypes = [wintypes.HICON, ctypes.POINTER(IconInfo)]
    user32.GetIconInfo.restype = wintypes.BOOL
    gdi32.CreateCompatibleDC.argtypes, gdi32.CreateCompatibleDC.restype = [wintypes.HDC], wintypes.HDC
    gdi32.SelectObject.argtypes, gdi32.SelectObject.restype = [wintypes.HDC, wintypes.HANDLE], wintypes.HANDLE
    gdi32.GetPixel.argtypes, gdi32.GetPixel.restype = [wintypes.HDC, ctypes.c_int, ctypes.c_int], wintypes.DWORD
    gdi32.DeleteObject.argtypes, gdi32.DeleteDC.argtypes = [wintypes.HANDLE], [wintypes.HDC]

    def icon_color(window):
        window.update_idletasks()
        handle = user32.GetAncestor(window.winfo_id(), 2)
        # A default Tk icon lives on the window class; per-dialog icons use WM_GETICON.
        icon = user32.SendMessageW(handle, 0x7F, 0, 0) or user32.GetClassLongPtrW(handle, -34)
        info = IconInfo()
        assert icon and user32.GetIconInfo(icon, ctypes.byref(info))
        dc = gdi32.CreateCompatibleDC(None)
        assert dc
        previous = gdi32.SelectObject(dc, info.color)
        try:
            return gdi32.GetPixel(dc, 8, 8)
        finally:
            gdi32.SelectObject(dc, previous)
            gdi32.DeleteDC(dc)
            gdi32.DeleteObject(info.color)
            gdi32.DeleteObject(info.mask)

    root.attributes("-alpha", 0)
    assert application_icon.set_window_icon(root)
    default_pixels = ImageTk.getimage(getattr(root, "_open_erp_icon_images")[-1]).tobytes()
    existing = tk.Toplevel(root)
    existing.attributes("-alpha", 0)
    assert application_icon.set_window_icon(root, png())
    root.deiconify()
    later = tk.Toplevel(root)
    later.attributes("-alpha", 0)
    assert icon_color(root) == icon_color(existing) == icon_color(later) == 0x00FF00
    assert application_icon.set_window_icon(root, png(color=(255, 0, 0, 255)))
    assert icon_color(root) == icon_color(existing) == icon_color(later) == 0x0000FF
    assert application_icon.set_window_icon(root)
    last = tk.Toplevel(root)
    last.attributes("-alpha", 0)
    restored = tuple(icon_color(window) for window in (root, existing, later, last))
    assert len(set(restored)) == 1 and restored[0] not in (0x0000FF, 0x00FF00), restored
    assert ImageTk.getimage(getattr(root, "_open_erp_icon_images")[-1]).tobytes() == default_pixels
