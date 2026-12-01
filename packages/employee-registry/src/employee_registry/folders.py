"""Stable employee folders using the shared record/document infrastructure."""

from pathlib import Path, PurePosixPath

from qms_common.document_store import sanitize_component
from qms_common.record_folders import EMPLOYEE, ensure_record_folder

from .persistence import Employee


def ensure_employee_folder(root: Path, employee: Employee) -> Path:
    label = sanitize_component(employee.name)
    return ensure_record_folder(
        root, EMPLOYEE, employee.entity_id,
        PurePosixPath("500 EMPLOYEES") / f"{label} - {employee.entity_id}",
    )
