"""Shop-wide margin color limits: the rule, the saved setting and the administrator dialog."""

from decimal import Decimal
import tkinter as tk

import pytest

from qms_common import database
from qms_common.database import create_database_file, open_connection
from quote_builder import margin_settings
from quote_builder.margin import DEFAULT_LIMITS, MarginLimits, load_margin_limits, margin_band, save_margin_limits


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return path


def test_custom_limits_move_the_bands_and_the_key():
    limits = MarginLimits(Decimal("0.2"), Decimal("0.425"))
    assert [margin_band(Decimal(value), limits) for value in ("0.19999", "0.2", "0.425", "0.42501")] == [
        "Red", "Yellow", "Yellow", "Green"]
    assert margin_band(Decimal("0.2")) == "Red" and margin_band(None, limits) == "Unavailable"
    assert limits.key == (("Red", "< 20%"), ("Yellow", "20-42.5%"), ("Green", "> 42.5%"))
    assert DEFAULT_LIMITS.key == (("Red", "< 25%"), ("Yellow", "25-50%"), ("Green", "> 50%"))
    for red, green, problem in (
        ("-0.01", "0.5", "less than 0%"), ("0.5", "0.5", "higher than Red"), ("0.6", "0.5", "higher than Red"),
        ("0.2", "1.01", "more than 100%"), ("0.2", "NaN", "numbers"), ("0.12345", "0.5", "two decimal"),
    ):
        with pytest.raises(ValueError, match=problem):
            MarginLimits(Decimal(red), Decimal(green)).validate()


def test_limits_are_one_shop_wide_setting_and_bad_values_use_the_defaults(selected_database, tmp_path, caplog):
    assert load_margin_limits() == DEFAULT_LIMITS
    assert not caplog.records
    save_margin_limits(MarginLimits(Decimal("0.2000"), Decimal("0.4")))
    assert load_margin_limits() == MarginLimits(Decimal("0.2"), Decimal("0.4"))
    with open_connection() as connection:
        stored = dict(connection.execute(
            "SELECT key, value FROM suite_metadata WHERE key LIKE 'margin_%'").fetchall())
    assert stored == {"margin_red_below": "0.2", "margin_green_above": "0.4"}
    with pytest.raises(ValueError):
        save_margin_limits(MarginLimits(Decimal("0.5"), Decimal("0.4")))
    assert load_margin_limits() == MarginLimits(Decimal("0.2"), Decimal("0.4"))  # nothing was saved
    for red in ("lots", "0.6"):  # unreadable, or no longer below Green: never a half-applied pair
        caplog.clear()
        with open_connection() as connection:
            connection.execute("UPDATE suite_metadata SET value = ? WHERE key = 'margin_red_below'", (red,))
        assert load_margin_limits() == DEFAULT_LIMITS
        assert "Invalid or incomplete margin limits" in caplog.text
    caplog.clear()
    assert load_margin_limits(tmp_path / "missing.sqlite3") == DEFAULT_LIMITS
    assert "Could not read margin limits" in caplog.text


def test_admin_dialog_previews_validates_saves_and_updates_open_screens(selected_database, monkeypatch):
    monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self, *args: None)
    monkeypatch.setattr(tk.Toplevel, "grab_set", lambda self: None)
    monkeypatch.setattr(margin_settings, "center_window", lambda *args, **kwargs: None)
    errors = []
    monkeypatch.setattr(margin_settings.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))
    root = tk.Tk()
    root.withdraw()
    try:
        heard = []
        listener = tk.Frame(root)
        margin_settings.add_margin_limits_listener(listener, lambda: heard.append(load_margin_limits()))
        gone = tk.Frame(root)
        margin_settings.add_margin_limits_listener(gone, lambda: heard.append("destroyed screen"))
        gone.destroy()
        dialog = margin_settings.MarginLimitsDialog(root)
        chips = lambda: [chip.cget("text") for chip in dialog.chips]
        assert (dialog.red_var.get(), dialog.green_var.get()) == ("25", "50")
        assert chips() == ["< 25%", "25-50%", "> 50%"]
        dialog.red_var.set("22.5")
        assert chips() == ["< 22.5%", "22.5-50%", "> 50%"] and dialog.problem.cget("text") == ""
        dialog.green_var.set("20")
        assert "higher than Red" in dialog.problem.cget("text")
        assert chips() == ["< 22.5%", "22.5-50%", "> 50%"]  # the last valid preview stays
        dialog._save()
        assert errors and not dialog.saved and load_margin_limits() == DEFAULT_LIMITS and heard == []
        dialog.green_var.set("45%")
        dialog._save()
        assert dialog.saved and not dialog.dialog.winfo_exists()
        assert load_margin_limits() == MarginLimits(Decimal("0.225"), Decimal("0.45"))
        assert heard == [MarginLimits(Decimal("0.225"), Decimal("0.45"))]
        dialog = margin_settings.MarginLimitsDialog(root)
        assert (dialog.red_var.get(), dialog.green_var.get()) == ("22.5", "45")
        dialog._defaults()
        assert (dialog.red_var.get(), dialog.green_var.get()) == ("25", "50")
        dialog.dialog.destroy()
    finally:
        root.destroy()
