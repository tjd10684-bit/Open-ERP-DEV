"""Read a supported PNC checking statement's posted activity and daily balances."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import fitz


@dataclass(frozen=True)
class StatementEvidence:
    starts: str
    ends: str
    opening: Decimal
    closing: Decimal
    daily: dict[str, Decimal]
    activity: Counter[tuple[str, Decimal]]
    sha256: str
    filename: str


def read_pnc_statement(path: Path) -> StatementEvidence:
    raw = Path(path).read_bytes()
    try:
        with fitz.open(stream=raw, filetype="pdf") as document:
            pages = [page.get_text() for page in document]
    except (fitz.FileDataError, RuntimeError) as error:
        raise ValueError(f"Could not read the statement PDF: {error}") from error
    text = "\n".join(pages)
    if "PNC" not in text or "Balance Summary" not in text or "Daily Balance" not in text:
        raise ValueError("This is not a supported text-based PNC checking statement.")
    dates = re.search(r"For the Period\s+(\d{2}/\d{2}/\d{4})\s+to\s+(\d{2}/\d{2}/\d{4})", text)
    if not dates:
        raise ValueError("Could not read the PNC statement period.")
    start, end = (datetime.strptime(value, "%m/%d/%Y").date() for value in dates.groups())
    if start > end:
        raise ValueError("The PDF statement period is invalid.")
    number = r"-?[\d,]+\.\d{2}"
    summary = re.search(
        r"Balance Summary.*?Ending\s+balance\s+(" + number + r")\s+(" + number
        + r")\s+(" + number + r")\s+(" + number + r")",
        text, re.DOTALL,
    )
    if not summary:
        raise ValueError("Could not read the statement balance summary.")
    opening, deposits, withdrawals, closing = (Decimal(v.replace(",", "")) for v in summary.groups())
    if opening + deposits - withdrawals != closing:
        raise ValueError("Statement balance summary does not reconcile.")

    def day(value: str) -> str:
        month, day_number = (int(part) for part in value.split("/"))
        matches = []
        for year in range(start.year, end.year + 1):
            try:
                date = datetime(year, month, day_number).date()
            except ValueError:
                continue
            if start <= date <= end:
                matches.append(date.isoformat())
        if len(matches) != 1:
            raise ValueError(f"Statement date {value} is outside or ambiguous in its period.")
        return matches[0]

    try:
        daily_section = text.split("Daily Balance", 1)[1].split("Activity Detail", 1)[0]
    except IndexError as error:
        raise ValueError("Could not read the statement daily balances.") from error
    daily: dict[str, Decimal] = {}
    for when, balance in re.findall(r"(?m)^\s*(\d{2}/\d{2})\s*\n\s*(" + number + r")\s*$", daily_section):
        key = day(when)
        if key in daily:
            raise ValueError("The statement contains duplicate daily balances.")
        daily[key] = Decimal(balance.replace(",", ""))
    if not daily:
        raise ValueError("No readable statement daily balances were found.")

    if "Activity Detail" not in text:
        raise ValueError("Could not read the statement activity details.")
    activity_section = text.split("Activity Detail", 1)[1].split("Detail of Services", 1)[0]
    signs = {
        "Deposits": 1, "ACH Additions": 1,
        "Debit Card Purchases": -1, "ATM/Misc. Debit Card Transactions": -1,
        "ACH Deductions": -1,
    }
    activity: Counter[tuple[str, Decimal]] = Counter()
    sign = None
    lines = activity_section.splitlines()
    for i, line in enumerate(lines):
        line = line.strip()
        if line in signs:
            sign = signs[line]
        if re.fullmatch(r"\d{2}/\d{2}", line):
            if sign is None or i + 1 >= len(lines) or not re.fullmatch(number, lines[i + 1].strip()):
                raise ValueError("Unsupported statement activity layout; no import was performed.")
            activity[(day(line), Decimal(lines[i + 1].strip().replace(",", "")) * sign)] += 1
    if (sum((value * count for (_, value), count in activity.items() if value > 0), Decimal(0)) != deposits
            or -sum((value * count for (_, value), count in activity.items() if value < 0), Decimal(0)) != withdrawals):
        raise ValueError("Statement activity does not match its deposit and withdrawal totals.")
    running = opening
    for when in sorted(set(daily) | {key[0] for key in activity}):
        running += sum((value * count for (date, value), count in activity.items() if date == when), Decimal(0))
        if when not in daily or daily[when] != running:
            raise ValueError(f"Statement activity does not match the daily balance on {when}.")
    if running != closing:
        raise ValueError("Statement daily balances do not reach the closing balance.")
    return StatementEvidence(start.isoformat(), end.isoformat(), opening, closing, daily, activity,
                             hashlib.sha256(raw).hexdigest(), Path(path).name)
