"""Session timeout: unattended save and draft recovery for planning scenarios."""

import json
import tkinter as tk
from decimal import Decimal

import pytest

from finance.gui import FinanceFrame
from finance.persistence import ScenarioStore
from qms_common.session import autosave
from qms_common.theme import LIGHT, apply_theme


@pytest.fixture
def frame(selected_database):
    root = tk.Tk()
    root.withdraw()
    apply_theme(root, LIGHT)
    screen = FinanceFrame(root)
    screen.pack(fill="both", expand=True)
    root.update()
    yield screen
    root.destroy()


def test_valid_scenario_saves_unattended(frame):
    assert autosave(frame) is None
    frame.name_var.set("Timeout Plan")
    frame.tax_var.set("21")

    result = autosave(frame)

    assert result.status == "saved"
    assert not frame.has_unsaved_changes()
    assert ScenarioStore.load(frame.scenario.entity_id).tax_percent == Decimal("21")


def test_invalid_scenario_becomes_draft_and_restores(frame):
    frame.name_var.set("Bad Plan")
    frame.tax_var.set("lots")

    result = autosave(frame)

    assert result.status == "draft"
    assert result.reason
    draft = json.loads(json.dumps(result.draft))
    frame.name_var.set("Something else")
    frame.tax_var.set("0")
    frame._saved_snapshot = frame._snapshot()

    frame.session_restore(draft)

    assert frame.name_var.get() == "Bad Plan"
    assert frame.tax_var.get() == "lots"
    assert frame.has_unsaved_changes()
