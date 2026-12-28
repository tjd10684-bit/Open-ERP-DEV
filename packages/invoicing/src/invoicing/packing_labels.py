"""62 mm square packing-label PDFs and PNG sets for Brother QL-800 / DK-2251 rolls.

Invoice packing labels and Shop Board job tags share one label layout.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import date
from io import BytesIO
import os
from pathlib import Path
import re
import shutil
import tempfile

from po_builder.po_model import PurchaseOrder, PurchaseOrderLineItem, release_reference
from qms_common.company_profile import CompanyProfile, load_company_profile, markup
from qms_common.documents import downloads_folder

from .invoice_model import Invoice


LABEL_SIZE_MM = 62
LABEL_DPI = 300
JOB_TAGS_FOLDER = "Open ERP - Job Tags"
LABEL_IMAGE = re.compile(r"Label \d{3,}\.png")


def copy_labels_to_downloads(invoice: Invoice, source: Path) -> Path:
    """Publish a complete, replaceable convenience copy; managed originals remain untouched."""
    parent = downloads_folder() / "Open ERP - Packing Slips"
    parent.mkdir(parents=True, exist_ok=True)
    identity = re.sub(r"[^A-Za-z0-9-]", "_", invoice.entity_id)
    destination = parent / f"{Path(default_labels_filename(invoice)).stem} - {identity}"
    if destination.exists() and (destination.is_symlink() or not destination.is_dir()):
        raise ValueError(f"The Downloads batch path is not a regular directory: {destination}")
    if destination.exists() and any(
        item.is_symlink() or not item.is_file()
        or not (LABEL_IMAGE.fullmatch(item.name) or item.name == "Packing Labels.pdf"
                or item.name.casefold() == "desktop.ini")
        for item in destination.iterdir()
    ):
        raise ValueError(f"The Downloads batch contains unrelated files; it was not replaced: {destination}")
    with tempfile.TemporaryDirectory(prefix=".packing-copy-", dir=parent) as temporary:
        staging = Path(temporary)
        batch = staging / "batch"
        batch.mkdir()
        if destination.exists():
            for item in destination.iterdir():
                if item.name.casefold() == "desktop.ini":
                    shutil.copy2(item, batch / item.name)
        if source.is_dir():
            for image in sorted(source.glob("Label *.png")):
                shutil.copy2(image, batch / image.name)
            pdf = source.parent / f"{source.name}.pdf"
        else:
            pdf = source
        shutil.copy2(pdf, batch / "Packing Labels.pdf")
        backup = staging / "previous"
        if destination.exists():
            os.replace(destination, backup)
        try:
            os.replace(batch, destination)
        except OSError:
            if backup.exists():
                os.replace(backup, destination)
            raise
    return destination


def generate_packing_images(
    invoice: Invoice, order: PurchaseOrder, output_path: str | Path,
    company: CompanyProfile | None = None,
) -> Path:
    """Save a replaceable label set beside a retained PDF used by Gather Documents."""
    return _publish_label_images(output_path, lambda pdf: generate_packing_labels(invoice, order, pdf, company))


def generate_job_tag_images(
    order: PurchaseOrder, line_id: str, quantity: int, output_path: str | Path | None = None,
    company: CompanyProfile | None = None,
) -> Path:
    """A finished job's tag as a replaceable label image set and PDF; Downloads\\Open ERP - Job Tags by default."""
    target = Path(output_path) if output_path is not None else job_tag_path(order, line_id)
    return _publish_label_images(target, lambda pdf: generate_job_tag(order, line_id, quantity, pdf, company))


def job_tag_path(order: PurchaseOrder, line_id: str) -> Path:
    number, line = _order_line(order, line_id)
    name = _safe_name(f"JOB TAG {_label_po_number(order.po_number, order)} LINE {number} {line.part_number}")
    return downloads_folder() / JOB_TAGS_FOLDER / f"{name}.png"


def write_label_images(pdf: Path, folder: Path) -> None:
    """Each page of a labels PDF as ``Label 001.png``, ``Label 002.png``... in ``folder``, at 300 DPI."""
    import fitz

    with fitz.open(pdf) as document:
        for index, page in enumerate(document, 1):
            page.get_pixmap(dpi=LABEL_DPI, alpha=False).save(str(folder / f"Label {index:03d}.png"))


def save_label_files(output_path: str | Path, pdf: Path, images: Sequence[Path]) -> Path:
    """Labels made elsewhere, such as by the Open ERP API, saved as ``generate_packing_images`` saves them."""
    if not images or not all(LABEL_IMAGE.fullmatch(image.name) for image in images):
        raise ValueError("The packing labels did not arrive as Label 001.png, Label 002.png...")

    def copy_images(_pdf: Path, folder: Path) -> None:
        for image in images:
            shutil.copy2(image, folder / image.name)

    return _publish_label_images(output_path, lambda staged: Path(shutil.copy2(pdf, staged)), copy_images)


def _publish_label_images(
    output_path: str | Path, write_pdf: Callable[[Path], Path],
    write_images: Callable[[Path, Path], None] = write_label_images,
) -> Path:
    target = Path(output_path)
    folder = target.with_suffix("")
    pdf_path = target.with_suffix(".pdf")
    if folder.exists() and (not folder.is_dir() or folder.is_symlink()):
        raise ValueError(f"The label image folder is not a regular directory: {folder}")
    if folder.exists() and any(
        item.is_symlink() or not item.is_file()
        or not (LABEL_IMAGE.fullmatch(item.name) or item.name.casefold() == "desktop.ini")
        for item in folder.iterdir()
    ):
        raise ValueError(f"The label folder contains other files. Choose another filename: {folder}")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".packing-labels-", dir=target.parent) as temporary:
        staging = Path(temporary)
        staged_pdf = write_pdf(staging / "labels.pdf")
        staged_images = staging / "images"
        staged_images.mkdir()
        if folder.exists():
            for item in folder.iterdir():
                if item.name.casefold() == "desktop.ini":
                    shutil.copy2(item, staged_images / item.name)
        write_images(staged_pdf, staged_images)
        backup = staging / "previous-images"
        if folder.exists():
            os.replace(folder, backup)
        try:
            os.replace(staged_images, folder)
            os.replace(staged_pdf, pdf_path)
        except OSError:
            if folder.exists():
                shutil.rmtree(folder)
            if backup.exists():
                os.replace(backup, folder)
            raise
    return folder


def default_labels_filename(invoice: Invoice) -> str:
    return f"PACKING LABELS {_safe_name(invoice.invoice_number.strip() or invoice.entity_id)}.pdf"


def _safe_name(text: str) -> str:
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", text).strip(". ")
    return re.sub(r"\s+", " ", text)


def _order_line(order: PurchaseOrder, line_id: str) -> tuple[int, PurchaseOrderLineItem]:
    for number, line in enumerate(order.line_items, 1):
        if line.entity_id == line_id:
            return number, line
    raise ValueError("This PO line no longer exists. Refresh the board.")


def _label_po_number(po_number: str, order: PurchaseOrder) -> str:
    return release_reference(po_number, order.release_number) if order.release_number else po_number


def _due_text(part_number: str, due_date: str) -> str:
    if not due_date.strip():
        return "-"
    try:
        parsed = date.fromisoformat(due_date)
    except ValueError as error:
        raise ValueError(f"PO line {part_number} has an invalid due date: {due_date}") from error
    return f"{parsed.month}/{parsed.day}/{parsed.year}"


def generate_job_tag(
    order: PurchaseOrder, line_id: str, quantity: int, output_path: str | Path,
    company: CompanyProfile | None = None,
) -> Path:
    """One packing label for a PO line, to tag a finished job before or after it is invoiced."""
    _number, line = _order_line(order, line_id)
    if not order.customer.strip() or not order.po_number.strip():
        raise ValueError("Customer and customer PO number are required for a job tag.")
    if not line.part_number.strip():
        raise ValueError("A job tag needs a part number.")
    if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity <= 0:
        raise ValueError("The tag quantity must be a positive whole number.")
    po_number = _label_po_number(order.po_number, order)
    row = (line.part_number, str(quantity), po_number, _due_text(line.part_number, line.due_date))
    return _draw_labels(order.customer, [row], output_path, company, f"Job Tag {po_number} {line.part_number}")


def generate_packing_labels(
    invoice: Invoice, order: PurchaseOrder, output_path: str | Path,
    company: CompanyProfile | None = None,
) -> Path:
    """One page per invoice line, using shipped quantity and the exact linked PO due date."""
    if not invoice.line_items:
        raise ValueError("Add at least one invoice line before generating packing labels.")
    if invoice.purchase_order_id != order.entity_id:
        raise ValueError("The selected purchase order does not belong to this invoice.")
    if not invoice.customer.strip() or not invoice.customer_po_number.strip():
        raise ValueError("Customer and customer PO number are required for packing labels.")
    po_lines = {line.entity_id: line for line in order.line_items}
    rows: list[tuple[str, str, str, str]] = []
    for line in invoice.line_items:
        source = po_lines.get(line.purchase_order_line_item_id)
        if source is None:
            raise ValueError(f"PO line for {line.part_number or '(blank part)'} no longer exists.")
        if not line.part_number.strip():
            raise ValueError("Every packing label needs a part number.")
        if not isinstance(line.quantity_shipped, int) or line.quantity_shipped <= 0:
            raise ValueError(f"Qty Shipped for {line.part_number} must be a positive whole number.")
        due = _due_text(line.part_number, source.due_date)
        rows.append((line.part_number, str(line.quantity_shipped),
                     _label_po_number(invoice.customer_po_number, order), due))
    return _draw_labels(invoice.customer, rows, output_path, company,
                        f"Packing Labels {invoice.invoice_number}".strip())


def _draw_labels(
    customer: str, rows: list[tuple[str, str, str, str]], output_path: str | Path,
    company: CompanyProfile | None, title: str,
) -> Path:
    """One 62 mm page per (part, quantity, PO, due date) row, headed by the customer name."""
    company = company if company is not None else load_company_profile()
    company.validate_print_settings()
    try:
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_CENTER
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.lib.utils import ImageReader
        from reportlab.pdfgen.canvas import Canvas
        from reportlab.platypus import Paragraph
    except ImportError as error:
        raise RuntimeError("Packing-label generation requires the reportlab package.") from error

    logo = None
    if company.logo:
        try:
            from PIL import Image, ImageChops

            with Image.open(BytesIO(company.logo)) as source:
                image = source.convert("RGBA")
                background = Image.new("RGBA", image.size, "white")
                background.alpha_composite(image)
                image = background.convert("RGB")
                bounds = ImageChops.difference(image, Image.new("RGB", image.size, "white")).getbbox()
                if bounds is not None:
                    image = image.crop(bounds)
                if company.packing_label_mode == "Monochrome":
                    image = image.convert("L")
                logo = ImageReader(image)
            logo.getSize()
        except (OSError, ValueError) as error:
            raise ValueError("The Company Profile logo could not be read. Re-select a PNG or JPEG logo.") from error

    destination = Path(output_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    size, margin = LABEL_SIZE_MM * mm, 3 * mm
    width = size - 2 * margin
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".pdf", delete=False) as stream:
            temporary = Path(stream.name)
        canvas = Canvas(str(temporary), pagesize=(size, size))
        canvas.setTitle(title)
        canvas.setAuthor(company.author)

        def text_box(text: str, x: float, y: float, w: float, h: float,
                     *, font_size: int = 10, accent: bool = False) -> None:
            for font in range(font_size, 5, -1):
                paragraph = Paragraph(markup(text), ParagraphStyle(
                    "Label", fontName="Helvetica-Bold", fontSize=font, leading=font * 1.1,
                    alignment=TA_CENTER,
                    textColor=(colors.HexColor(company.report_color)
                               if accent and company.packing_label_mode == "Color" else colors.black),
                    splitLongWords=True,
                ))
                _, height = paragraph.wrap(w, h)
                if height <= h:
                    paragraph.drawOn(canvas, x, y + (h - height) / 2)
                    return
            raise ValueError(f"Text is too long to fit a 62 mm packing label: {text!r}")

        for values in rows:
            text_box(customer, margin, size - 2 * mm - 7 * mm, width, 7 * mm,
                     font_size=14, accent=True)
            table_top = size - 9.5 * mm
            row_height = 6 * mm
            label_width = 19 * mm
            canvas.setStrokeColor(colors.black)
            canvas.setLineWidth(.4)
            for index, (heading, value) in enumerate(zip(("PART#", "QTY", "PO#", "DUE DATE"), values)):
                bottom = table_top - (index + 1) * row_height
                canvas.rect(margin, bottom, width, row_height)
                canvas.line(margin + label_width, bottom, margin + label_width, bottom + row_height)
                text_box(heading, margin + 1, bottom + 1, label_width - 2, row_height - 2, font_size=9)
                text_box(value, margin + label_width + 2, bottom + 1,
                         width - label_width - 4, row_height - 2, font_size=10)
            logo_height = table_top - 4 * row_height - margin - 1 * mm
            if logo is not None:
                canvas.drawImage(logo, margin, margin, width=width, height=logo_height,
                                 preserveAspectRatio=True, anchor="c", mask="auto")
            elif company.name.strip():
                text_box(company.name, margin, margin, width, logo_height, font_size=14)
            canvas.showPage()
        canvas.save()
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return destination
