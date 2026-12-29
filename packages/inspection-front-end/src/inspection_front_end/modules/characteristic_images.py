"""Stock and part-specific inspection images; workbooks store links, never image bytes."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
import re

from qms_common.document_store import (
    INSPECTION_PLAN_FOLDER, DocumentRootNotConfigured, DocumentStoreError,
    copy_into_folder, current_document_root, ensure_folder, list_documents, templates_folder,
)

from .excel_storage import InspectionPlan


IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff"})
IMAGE_FILETYPES = [("Images", " ".join(f"*{suffix}" for suffix in sorted(IMAGE_EXTENSIONS)))]
BUNDLED_IMAGES = Path(__file__).resolve().parents[1] / "assets" / "inspection_images"
STOCK_IMAGE_FOLDER = templates_folder() / "INSPECTION IMAGES"
SEED_MARKER = ".open-erp-inspection-images"


class ImageError(DocumentStoreError):
    """An inspection image could not be opened, rendered or filed."""


def image_files(folder: Path) -> list[Path]:
    return sorted(
        (path for path in list_documents(folder) if path.suffix.lower() in IMAGE_EXTENSIONS),
        key=lambda path: str(path).casefold(),
    )


def seed_stock_images(root: Path, *, before_seed: Callable[[], None] | None = None) -> Path:
    """Add new bundled images once, respecting replacements and deliberately deleted images."""
    try:
        folder = ensure_folder(root, STOCK_IMAGE_FOLDER)
        marker = folder / SEED_MARKER
        try:
            seeded = set(marker.read_text(encoding="utf-8").splitlines())
        except FileNotFoundError:
            seeded = set()
        if not BUNDLED_IMAGES.is_dir():
            raise ImageError(f"The bundled inspection images are missing:\n{BUNDLED_IMAGES}")
        for source in image_files(BUNDLED_IMAGES):
            relative = source.relative_to(BUNDLED_IMAGES)
            name = relative.as_posix()
            if name in seeded:
                continue
            if before_seed is not None:
                before_seed()
                before_seed = None
            destination = ensure_folder(folder, relative.parent.as_posix()) if relative.parent.parts else folder
            if not (destination / source.name).exists():
                copy_into_folder(source, destination)
            # Append rather than rewrite so another workstation's seed history is retained.
            with marker.open("a", encoding="utf-8") as handle:
                handle.write(name + "\n")
            seeded.add(name)
        return folder
    except (OSError, UnicodeError, DocumentStoreError) as error:
        raise ImageError(f"Could not prepare the stock image folder:\n{error}") from error


def stock_image_folder() -> Path:
    try:
        root = current_document_root()
    except DocumentRootNotConfigured:
        return BUNDLED_IMAGES
    return seed_stock_images(root)


def custom_image_folder(plan_folder: Path) -> Path:
    folder = Path(plan_folder)
    return folder if folder.name.casefold() == INSPECTION_PLAN_FOLDER.casefold() else folder / INSPECTION_PLAN_FOLDER


def _words(text: str) -> set[str]:
    words = {
        word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word
        for word in re.findall(r"[a-z0-9]+", text.casefold())
    }
    aliases = {
        "od": {"outside", "diameter"}, "id": {"inside", "bore", "hole"},
        "bore": {"inside"}, "hole": {"inside"}, "length": {"outside"},
        "thickness": {"outside"}, "diameter": {"od"},
    }
    return words | {alias for word in words for alias in aliases.get(word, ())}


def suggested_images(folder: Path, method: str, description: str) -> list[Path]:
    """Rank images within the method's category; the planner must still choose one."""
    def normalized(value: str) -> str:
        return "".join(character for character in value.casefold() if character.isalnum())

    if not method.strip():
        return []
    category = next(
        (path for path in folder.iterdir() if path.is_dir() and normalized(path.name) == normalized(method)),
        None,
    )
    if category is None:
        return []
    words = _words(description)
    return sorted(
        image_files(category),
        key=lambda path: (-len(words & _words(path.stem)), path.name.casefold()),
    )


def image_label(value: str) -> str:
    if not value:
        return "None"
    path = Path(value)
    return path.name if path.is_file() else f"Missing: {path.name}"


def render_image(path: str | Path, width: int, height: int) -> bytes:
    """Fit the first image frame to a pixel box, honoring EXIF orientation, as Tk-compatible PPM."""
    source = Path(path).resolve()
    if source.suffix.lower() not in IMAGE_EXTENSIONS:
        raise ImageError("Choose a PNG, JPEG, BMP, GIF or TIFF image.")
    if width < 1 or height < 1:
        raise ImageError("The image preview must have a positive width and height.")
    try:
        status = source.stat()
    except FileNotFoundError as error:
        raise ImageError(f"Image not found:\n{source}") from error
    except OSError as error:
        raise ImageError(f"Could not read image:\n{source}\n\n{error}") from error
    return _render_image(str(source), status.st_mtime_ns, status.st_size, width, height)


@lru_cache(maxsize=24)
def _render_image(path: str, modified: int, size: int, width: int, height: int) -> bytes:
    try:
        import fitz
    except ImportError as error:
        raise ImageError("Image previews require PyMuPDF. Install it with: python -m pip install pymupdf") from error
    try:
        with fitz.open(path) as document:
            if document.is_pdf or not len(document):
                raise ImageError(f"This file is not a supported image:\n{path}")
            page = document[0]
            scale = min(width / page.rect.width, height / page.rect.height)
            pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), colorspace=fitz.csRGB, alpha=False)
            return pixmap.tobytes("ppm")
    except (OSError, ValueError, RuntimeError, fitz.mupdf.FzErrorBase) as error:
        raise ImageError(f"Could not display image:\n{path}\n\n{error}") from error


def upload_image(source: str | Path, folder: Path) -> Path:
    """Validate and copy an upload immediately; never move, overwrite or delete an image."""
    render_image(source, 360, 240)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        return copy_into_folder(source, folder).path.resolve()
    except (OSError, DocumentStoreError) as error:
        raise ImageError(f"Could not upload the image:\n{error}") from error


def prepare_plan_images(plan: InspectionPlan, plan_folder: Path) -> InspectionPlan:
    """Keep stock/custom links; file outside images and retain missing links for repair."""
    if not any(characteristic.image for characteristic in plan.characteristics):
        return plan
    folder = custom_image_folder(plan_folder).resolve()
    try:
        stock = (current_document_root() / STOCK_IMAGE_FOLDER).resolve()
    except DocumentRootNotConfigured:
        stock = None

    def filed(value: str) -> str:
        if not value:
            return ""
        path = Path(value)
        if not path.is_absolute():
            path = plan_folder / path
        path = path.resolve()
        if not path.is_file() or path.is_relative_to(folder) or (stock and path.is_relative_to(stock)):
            return str(path)
        return str(upload_image(path, folder))

    return replace(
        plan,
        characteristics=[
            replace(characteristic, image=filed(characteristic.image))
            for characteristic in plan.characteristics
        ],
    )
