import tkinter as tk
from tkinter import ttk

import pytest

from qms_common import save_shortcut
from qms_common.save_shortcut import SaveButton


@pytest.fixture
def root():
    window = tk.Tk()
    yield window
    window.destroy()


def press(widget, *, release=True, keysym="s", state=4):
    widget.focus_force()
    widget.update()
    widget.event_generate("<KeyPress>", keysym=keysym, state=state)
    if release:
        widget.event_generate("<KeyRelease>", keysym=keysym, state=state)


@pytest.mark.parametrize("control,keysym,state", [(ttk.Entry, "s", 4), (tk.Text, "S", 6)])
def test_saves_current_editor_from_text_controls_and_does_not_repeat(root, control, keysym, state):
    calls = []
    entry = control(root)
    entry.pack()
    SaveButton(root, text="Save", command=lambda: calls.append(entry.get() if control is ttk.Entry
                                                             else entry.get("1.0", "end-1c"))).pack()
    entry.insert(0 if control is ttk.Entry else "1.0", "Typed edit")
    press(entry, release=False, keysym=keysym, state=state)
    press(entry, release=False, keysym=keysym, state=state)
    assert calls == ["Typed edit"]
    entry.event_generate("<KeyRelease-s>")
    press(entry, keysym=keysym, state=state)
    assert calls == ["Typed edit", "Typed edit"]
    press(entry, keysym="S", state=5)
    assert len(calls) == 2


def test_hidden_tabs_and_other_windows_are_not_save_fallbacks(root):
    calls = []
    notebook = ttk.Notebook(root)
    notebook.pack()
    editor = ttk.Frame(notebook)
    report = ttk.Frame(notebook)
    notebook.add(editor, text="Editor")
    notebook.add(report, text="Report")
    SaveButton(editor, text="Save", command=lambda: calls.append("editor")).pack()
    other = tk.Toplevel(root)
    SaveButton(other, text="Save", command=lambda: calls.append("other")).pack()
    notebook.select(report)
    press(report)
    assert calls == []
    notebook.select(editor)
    press(editor)
    assert calls == ["editor"]
    editor.destroy()
    press(report)
    assert calls == ["editor"]
    press(other)
    assert calls == ["editor", "other"]


@pytest.mark.parametrize("modal", [False, True])
def test_dialog_saves_only_itself_and_held_key_cannot_save_parent_after_close(root, modal):
    calls = []
    SaveButton(root, text="Save", command=lambda: calls.append("parent")).pack()
    dialog = tk.Toplevel(root)
    field = ttk.Entry(dialog)
    field.pack()
    if modal:
        dialog.grab_set()
        press(root)
        assert calls == []
    press(field)
    assert calls == []

    def save():
        calls.append("dialog")
        dialog.destroy()

    SaveButton(dialog, text="Save", command=save).pack()
    press(field, release=False)
    assert calls == ["dialog"]
    press(root, release=False)
    assert calls == ["dialog"]
    root.event_generate("<KeyRelease-s>")
    press(root)
    assert calls == ["dialog", "parent"]


def test_nearest_editor_respects_disabled_save_and_ambiguous_focus(root, monkeypatch):
    calls, messages = [], []
    monkeypatch.setattr(save_shortcut.messagebox, "showinfo", lambda *a, **k: messages.append(a))
    for name in ("left", "right"):
        panel = ttk.Frame(root)
        panel.pack(side="left")
        entry = ttk.Entry(panel)
        entry.pack()
        button = SaveButton(panel, text="Save", command=lambda name=name: calls.append(name))
        button.pack()
    button.state(["disabled"])
    press(entry)
    assert calls == []
    button.state(["!disabled"])
    press(entry)
    assert calls == ["right"]
    press(root)
    assert len(messages) == 1
    assert "more than one editor" in messages[0][1]
    assert calls == ["right"]
    panel.destroy()
    press(root)
    assert calls == ["right", "left"]


def test_save_is_not_reentrant_and_callback_errors_do_not_disable_future_saves(root):
    calls, errors = [], []
    root.report_callback_exception = lambda *args: errors.append(args)
    entry = ttk.Entry(root)
    entry.pack()

    def save():
        calls.append("save")
        if len(calls) == 1:
            entry.event_generate("<KeyRelease-s>")
            entry.event_generate("<Control-s>")
        raise ValueError("Save failed")

    button = SaveButton(root, text="Save", command=save)
    button.pack()
    press(entry)
    assert calls == ["save"]
    assert len(errors) == 1 and str(errors[0][1]) == "Save failed"
    button.configure(command=lambda: calls.append("retry"))
    press(entry)
    assert calls == ["save", "retry"]


def test_native_combobox_popup_does_not_trigger_save_behind_it(root):
    calls = []
    combo = ttk.Combobox(root, values=("A", "B"), state="readonly")
    combo.pack()
    SaveButton(root, text="Save", command=lambda: calls.append("save")).pack()
    combo.focus_force()
    root.update()
    combo.tk.call("ttk::combobox::Post", str(combo))
    root.update()
    popup_focus = combo.tk.call("focus")
    combo.tk.call("event", "generate", popup_focus, "<Control-s>")
    assert calls == []
    combo.tk.call("ttk::combobox::Unpost", str(combo))
    press(combo)
    assert calls == ["save"]
