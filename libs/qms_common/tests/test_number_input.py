import pytest

from qms_common.number_input import positive_whole_number


@pytest.mark.parametrize("text, expected", [("3", 3), (" 3 ", 3), ("3.0", 3), ("1000", 1000)])
def test_whole_numbers_are_accepted(text, expected):
    assert positive_whole_number(text, "Qty") == expected


@pytest.mark.parametrize("text, message", [
    ("2.5", "whole number"), ("abc", "whole number"), ("", "whole number"), ("nan", "whole number"),
    ("inf", "whole number"), ("1,000", "whole number"), ("0", "greater than zero"), ("-4", "greater than zero"),
])
def test_other_text_is_refused_not_rounded(text, message):
    with pytest.raises(ValueError, match=f"Qty must be (a )?{message}"):
        positive_whole_number(text, "Qty")
