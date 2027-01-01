"""The setup screens' bright look: colours, status words, and the drawn meters, graph and logo.

Every colour is one of the 256 standard terminal colours, so the screens look the same whether
or not an SSH connection passes full colour through.
"""

from __future__ import annotations

from collections.abc import Sequence

from rich.text import Text
from textual.theme import Theme

BACKGROUND = "#080808"
PANEL = "#1c1c1c"
TEXT = "#eeeeee"
DIM = "#8a8a8a"
EMPTY = "#303030"
SELECTED = "#005fff"
COMMAND = "#ffd75f"
OK = "#00ff87"
ATTENTION = "#ffd700"
PROBLEM = "#ff005f"
CYAN = "#00d7ff"
MAGENTA = "#ff5fd7"
GREEN = "#5fff87"
AMBER = "#ffaf00"
VIOLET = "#af87ff"
# Meters and graphs run from green (low) to red (high), like btop's.
LEVELS = ("#00ff87", "#87ff00", "#ffd700", "#ffaf00", "#ff005f")
LOGO_COLORS = ("#00d7ff", "#5fafff", "#8787ff", "#af87ff", "#d787ff", "#ff5fd7")

# The same words as the desktop's Server Health page (master_qt.monitoring.STATUS_TEXT).
STATUS_TEXT = {
    "ok": "✓ OK", "attention": "▲ Attention", "problem": "✕ Problem", "not_set_up": "— Not set up",
    "unavailable": "? Unavailable", "info": "• Info",
}
STATUS_COLORS = {
    "ok": OK, "attention": ATTENTION, "problem": PROBLEM, "not_set_up": DIM, "unavailable": ATTENTION,
    "info": DIM,
}
# Extra names the screens' CSS uses, such as $cyan.
CSS_COLORS = {
    "cyan": CYAN, "magenta": MAGENTA, "green": GREEN, "amber": AMBER, "violet": VIOLET, "dim": DIM,
    "empty": EMPTY, "command": COMMAND, "problem": PROBLEM,
}

THEME = Theme(
    name="open-erp-bright", primary=CYAN, secondary=MAGENTA, accent=AMBER, foreground=TEXT,
    background=BACKGROUND, surface=BACKGROUND, panel=PANEL, success=OK, warning=ATTENTION,
    error=PROBLEM, dark=True,
    variables={
        **CSS_COLORS,
        "block-cursor-background": SELECTED, "block-cursor-foreground": TEXT,
        "block-cursor-blurred-background": EMPTY, "block-cursor-blurred-foreground": TEXT,
        "footer-background": BACKGROUND, "footer-item-background": BACKGROUND,
        "footer-key-background": BACKGROUND, "footer-key-foreground": AMBER,
        "footer-description-background": BACKGROUND, "footer-description-foreground": DIM,
        "input-selection-background": SELECTED, "scrollbar": EMPTY, "scrollbar-background": BACKGROUND,
        "scrollbar-hover": DIM, "scrollbar-active": CYAN, "scrollbar-corner-color": BACKGROUND,
    },
)

LOGO = (
    "▄▀▀▄ █▀▀▄ █▀▀▀ █▄ █   █▀▀▀ █▀▀▄ █▀▀▄",
    "█  █ █▄▄▀ █▀▀  █ ▀█   █▀▀  █▄▄▀ █▄▄▀",
    " ▀▀  ▀    ▀▀▀▀ ▀  ▀   ▀▀▀▀ ▀  ▀ ▀   ",
)
BLOCKS = " ▁▂▃▄▅▆▇█"


def status(key: str) -> Text:
    return Text(STATUS_TEXT[key], style=STATUS_COLORS[key])


def logo() -> Text:
    width = len(LOGO[0])
    text = Text()
    for number, line in enumerate(LOGO):
        if number:
            text.append("\n")
        for column, character in enumerate(line):
            text.append(character, style=f"bold {LOGO_COLORS[column * len(LOGO_COLORS) // width]}")
    return text


def meter(fraction: float, width: int) -> Text:
    """A row of squares, filled up to ``fraction`` and coloured from green to red along the row."""
    fraction = max(0.0, min(1.0, fraction))
    filled = round(fraction * width)
    text = Text()
    for cell in range(width):
        text.append("■", style=LEVELS[cell * len(LEVELS) // width] if cell < filled else EMPTY)
    return text


def graph(values: Sequence[float], width: int, height: int) -> Text:
    """Bars for the newest ``width`` values (0 to 1), ``height`` rows tall: green low, red high."""
    values = [max(0.0, min(1.0, value)) for value in values][-width:]
    values = [0.0] * (width - len(values)) + values
    rows = []
    for row in range(height - 1, -1, -1):
        colour = LEVELS[min(len(LEVELS) - 1, row * len(LEVELS) // height)]
        # Any work at all shows at least a sliver, so a quiet server doesn't look switched off.
        line = "".join(BLOCKS[max(1 if row == 0 and value > 0 else 0, min(8, round((value * height - row) * 8)))]
                       for value in values)
        rows.append(Text(line, style=colour))
    return Text("\n").join(rows)
