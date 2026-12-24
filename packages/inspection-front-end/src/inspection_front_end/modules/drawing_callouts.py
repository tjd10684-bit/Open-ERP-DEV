"""Strict, offline interpretation of a single drawing dimension, independent of the UI."""

from dataclasses import dataclass
from decimal import Decimal
import re


@dataclass(frozen=True)
class DrawingCallout:
    nominal: Decimal
    lower: Decimal
    upper: Decimal
    units: str
    kind: str

    @property
    def plus(self) -> Decimal:
        return self.upper - self.nominal

    @property
    def minus(self) -> Decimal:
        return self.nominal - self.lower


# ISO 286-2:2010, inclusive upper size in mm, IT6..IT9 and G/g offset in micrometres.
# Cross-check: https://precisionsmith.com/resources/iso-fits-tolerance-chart/
_BANDS = (
    (3, 6, 10, 14, 25, 2),
    (6, 8, 12, 18, 30, 4),
    (10, 9, 15, 22, 36, 5),
    (18, 11, 18, 27, 43, 6),
    (30, 13, 21, 33, 52, 7),
    (50, 16, 25, 39, 62, 9),
    (80, 19, 30, 46, 74, 10),
    (120, 22, 35, 54, 87, 12),
    (180, 25, 40, 63, 100, 14),
    (250, 29, 46, 72, 115, 15),
    (315, 32, 52, 81, 130, 17),
    (400, 36, 57, 89, 140, 18),
    (500, 40, 63, 97, 155, 20),
)
_NUMBER = r"(?:[0-9]{1,9}(?:\.[0-9]{1,6})?|\.[0-9]{1,6})"
_UNIT = r'(?:mm|in|")'
_START = re.compile(rf"[Ø⌀]?\s*([+-]?{_NUMBER})\s*({_UNIT})?\s*")
_ISO = re.compile(r"([A-Za-z]{1,2})([0-9]{1,2})")
_BILATERAL = re.compile(rf"(?:±|\+\s*/\s*-)\s*({_NUMBER})")
_DEVIATIONS = re.compile(rf"\+\s*({_NUMBER})\s*/\s*-\s*({_NUMBER})")
_LIMITS = re.compile(rf"[-–]\s*({_NUMBER})")


def _iso(nominal: Decimal, zone: str, grade: str) -> DrawingCallout:
    if not (zone in ("H", "h", "JS", "js") and grade in ("6", "7", "8", "9")
            or zone + grade in ("G7", "g6")):
        raise ValueError(f"Unsupported ISO class {zone}{grade}. Check the letter case and grade.")
    if not 0 < nominal <= _BANDS[-1][0]:
        raise ValueError("ISO lookup requires a size above 0 and up to 500 mm.")
    index = next(i for i, row in enumerate(_BANDS) if nominal <= row[0])
    stop, *grades, gap = _BANDS[index]
    start = _BANDS[index - 1][0] if index else 0
    width = Decimal(grades[int(grade) - 6]) / 1000
    offset = Decimal(gap) / 1000 if zone in ("G", "g") else Decimal(0)
    if zone in ("JS", "js"):
        lower = nominal - width / 2
    elif zone.isupper():
        lower = nominal + offset
    else:
        lower = nominal - offset - width
    feature = "hole" if zone.isupper() else "shaft"
    kind = f"ISO 286-2:2010 · {zone}{grade} {feature} · {start} < size ≤ {stop} mm"
    return DrawingCallout(nominal, lower, lower + width, "mm", kind)


def parse_callout(text: str) -> DrawingCallout:
    """Never extract a plausible numeric substring from an unsupported GD&T frame or compound fit."""
    text = text.strip().replace("−", "-")
    start = _START.match(text)
    if not start:
        raise ValueError("Enter one dimension with a tolerance or use manual limits.")
    nominal = Decimal(start[1])
    rest = text[start.end():].strip()
    suffix = re.search(rf"{_UNIT}$", rest)
    if suffix:
        rest = rest[:suffix.start()].rstrip()
    units = (start[2] or (suffix[0] if suffix else "")).replace('"', "in")
    if suffix and units != suffix[0].replace('"', "in"):
        raise ValueError("Use the same units throughout the callout.")
    if match := _ISO.fullmatch(rest):
        if units == "in":
            raise ValueError("ISO fits require a basic size in mm, not inches.")
        return _iso(nominal, *match.groups())
    if match := _BILATERAL.fullmatch(rest):
        tolerance = Decimal(match[1])
        return DrawingCallout(nominal, nominal - tolerance, nominal + tolerance, units, "Bilateral")
    if match := _DEVIATIONS.fullmatch(rest):
        plus, minus = map(Decimal, match.groups())
        kind = "Unilateral" if not plus or not minus else "Bilateral" if plus == minus else "Asymmetric"
        return DrawingCallout(nominal, nominal - minus, nominal + plus, units, kind)
    if match := _LIMITS.fullmatch(rest):
        upper = Decimal(match[1])
        if upper <= nominal:
            raise ValueError("Enter limit dimensions from lowest to highest.")
        midpoint = (nominal + upper) / 2
        if midpoint != round(midpoint, 6):
            raise ValueError("The midpoint needs more than six decimal places. Use manual limits.")
        return DrawingCallout(midpoint, nominal, upper, units, "Limit dimensions · midpoint nominal")
    raise ValueError("Unrecognized callout. Check the notation or enter limits manually.")
