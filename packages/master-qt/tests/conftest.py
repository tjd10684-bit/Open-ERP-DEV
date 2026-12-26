"""Safety net shared by the Qt client tests."""

import os
from copy import deepcopy

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QFileDialog, QInputDialog, QMessageBox  # noqa: E402

from master_qt import opened_files  # noqa: E402
from master_qt.app_settings import SETTINGS_FILE_ENV  # noqa: E402
from master_qt.widgets import forget_customer_filters  # noqa: E402

# The cautious answer for each pop-up, as if the user pressed Escape.
UNANSWERED = {
    (QMessageBox, "information"): QMessageBox.StandardButton.Ok,
    (QMessageBox, "warning"): QMessageBox.StandardButton.Ok,
    (QMessageBox, "critical"): QMessageBox.StandardButton.Ok,
    (QMessageBox, "question"): QMessageBox.StandardButton.No,
    (QMessageBox, "about"): None,
    (QInputDialog, "getText"): ("", False),
    (QInputDialog, "getMultiLineText"): ("", False),
    (QInputDialog, "getItem"): ("", False),
    (QInputDialog, "getInt"): (0, False),
    (QInputDialog, "getDouble"): (0.0, False),
    (QFileDialog, "getOpenFileName"): ("", ""),
    (QFileDialog, "getOpenFileNames"): ([], ""),
    (QFileDialog, "getSaveFileName"): ("", ""),
    (QFileDialog, "getExistingDirectory"): "",
}


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "real_dialogs: let real Qt pop-ups appear; the test must close them itself",
    )


@pytest.fixture(autouse=True)
def choosers_start_on_all_customers():
    """Choosers remember the last customer for the whole program, so each test starts from none."""
    forget_customer_filters()
    yield
    forget_customer_filters()


@pytest.fixture(autouse=True)
def private_preferences(tmp_path, monkeypatch):
    """Keep remembered layouts in a throwaway file instead of this computer's real Qt client preferences."""
    monkeypatch.setenv(SETTINGS_FILE_ENV, str(tmp_path / "qt-preferences.ini"))


@pytest.fixture(autouse=True)
def private_opened_files(tmp_path, monkeypatch):
    """Opened copies go to a throwaway folder, and each test starts without the program's tracker."""
    monkeypatch.setenv(opened_files.OPENED_FILES_ENV, str(tmp_path / "opened-files"))
    monkeypatch.setattr(opened_files, "_tracker", None)
    yield
    if opened_files._tracker is not None:
        # The tracker outlives the test as a Qt object; with no copies it never offers anything again.
        opened_files._tracker.copies.clear()


@pytest.fixture(autouse=True)
def unanswered_dialogs(request, monkeypatch):
    """Fail, instead of hanging, when a test meets a pop-up it did not answer.

    Tests run offscreen where nobody can click, so a real pop-up would wait forever. Each one is
    recorded with its title and text and given the cautious answer. Tests that expect a pop-up
    patch it with their own answer, which replaces this one, or use the ``real_dialogs`` marker.
    """
    seen = []
    if request.node.get_closest_marker("real_dialogs"):
        yield seen
        return

    def stand_in(dialog, name, answer):
        def respond(*args, **kwargs):
            words = [*args[1:3], kwargs.get("title"), kwargs.get("text"), kwargs.get("caption"), kwargs.get("label")]
            seen.append(f"{dialog.__name__}.{name}: " + " - ".join(word for word in words if isinstance(word, str)))
            return deepcopy(answer)

        return staticmethod(respond)

    for (dialog, name), answer in UNANSWERED.items():
        monkeypatch.setattr(dialog, name, stand_in(dialog, name, answer))

    def choose(parent, title, text, choices, *, escape):
        seen.append(f"choose_button: {title} - {text}")
        return escape

    monkeypatch.setattr(opened_files, "choose_button", choose)
    yield seen
    if seen:
        pytest.fail("The test met pop-ups it did not answer:\n" + "\n".join(seen), pytrace=False)
