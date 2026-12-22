"""Quality Builder's note that a phone scanned this job's material tag at the saw."""

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QHBoxLayout, QWidget

from erp_api.client import ApiClient
from inspection_front_end.document_folders import inspection_line_id
from inspection_front_end.stores import active
from material_certificates.job_links import JobCertificateLink
from material_certificates.labels import SCAN_PREFIX

from .requests import RequestOwner, api_context
from .widgets import ElidedLabel

CHECK_NAMES = {
    "traveler_current": "Traveler up to date",
    "certificate_registered": "Tag registered",
    "material_available": "Material available",
    "pdf_verified": "Certificate PDF verified",
    "version_current": "Reviewed version current",
}


def attached_when(stamp: str) -> str:
    try:
        return datetime.fromisoformat(stamp).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return stamp


def link_details(link: JobCertificateLink) -> str:
    checks = ", ".join(CHECK_NAMES.get(name, name) for name in link.checks_passed) or "none recorded"
    lines = (
        ("Certificate", link.cert_number), ("Supplier", link.supplier), ("Heat / Lot", link.heat_number),
        ("Material / Spec", " ".join(link.material.split())),
        ("Scanned by", f"{link.attached_by_name} ({link.attached_by_role.replace('_', ' ')})"),
        ("Scanned", attached_when(link.attached_at)), ("Checked", checks),
    )
    return "\n".join(f"{label}: {value}" for label, value in lines if value)


class PhoneTag(RequestOwner, QWidget):
    """One line saying who scanned this job's material tag on a phone, shown only when someone did.

    The scan lives on the server. The first time a job shows a scan that is not saved on it, `scanned`
    carries the same text a desktop scanner types into Scan Material Tag, so Use Tag and its confirmation
    are the only path into the workbook. Only the desktop writes the inspection workbook.
    """

    scanned = Signal(str)
    relevant = Signal(bool)

    def __init__(self, client: ApiClient | None) -> None:
        super().__init__()
        self.client = client
        self.path: Path | None = None
        self.workbook_certificate_id = ""
        self.link: JobCertificateLink | None = None
        self._offered = ""
        self._generation = 0
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.summary = ElidedLabel()
        self.summary.setAccessibleName("Phone Scan")
        layout.addWidget(self.summary)
        self.set_job(None, "")

    @property
    def on_job(self) -> bool:
        return self.link is not None and self.link.certificate_id == self.workbook_certificate_id

    def set_job(self, path: Path | None, workbook_certificate_id: str) -> None:
        self._generation += 1
        self.path = path
        self.workbook_certificate_id = workbook_certificate_id
        self.link = None
        self._offered = ""
        self._show(None, "")
        if path is not None and self.client is not None:
            self.refresh()

    def refresh(self) -> None:
        client, path = self.client, self.path
        if client is None or path is None:
            return
        self._generation += 1
        generation = self._generation

        def read():
            with api_context(client):
                record_id = inspection_line_id(path)
                return active().job_certificates.for_inspection_record(record_id) if record_id else None

        def show(link: JobCertificateLink | None) -> None:
            if generation == self._generation:
                self.link = link
                self._show(link, "")

        def failed(error: Exception) -> None:
            if generation == self._generation:
                self.link = None
                self._show(None, str(error))

        self.launch(read, show, failed, queue=True)

    def _show(self, link: JobCertificateLink | None, error: str) -> None:
        text, tip = "", ""
        if error:
            text, tip = "Phone scan unavailable", error
        elif link is not None:
            if self.on_job:
                state = "on this job"
            elif self.workbook_certificate_id:
                state = "press Use Tag to replace this job's"
            else:
                state = "press Use Tag to save it"
            text = (
                f"Phone scan {link.cert_number or 'certificate'}: {state} "
                f"({link.attached_by_name}, {attached_when(link.attached_at)})"
            )
            tip = link_details(link)
        self.summary.setText(text)
        self.summary.setToolTip(tip)
        self.setVisible(bool(text))
        self.relevant.emit(bool(text))
        if link is not None and not self.on_job and self._offered != link.certificate_id:
            self._offered = link.certificate_id
            self.scanned.emit(SCAN_PREFIX + link.certificate_id)
