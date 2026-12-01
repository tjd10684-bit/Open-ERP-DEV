"""The inspection report prints user text such as "<0.005" and "A & B" as typed."""

from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph

from inspection_front_end.modules.report_generator import _display


def test_display_escapes_markup_but_keeps_numbers_and_blanks():
    assert _display("Flatness <0.005 & burr-free") == "Flatness &lt;0.005 &amp; burr-free"
    assert _display(None) == "-"
    assert _display(1.250000) == "1.25"
    assert _display(7) == "7"


def test_display_text_builds_a_paragraph_without_a_parse_error():
    style = getSampleStyleSheet()["BodyText"]
    for text in ("<b>unclosed", "A < B & C > D", "&nbsp;literal"):
        assert Paragraph(_display(text), style).getPlainText() == text
