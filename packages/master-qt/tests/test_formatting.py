import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QLabel

from master_qt.formatting import money, parse_number, plain
from master_qt.widgets import bold, set_notice


def test_money_and_plain_text():
    assert (money(None), money(1234.5)) == ("", "1,234.50")
    assert (plain(2.0), plain(0.1 + 0.2)) == ("2", "0.3")


def test_parse_number_blank_sign_and_non_finite_rules():
    assert parse_number(" 2.5 ", "Cost") == 2.5
    assert parse_number("", "Cost") == 0.0
    assert parse_number("", "Cost", blank=None) is None
    assert parse_number("-3", "Offset", negative=True) == -3.0
    for text, message in (("abc", "must be a number"), ("-1", "cannot be negative"),
                          ("nan", "finite"), ("inf", "finite")):
        with pytest.raises(ValueError, match=message):
            parse_number(text, "Cost", negative=False)
    with pytest.raises(ValueError, match="finite"):
        parse_number("nan", "Offset", negative=True)


def test_set_notice_switches_the_label_between_hint_and_warning_style():
    QApplication.instance() or QApplication([])
    label = QLabel()
    set_notice(label, "Saved")
    assert (label.text(), label.objectName()) == ("Saved", "hint")
    set_notice(label, "Check this", warning=True)
    assert (label.text(), label.objectName()) == ("Check this", "warning")
    assert bold(label, 14) is label
    assert label.font().bold() and label.font().pointSize() == 14
