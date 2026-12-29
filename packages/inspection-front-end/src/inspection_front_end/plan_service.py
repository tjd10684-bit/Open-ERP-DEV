"""Reusable plans on the API host. Workbooks keep links relative to their own folder."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
import os
from pathlib import Path
import shutil
from zipfile import BadZipFile

from part_builder.folders import ensure_part_build_folder
from qms_common.document_store import DocumentStoreError, file_sha256, rename_no_overwrite
from qms_common.inspection_documents import SHEET_CHARACTERISTICS, SHEET_PLAN, ExcelStorageError
from qms_common.part_stock import part_key
from qms_common.workbook_reader import open_workbook

from .document_folders import inspection_plan_folder
from .job_service import WRITE_LOCK
from .modules.excel_storage import (
    InspectionPlan, create_plan_workbook, load_plan_workbook, save_plan_workbook,
)
from .stores import QualityStores
from .traveler_jobs import _staged_job

CHANGED = (
    "This plan already exists or changed after you opened it. Load the current plan before editing it, "
    "or use Save Plan As to keep your changes in a new file."
)


class PlanChanged(ValueError):
    """The plan is no longer the version the person opened."""


def revision_folder(root: Path, plan: InspectionPlan, build_id: str = "") -> tuple[Path, InspectionPlan]:
    """Resolve records before taking the file transaction's write lock."""
    stores = QualityStores()
    if build_id:
        build = stores.part_builds.load(build_id)
        if build is None:
            raise DocumentStoreError("The selected part build no longer exists.")
        return ensure_part_build_folder(root, build), InspectionPlan(
            part_number=build.part_number, revision=build.revision, customer=build.customer,
        )
    if not plan.part_number.strip() or not plan.customer.strip():
        raise ValueError("Choose a part build or enter the customer and part number first.")
    folder = inspection_plan_folder(plan.customer, plan.part_number, plan.revision, stores=stores)
    if folder is None:
        raise DocumentStoreError("The part's inspection folder is not available.")
    return folder, plan


def is_plan_workbook(path: Path) -> bool:
    if path.suffix.lower() != ".xlsx" or path.name.startswith("~$"):
        return False
    try:
        with open_workbook(path) as workbook:
            return SHEET_PLAN in workbook.sheetnames and SHEET_CHARACTERISTICS in workbook.sheetnames
    except (BadZipFile, KeyError, SyntaxError, ValueError):
        return False  # Not a readable plan.


def require_match(plan: InspectionPlan, part: InspectionPlan) -> None:
    if part_key(plan.customer, plan.part_number, plan.revision) != part_key(
        part.customer, part.part_number, part.revision,
    ):
        raise ValueError("The inspection plan does not match the selected customer, part number and revision.")


def read_versioned(path: Path) -> tuple[InspectionPlan, str]:
    with WRITE_LOCK:
        for _attempt in range(3):
            sha256 = file_sha256(path)
            plan = load_plan_workbook(path, reusable_only=True)
            if file_sha256(path) == sha256:
                return plan, sha256
    raise ExcelStorageError("The inspection plan kept changing while it was read. Try again.")


def save_plan(
    path: Path, plan: InspectionPlan, expected: str | None, before_change: Callable[[], None],
) -> tuple[InspectionPlan, str]:
    """No version means create only. Check a complete staged workbook before publishing it."""
    with WRITE_LOCK:
        if expected is None:
            if path.exists():
                raise PlanChanged(CHANGED)
        else:
            if not path.is_file():
                raise PlanChanged(CHANGED)
            previous, version = read_versioned(path)
            if version != expected:
                raise PlanChanged(CHANGED)
            require_match(plan, previous)
            plan = replace(plan, plan_created=previous.plan_created, plan_notes=previous.plan_notes)
        with _staged_job(path) as temporary:
            if expected is None:
                create_plan_workbook(temporary, plan)
            else:
                shutil.copyfile(path, temporary)
                save_plan_workbook(temporary, plan)
            saved = load_plan_workbook(temporary, reusable_only=True)
            version = file_sha256(temporary)
            before_change()
            if expected is None:
                try:
                    rename_no_overwrite(temporary, path)
                except FileExistsError as error:
                    raise PlanChanged(CHANGED) from error
            else:
                if not path.is_file() or file_sha256(path) != expected:
                    raise PlanChanged(CHANGED)
                os.replace(temporary, path)
        return saved, version
