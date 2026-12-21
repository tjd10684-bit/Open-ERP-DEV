"""Inspection result colours as (background, text). Banners keep the same colours in light and dark themes."""

PASS = ("#39b54a", "white")
FAIL = ("#d93636", "white")
SKIP = ("#f6d365", "black")
PENDING = ("#d9d9d9", "black")
COMPLETE = ("#9be39b", "black")
WARNING = SKIP

RESULT_COLORS = {"PASS": PASS, "FAIL": FAIL, "SKIP": SKIP, "PENDING": PENDING}


def result_colors(result: str) -> tuple[str, str]:
    return RESULT_COLORS.get(result, PENDING)
