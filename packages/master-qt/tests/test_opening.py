import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QMessageBox

from master_qt import opening


def test_open_local_or_alert_reports_a_refused_folder(monkeypatch, tmp_path):
    shown = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: shown.append(args[1:]))
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: False)

    assert opening.open_local_or_alert(None, "Part Documents", tmp_path, "the part folder") is False
    assert shown == [("Part Documents", f"Could not open the part folder:\n{tmp_path}")]

    shown.clear()
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: True)
    assert opening.open_local_or_alert(None, "Part Documents", tmp_path) is True
    assert shown == []


def test_open_document_shows_the_os_error_instead_of_raising(monkeypatch, tmp_path):
    shown = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: shown.append(args[1:]))

    def missing(path):
        raise FileNotFoundError("no such file")

    monkeypatch.setattr(opening, "open_file", missing)
    assert opening.open_document(None, "Inspection PDF", tmp_path / "plan.pdf", "the inspection PDF") is False
    assert shown == [("Inspection PDF", "Could not open the inspection PDF:\nno such file")]

    monkeypatch.setattr(opening, "open_file", lambda path: None)
    assert opening.open_document(None, "Inspection PDF", tmp_path / "plan.pdf") is True
