import tkinter as tk
from tkinter import messagebox

import pytest

from qms_common.unsaved_changes import confirm_unsaved_changes


@pytest.fixture
def parent():
    root = tk.Tk()
    root.withdraw()
    yield root
    root.destroy()


def ask(parent, monkeypatch, answer, *, saves=True):
    shown, calls = [], []
    state = {"saved": False}
    monkeypatch.setattr(messagebox, "askyesnocancel", lambda *args, **kwargs: shown.append(args) or answer)

    def save():
        calls.append("save")
        state["saved"] = saves

    result = confirm_unsaved_changes(parent, "New Part Build", "part build", save, lambda: state["saved"])
    return result, calls, shown


def test_yes_saves_then_continues(parent, monkeypatch):
    result, calls, shown = ask(parent, monkeypatch, True)
    assert result is True and calls == ["save"]
    assert shown[0][0] == "New Part Build" and "this part build" in shown[0][1]


def test_yes_stays_when_the_save_did_not_go_through(parent, monkeypatch):
    result, calls, _ = ask(parent, monkeypatch, True, saves=False)
    assert result is False and calls == ["save"]


def test_no_continues_without_saving(parent, monkeypatch):
    result, calls, _ = ask(parent, monkeypatch, False)
    assert result is True and calls == []


def test_cancel_goes_back_without_saving(parent, monkeypatch):
    result, calls, _ = ask(parent, monkeypatch, None)
    assert result is False and calls == []
