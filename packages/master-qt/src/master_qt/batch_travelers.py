"""Create or update every ready traveler on a PO and write the traveler PDFs, skipping lines that need a person.

The server plans the batch; `BatchPlanDialog` is the Qt preview.
"""

from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel, QTableWidgetItem, QVBoxLayout, QWidget

from erp_api.client import ApiClient, RemoteProductionLookups
from job_traveler.folders import ensure_job_folder_by_id
from job_traveler.job_model import Job, JobTraveler
from job_traveler.po_review import CREATE, PDF_ONLY, SKIP, UPDATE, BatchLine, BatchPlan, ReviewStore
from job_traveler.report_generator import default_report_filename, generate_report, report_component_context
from part_builder.part_model import PartBuild
from po_builder.po_model import PurchaseOrder
from qms_common.database import DatabaseError
from qms_common.document_store import DocumentStoreError
from qms_common.inspection_documents import inspection_ready

from .generated_files import resolve_destination
from .requests import api_context
from .widgets import hint, table

FAILURES = (DatabaseError, DocumentStoreError, OSError, RuntimeError, ValueError)


@dataclass
class BatchResult:
    label: str
    done: str = ""
    pdfs: list[Path] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    error: str = ""


def obsolete_builds(client: ApiClient, build_id: str) -> list[PartBuild]:
    root = client.part_build(build_id)
    if root is None:
        raise ValueError("The selected part build no longer exists. Review the PO line and choose it again.")
    loaded: dict[str, PartBuild | None] = {root.entity_id: root}

    def load(entity_id: str) -> PartBuild | None:
        if entity_id not in loaded:
            loaded[entity_id] = client.part_build(entity_id)
        return loaded[entity_id]

    return [build for build, _quantity in root.component_requirements(load) if build.is_obsolete]


def sync_inspection(client: ApiClient, job: Job, traveler: JobTraveler, inspection_open: bool) -> tuple[str, bool]:
    """Bring the job's inspections up to date with its saved traveler: (what happened, whether all are ready).

    Parts without a saved inspection plan still get an inspection job, flagged as waiting for QC's plan.
    """
    if inspection_open:
        return "Inspection open. Close the job and Update Traveler to sync inspection.", False
    from master_front_end import module_registry

    try:
        with api_context(client):
            module_registry.set_api_client(client)
            path, note = module_registry._sync_traveler_inspection(job, traveler)
        return note, inspection_ready(path, note)
    except (RuntimeError, ValueError, OSError) as error:
        return f"Inspection not synced: {error}", False


def write_pdfs(client: ApiClient, job: Job, reference: str) -> tuple[list[Path], list[str]]:
    """Write the traveler PDF of `job` and of each of its component jobs into their job folders."""
    production = RemoteProductionLookups(client)
    company = client.company_profile()
    written: list[Path] = []
    problems: list[str] = []
    pending = [job]
    while pending:
        current = pending.pop(0)
        name = f"{current.part_number} Rev {current.revision or '-'}"
        try:
            travelers = production.travelers_for_job(current.entity_id)
            if len(travelers) != 1:
                raise ValueError("it needs exactly one saved traveler.")
            saved_job, traveler = production.require_current(travelers[0].entity_id)
            with api_context(client):
                target, error = resolve_destination(
                    lambda root: ensure_job_folder_by_id(root, saved_job.entity_id),
                    default_report_filename(traveler, reference), ".pdf",
                )
            if error:
                raise ValueError(f"the job folder is not available ({error}).")
            parent, rows = report_component_context(saved_job, production)
            written.append(generate_report(
                traveler, target, company, order_reference=reference,
                assembly_reference=parent, component_requirements=rows,
            ))
        except PermissionError:
            problems.append(f"{name}: PDF not written - it is open in another program. Close it and run again.")
        except FAILURES as error:
            problems.append(f"{name}: PDF not written - {error}")
        try:
            pending.extend(production.child_jobs(current.entity_id))
        except FAILURES as error:
            problems.append(f"{name}: component PDFs not written - {error}")
    return written, problems


def run_line(
    store: ReviewStore, client: ApiClient, plan: BatchPlan, index: int, *, inspection_open: bool = False,
) -> BatchResult:
    """Save the planned traveler, sync its inspection and write its PDFs; failures are reported, not raised."""
    order, item = plan.order, plan.lines[index]
    result = BatchResult(item.label)
    try:
        if not item.version or item.action == SKIP:
            raise ValueError("Review the line before running it.")
        if item.action in (CREATE, UPDATE):
            job, traveler = store.save_reviewed(
                order.entity_id, item.line_id, item.traveler_id, reviewed_version=item.version,
            )
            result.done = "Created" if item.action == CREATE else "Updated"
            note, synced = sync_inspection(client, job, traveler, inspection_open)
            if not synced:
                result.problems.append(note)
        elif item.action == PDF_ONLY and item.job is not None:
            if RemoteProductionLookups(client).source_version(order.entity_id, item.line_id) != item.version:
                raise ValueError("The PO, part build or traveler changed since preview. Refresh before printing.")
            job = item.job
            result.done = "Up to date"
        else:
            raise ValueError("No reviewed traveler is available for this line.")
        result.pdfs, problems = write_pdfs(client, job, order.display_number)
        result.problems.extend(problems)
    except FAILURES as error:
        result.error = str(error)
    return result


def summary_text(plan: list[BatchLine], results: list[BatchResult]) -> str:
    counts = {done: sum(result.done == done for result in results) for done in ("Created", "Updated", "Up to date")}
    skipped = [item for item in plan if item.action == SKIP]
    failed = [result for result in results if result.error]
    lines = [
        f"Created {counts['Created']}, updated {counts['Updated']}, already up to date {counts['Up to date']}, "
        f"skipped {len(skipped)}, failed {len(failed)}. PDFs written: {sum(len(result.pdfs) for result in results)}."
    ]
    if skipped:
        lines += ["", "Skipped (open the line in Job Builder):"] + [f"  {item.label} - {item.reason}" for item in skipped]
    if failed:
        lines += ["", "Failed:"] + [f"  {result.label} - {result.error}" for result in failed]
    problems = [f"  {result.label} - {problem}" for result in results for problem in result.problems]
    if problems:
        lines += ["", "Check:"] + problems
    return "\n".join(lines)


class BatchPlanDialog(QDialog):
    """Shows what the batch will do with each line, and why, before anything is saved."""

    def __init__(self, parent: QWidget | None, order: PurchaseOrder, plan: list[BatchLine]) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Batch Travelers + PDFs - PO {order.display_number}")
        self.resize(760, 420)
        layout = QVBoxLayout(self)
        ready = sum(item.action != SKIP for item in plan)
        layout.addWidget(hint(
            "Travelers are created or updated from the PO and part build, and each traveler PDF (with its "
            "component travelers) is written to its job folder, replacing any older copy. Skipped lines need "
            "a person - open them in Job Builder afterwards."
        ))
        self.lines = table(["PO Line", "Action", "Details"])
        self.lines.setRowCount(len(plan))
        for row, item in enumerate(plan):
            for column, value in enumerate((item.label, item.action, item.reason)):
                cell = QTableWidgetItem(value)
                cell.setToolTip(value)
                self.lines.setItem(row, column, cell)
        layout.addWidget(self.lines, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.run_button = buttons.addButton(f"Run {ready} Line(s)", QDialogButtonBox.ButtonRole.AcceptRole)
        self.run_button.setEnabled(ready > 0)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        if not ready:
            layout.addWidget(QLabel("Nothing on this PO can be done automatically."))
        layout.addWidget(buttons)
