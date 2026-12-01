"""Inspector choices: active Employee Registry names, narrowed to oneself for non-administrators.

Only the name is stored on an inspection (as before), so a record keeps the inspector it was
made with even if that employee is later renamed or made inactive.
"""

from __future__ import annotations

from employee_registry.persistence import EmployeeStore


def active_employee_names() -> list[str]:
    """Active employees in registry order, one entry per distinct name."""
    names: list[str] = []
    seen: set[str] = set()
    for employee in EmployeeStore.list_employees():
        name = employee.name.strip()
        if name and name.casefold() not in seen:
            seen.add(name.casefold())
            names.append(name)
    return names


def inspector_choices(own_name: str, *, restricted: bool) -> list[str]:
    """What the Inspector dropdown offers; a restricted user may only choose themselves."""
    if restricted:
        return [own_name] if own_name else []
    return active_employee_names()
