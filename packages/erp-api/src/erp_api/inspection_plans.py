"""Quality Builder's reusable plans and working drawings. Only document keys cross the API."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, Field

from inspection_front_end import job_service, plan_service
from inspection_front_end.document_folders import ballooned_copy_target
from inspection_front_end.modules.characteristic_images import (
    IMAGE_EXTENSIONS, STOCK_IMAGE_FOLDER, custom_image_folder, image_files, seed_stock_images, suggested_images,
)
from inspection_front_end.modules.excel_storage import InspectionPlan, map_plan_links
from inspection_front_end.modules.general_inspection import get_inspection_filename
from inspection_front_end.traveler_jobs import adopt_plan, fill_waiting_jobs, plan_path
from qms_common.document_store import (
    DRAWINGS_FOLDER, INSPECTION_PLAN_FOLDER, DocumentStoreError, copy_into_folder, file_sha256, list_documents,
    to_relative,
)

from . import accounts, auth, files, inspection_jobs
from .server_routes import QUALITY


class PartIn(BaseModel):
    build_id: str = Field(default="", max_length=200)
    customer: str = Field(default="", max_length=200)
    part_number: str = Field(default="", max_length=200)
    revision: str = Field(default="", max_length=200)

    def part(self) -> InspectionPlan:
        return InspectionPlan(customer=self.customer, part_number=self.part_number, revision=self.revision)


class SavePlanIn(BaseModel):
    plan: InspectionPlan
    path: str = Field(default="", max_length=1024)
    expected_sha256: str | None = Field(default=None, min_length=64, max_length=64)
    # A new name in the revision folder, never a replacement.
    name: str = Field(default="", max_length=120)


class PlanOut(BaseModel):
    path: str
    sha256: str | None
    plan: InspectionPlan
    drawings: list[str] = Field(default_factory=list)
    filled: list[str] = Field(default_factory=list)
    problems: list[str] = Field(default_factory=list)


class DrawingIn(PartIn):
    path: str = Field(min_length=1, max_length=1024)
    new_copy: bool = False


class DrawingOut(BaseModel):
    path: str
    existing: bool


class ImagesIn(PartIn):
    stock: bool
    method: str = ""
    description: str = ""


class ImagesOut(BaseModel):
    folder: str
    images: list[str]
    suggested: str
    can_upload: bool


@contextmanager
def _errors() -> Iterator[None]:
    with inspection_jobs._errors():
        try:
            yield
        except plan_service.PlanChanged as error:
            raise HTTPException(409, files._detail("changed", str(error))) from error
        except PermissionError as error:
            raise HTTPException(409, files._detail(
                "in_use", "The inspection file is locked. Close it in other programs and retry.",
            )) from error
        except SyntaxError as error:
            raise DocumentStoreError("The inspection workbook could not be read.") from error


def _checked(
    role: accounts.AccessRole | None, root: Path, key: str, level: str, area: files.Area,
) -> Path:
    parts, path = files._locate(root, key)
    if files._require(role, root, path, parts, level) is not area or path != root.joinpath(*files._parts(key)):
        raise files._invalid(f"Choose a location in {area.name}.")
    return path


def _revision(
    role: accounts.AccessRole | None, root: Path, plan: InspectionPlan, build_id: str = "",
) -> tuple[Path, InspectionPlan]:
    folder, part = plan_service.revision_folder(root, plan, build_id)
    key = files._record_path(role, root, folder, files.READ)
    return _checked(role, root, key, files.READ, files.PART_FILES), part


def _portable(root: Path, plan: InspectionPlan) -> InspectionPlan:
    def key(value: str) -> str:
        relative = to_relative(root, value)
        if relative is None:
            raise DocumentStoreError("A plan link is outside the document folder. File it with the part first.")
        return relative

    return map_plan_links(plan, key)


def _assets(role: accounts.AccessRole | None, root: Path, plan: InspectionPlan) -> InspectionPlan:
    """Resolve only checked document keys, never a client's local files. Retain broken image links for repair."""
    if any(item.image and Path(item.image).suffix.lower() not in IMAGE_EXTENSIONS for item in plan.characteristics):
        raise files._invalid("Choose a PNG, JPEG, BMP, GIF or TIFF image.")

    def resolve(key: str) -> str:
        parts, source = files._locate(root, key)
        area = files._require(role, root, source, parts, files.READ)
        if key == plan.inspection_pdf:
            if area is files.DRAWINGS:
                raise files._invalid("Use Browse to make a working copy of the customer drawing first.")
            if area is not files.PART_FILES or source.suffix.lower() != ".pdf" or not source.is_file():
                raise files._invalid("Choose an existing inspection PDF stored with the part.")
        elif area is not files.PART_FILES and not source.is_relative_to(root / STOCK_IMAGE_FOLDER):
            raise files._invalid("Choose a file stored with the part or in the stock image library.")
        return str(source)

    return map_plan_links(plan, resolve)


def _destination(
    role: accounts.AccessRole | None, root: Path, folder: Path, body: SavePlanIn,
) -> tuple[Path, bool]:
    standard = plan_path(folder, body.plan.revision)
    if body.name:
        if body.path or body.expected_sha256 or files._parts(body.name) != (body.name,):
            raise files._invalid("Save Plan As needs a new filename, not a folder or a replacement.")
        key = files._relative(root, folder / body.name)
    else:
        key = body.path or files._relative(root, standard)
    target = _checked(role, root, key, files.WRITE, files.PART_FILES)
    if target.parent not in (folder, folder / INSPECTION_PLAN_FOLDER):
        raise files._invalid("The plan must be saved with its part and revision. Use Save Plan As for a new part.")
    name = target.name.casefold()
    if target.suffix.lower() != ".xlsx" or target.name.startswith("~$") or "inspection po" in name:
        raise files._invalid("Choose an .xlsx plan name, not an inspection job.")
    if name.startswith("inspection_plan_") and target != standard:
        raise files._invalid(f"The standard plan for this revision is {get_inspection_filename(body.plan.revision)}.")
    files._check_new_names(root, target.relative_to(root).parts)
    return target, target == standard


def _fill(
    request: Request, role: accounts.AccessRole | None, root: Path, folder: Path, target: Path,
    saved: InspectionPlan, version: str,
) -> tuple[list[str], list[str]]:
    """Each waiting job has its own audit transaction. One locked job must not undo a saved plan."""
    def adopt(path: Path, plan: InspectionPlan) -> bool:
        key = files._relative(root, path)

        def change(record: Callable[[list[str]], None]) -> bool:
            with job_service.WRITE_LOCK:
                if not target.is_file() or file_sha256(target) != version:
                    raise ValueError("The plan changed again. Reopen the job to use the latest plan.")
                record([key])
                if not adopt_plan(path, plan):
                    raise files._Unchanged(False)
                return True

        try:
            _checked(role, root, key, files.WRITE, files.PART_FILES)
            return files._apply(request, role, "inspection_job.plan", change)
        except HTTPException as error:
            detail = error.detail
            raise ValueError(detail["message"] if isinstance(detail, dict) else detail) from error

    filled, problems = fill_waiting_jobs(folder, saved, adopt=adopt)
    return [files._relative(root, item) for item in filled], [inspection_jobs._erp_text(item) for item in problems]


def register(app: FastAPI, *, server: bool) -> None:
    def role_of(request: Request) -> accounts.AccessRole | None:
        role = auth.require_role(request) if server else None
        inspection_jobs._check_screen(role, QUALITY)
        return role

    @app.get("/v1/inspection-plans")
    def read(request: Request, path: Annotated[str, Query(min_length=1, max_length=1024)]) -> PlanOut:
        role = role_of(request)
        with _errors():
            root = files._root()
            target = _checked(role, root, path, files.READ, files.PART_FILES)
            if target.suffix.lower() != ".xlsx" or not target.is_file() or target.name.startswith("~$"):
                raise files._not_found(path)
            plan, version = plan_service.read_versioned(target)
            return PlanOut(path=files._relative(root, target), plan=_portable(root, plan), sha256=version)

    @app.post("/v1/inspection-plans/part")
    def for_part(body: PartIn, request: Request) -> PlanOut:
        role = role_of(request)
        with _errors():
            root = files._root()
            folder, part = _revision(role, root, body.part(), body.build_id)
            key = files._relative(root, plan_path(folder, part.revision))
            target = _checked(role, root, key, files.READ, files.PART_FILES)
            if target.is_file():
                plan, version = plan_service.read_versioned(target)
                plan_service.require_match(plan, part)
                return PlanOut(path=key, plan=_portable(root, plan), sha256=version)
            drawings = []
            clean = _checked(role, root, files._relative(root, folder / DRAWINGS_FOLDER), files.READ, files.DRAWINGS)
            for item in list_documents(clean):
                if item.suffix.lower() == ".pdf":
                    drawing = files._relative(root, item)
                    _checked(role, root, drawing, files.READ, files.DRAWINGS)
                    drawings.append(drawing)
            return PlanOut(path=key, plan=part, sha256=None, drawings=drawings)

    @app.put("/v1/inspection-plans")
    def save(body: SavePlanIn, request: Request) -> PlanOut:
        role = role_of(request)
        with _errors():
            root = files._root()
            folder, _ = _revision(role, root, body.plan)
            target, standard = _destination(role, root, folder, body)
            plan = _assets(role, root, body.plan)
            key = files._relative(root, target)
            saved, version = files._apply(
                request, role, "inspection_plan.save",
                lambda record: plan_service.save_plan(target, plan, body.expected_sha256, lambda: record([key])),
            )
            out = PlanOut(path=key, plan=_portable(root, saved), sha256=version)
            if standard:
                out.filled, out.problems = _fill(request, role, root, folder, target, saved, version)
            return out

    @app.post("/v1/inspection-plans/drawing")
    def working_drawing(body: DrawingIn, request: Request) -> DrawingOut:
        role = role_of(request)
        with _errors():
            root = files._root()
            folder, part = _revision(role, root, body.part(), body.build_id)
            source = _checked(role, root, body.path, files.READ, files.DRAWINGS)
            if not source.is_relative_to(folder / DRAWINGS_FOLDER) or source.suffix.lower() != ".pdf":
                raise files._invalid("Choose a customer drawing for this part and revision.")
            if not source.is_file():
                raise files._not_found(body.path)
            name = ballooned_copy_target(source, part.part_number, part.revision).name
            key = files._relative(root, folder / name)
            target = _checked(role, root, key, files.WRITE, files.PART_FILES)

            def change(record: Callable[[list[str]], None]) -> DrawingOut:
                with job_service.WRITE_LOCK:
                    if target.is_file() and not body.new_copy:
                        raise files._Unchanged(DrawingOut(path=key, existing=True))
                    copy = copy_into_folder(source, folder, name)
                    result = DrawingOut(path=files._relative(root, copy.path), existing=False)
                    if copy.reused:
                        raise files._Unchanged(result)
                    try:
                        record([result.path])
                    except BaseException:
                        copy.path.unlink(missing_ok=True)
                        raise
                    return result

            return files._apply(request, role, "inspection_plan.drawing", change)

    @app.post("/v1/inspection-plans/images")
    def images(body: ImagesIn, request: Request) -> ImagesOut:
        role = role_of(request)
        with _errors():
            root = files._root()
            if body.stock:
                area = files.TEMPLATES
                key = STOCK_IMAGE_FOLDER.as_posix()
                folder = _checked(role, root, key, files.READ, area)

                def seed(record: Callable[[list[str]], None]) -> Path:
                    with job_service.WRITE_LOCK:
                        return seed_stock_images(root, before_seed=lambda: record([key]))

                files._apply(request, role, "inspection_plan.seed_images", seed)
            else:
                area = files.PART_FILES
                revision, _ = _revision(role, root, body.part(), body.build_id)
                key = files._relative(root, custom_image_folder(revision))
                folder = _checked(role, root, key, files.READ, area)
            keys = [files._relative(root, path) for path in image_files(folder)]
            for image in keys:
                _checked(role, root, image, files.READ, area)
            ranked = suggested_images(folder, body.method, body.description) if body.stock else []
            return ImagesOut(
                folder=key, images=keys, suggested=files._relative(root, ranked[0]) if ranked else "",
                can_upload=role is None or area.allows(role, files.WRITE),
            )
