import tkinter as tk

import pytest

from qms_common import database_picker
from qms_common.database import DatabaseRegistry, create_database_file

from master_front_end import example_data, example_setup


@pytest.fixture
def fake_builder(monkeypatch):
    built = []

    def build(path, today=None):
        built.append(path)
        return create_database_file(path)

    monkeypatch.setattr(example_data, "build_example_database", build)
    return built


def test_first_run_creates_and_selects_example(tmp_path, monkeypatch, fake_builder):
    target = tmp_path / "Documents" / "Open ERP Example" / "Example.sqlite3"
    monkeypatch.setattr(example_setup, "example_database_path", lambda: target)
    registry = DatabaseRegistry(tmp_path / "databases.json")

    assert example_setup.register_example_on_first_run(registry) == target
    assert target.is_file()
    assert not list(target.parent.glob("*.building*"))
    assert registry.load() == {"default": str(target.resolve()), "databases": [str(target.resolve())]}
    assert example_setup.register_example_on_first_run(registry) is None
    assert len(fake_builder) == 1


def test_first_run_leaves_existing_database_lists_alone(tmp_path, fake_builder):
    registry = DatabaseRegistry(tmp_path / "databases.json")
    live = create_database_file(tmp_path / "live.sqlite3")
    registry.remember(live)
    assert example_setup.register_example_on_first_run(registry) is None
    assert fake_builder == []
    assert registry.load()["default"] == str(live.resolve())


def test_first_run_failure_does_not_block_startup(tmp_path, monkeypatch):
    def broken(path, today=None):
        raise ValueError("bad example")

    monkeypatch.setattr(example_data, "build_example_database", broken)
    monkeypatch.setattr(example_setup, "example_database_path", lambda: tmp_path / "ex" / "Example.sqlite3")
    registry = DatabaseRegistry(tmp_path / "databases.json")
    assert example_setup.register_example_on_first_run(registry) is None
    assert registry.load()["databases"] == []


def test_create_keeps_existing_copy_unless_replaced(tmp_path, fake_builder):
    target = tmp_path / "Example.sqlite3"
    example_setup.create_example_database(target)
    stamp = target.stat().st_mtime_ns
    example_setup.create_example_database(target)
    assert len(fake_builder) == 1 and target.stat().st_mtime_ns == stamp
    example_setup.create_example_database(target, replace=True)
    assert len(fake_builder) == 2


def test_picker_example_button_opens_or_resets(tmp_path, monkeypatch, fake_builder):
    target = tmp_path / "Example.sqlite3"
    monkeypatch.setattr(database_picker, "configure_database", lambda path: path)
    answers = iter([True, False, None])
    monkeypatch.setattr(database_picker.messagebox, "askyesnocancel", lambda *args, **kwargs: next(answers))
    root = tk.Tk()
    root.withdraw()
    try:
        def make(replace):
            return example_setup.create_example_database(target, replace=replace)

        registry = DatabaseRegistry(tmp_path / "databases.json")
        picker = database_picker.DatabasePicker(root, registry, example_path=target, create_example=make)
        picker.open_example()  # no copy yet: builds without asking
        assert picker.selected_path == target.resolve() and len(fake_builder) == 1

        picker = database_picker.DatabasePicker(root, registry, example_path=target, create_example=make)
        picker.open_example()  # Yes: open the existing copy
        assert picker.selected_path == target.resolve() and len(fake_builder) == 1

        picker = database_picker.DatabasePicker(root, registry, example_path=target, create_example=make)
        picker.open_example()  # No: replace with a fresh copy
        assert picker.selected_path == target.resolve() and len(fake_builder) == 2

        picker = database_picker.DatabasePicker(root, registry, example_path=target, create_example=make)
        picker.open_example()  # Cancel
        assert picker.selected_path is None
        picker.cancel()
    finally:
        root.destroy()
