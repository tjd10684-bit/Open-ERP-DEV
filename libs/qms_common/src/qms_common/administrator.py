"""Who is signed in, as recorded on the Tk root by the host shell.

The shell records whether the user is an administrator and which employee signed in, so embedded
modules can narrow their screens (disable administrator-only commands, default or limit an
employee field) without importing the shell. A module running on its own, or a database with
sign-in off, has no sign-in: everyone counts as an administrator and no employee is signed in.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import tkinter as tk

_ADMINISTRATOR = "_open_erp_administrator"
_EMPLOYEE = "_open_erp_signed_in_employee"


@dataclass(frozen=True)
class SignedInEmployee:
    employee_id: str = ""
    name: str = ""


def set_administrator(widget: tk.Misc, allowed: bool) -> None:
    setattr(widget._root(), _ADMINISTRATOR, bool(allowed))


def is_administrator(widget: tk.Misc) -> bool:
    return bool(getattr(widget._root(), _ADMINISTRATOR, True))


def set_signed_in_employee(widget: tk.Misc, employee_id: str, name: str) -> None:
    setattr(widget._root(), _EMPLOYEE, SignedInEmployee(employee_id, name.strip()))


def signed_in_employee(widget: tk.Misc) -> SignedInEmployee:
    return getattr(widget._root(), _EMPLOYEE, SignedInEmployee())


def restricted_to_self(widget: tk.Misc) -> bool:
    """True for a signed-in employee without administrator access, who may act only as themselves."""
    return bool(signed_in_employee(widget).employee_id) and not is_administrator(widget)
