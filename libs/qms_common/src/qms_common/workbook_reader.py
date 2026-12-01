"""Read-only spreadsheet primitives; sheet layouts belong to the calling adapter."""

from contextlib import contextmanager
from datetime import date, datetime
import sys


@contextmanager
def open_workbook(path, *, data_only=False, read_only=True, error_type=RuntimeError):
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise error_type(
            "Excel workbook support requires openpyxl. "
            f"Running interpreter: {sys.executable}. "
            "Install it with: python -m pip install openpyxl"
        ) from exc

    workbook = load_workbook(path, read_only=read_only, data_only=data_only)
    try:
        yield workbook
    finally:
        workbook.close()


def text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    return str(value)
