"""PO-driven traveler review, version-checked saves and shop-floor documents."""

from dataclasses import dataclass
from pathlib import Path
from pathlib import PurePosixPath
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCompleter, QDialog, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMenu,
    QPushButton, QScrollArea, QSizePolicy, QTableWidgetItem, QTreeWidget, QTreeWidgetItem, QVBoxLayout,
    QInputDialog, QMessageBox, QWidget,
)

from master_front_end import __version__
from erp_api.client import ApiClient, RemoteCrystalBallStore, RemoteJobReviewStore, RemoteProductionLookups
from job_traveler.document_gathering import collect_documents
from job_traveler.folders import ensure_job_folder_by_id, job_target
from job_traveler.job_model import Job, JobTraveler, JobTree
from job_traveler.po_review import (
    BatchPlan, LineReview, OrderReview, ReviewStore, expected_header, needs_rebuild, review_stamp,
)
from job_traveler.report_generator import default_report_filename, generate_report, report_component_context
from job_traveler.stock_check import stock_status
from job_traveler.traveler_factory import validate_due_date
from part_builder.part_model import PartBuild
from po_builder.po_model import PurchaseOrder
from qms_common.database import DatabaseError
from qms_common.document_gathering import DocumentPart
from qms_common.document_store import (
    DOCUMENT_PACKETS_FOLDER, DocumentRootNotConfigured, DocumentRootUnavailable, DocumentStoreError,
    current_document_root, ensure_folder, is_system_file, sanitize_component,
)
from qms_common.part_stock import StockCounts, part_key as stock_key
from qms_common.pdf_packet import combine_pdfs
from qms_common.record_folders import JOB, move_record_folder, planned_move
from qms_common.session_core import DraftRecord, DraftStore, SessionSaveResult

from .date_field import date_input_dialog
from .batch_travelers import SKIP, BatchPlanDialog, obsolete_builds, run_line, summary_text, sync_inspection
from .document_panel import DocumentList, DocumentSource, DocumentStrip
from .editing import button
from .generated_files import (
    choose_destination, complete_generated_files, confirm_generated_replacement, resolve_destination,
)
from .pdf_packet import choose_packet
from .part_search import PartPicker
from .requests import RequestOwner, api_context
from .widgets import PO_CUSTOMER_FILTER, DrawerBox, RecordPicker, set_notice, set_style_property, table

COMPONENT_JOB_ROLE = Qt.ItemDataRole.UserRole + 1
COMPONENT_BASE_ROLE = Qt.ItemDataRole.UserRole + 2


@dataclass
class OrderSnapshot:
    """A PO's review, the shelf counts and the review of the line to show, read in one request."""

    review: OrderReview
    stock: StockCounts | None
    line_id: str = ""
    line: LineReview | None = None
    line_error: str = ""


@dataclass
class JobFolderPlan:
    root: Path | None = None
    target: PurePosixPath | None = None
    move: tuple[Path, Path] | None = None
    error: str = ""


def read_order(
    store: ReviewStore, stock_store, po_id: str, line_id: str = "", traveler_id: str | None = None,
) -> OrderSnapshot:
    review = store.review_order(po_id, target_id=line_id)
    line_id = review.selected_line_id or line_id
    lines = review.order.line_items
    if line_id and all(line.entity_id != line_id for line in lines):
        raise ValueError("The requested PO line no longer exists. Choose another line.")
    try:
        stock = stock_store.stock_counts()
    except (OSError, RuntimeError, ValueError):
        stock = None
    snapshot = OrderSnapshot(review, stock, line_id or (lines[0].entity_id if lines else ""))
    if snapshot.line_id:
        # A line that cannot be reviewed still leaves the PO's lines browsable, as in Tk.
        try:
            snapshot.line = store.review_line(po_id, snapshot.line_id, traveler_id)
        except (OSError, RuntimeError, ValueError) as error:
            snapshot.line_error = str(error)
    return snapshot


def quantity_text(value: float) -> str:
    return f"{value:g}"


def plan_job_folder_move(client: ApiClient, job: Job) -> JobFolderPlan:
    try:
        with api_context(client):
            root = current_document_root()
            target = job_target(root, job)
            return JobFolderPlan(root, target, planned_move(root, JOB, job.entity_id, target))
    except DocumentRootNotConfigured:
        return JobFolderPlan()
    except (DocumentRootUnavailable, DocumentStoreError, DatabaseError, OSError, RuntimeError, ValueError) as error:
        return JobFolderPlan(error=str(error))


def list_job_documents(client: ApiClient, job_id: str) -> DocumentList:
    if not job_id:
        return DocumentList([], "Save the traveler first, then add or drop job documents.")
    try:
        with api_context(client):
            folder = ensure_job_folder_by_id(current_document_root(), job_id)
        paths = sorted(
            (path for path in folder.iterdir() if path.is_file() and not is_system_file(path.name)),
            key=lambda path: path.name.casefold(),
        )
    except DocumentRootNotConfigured:
        return DocumentList(
            [], "Set up the document folder (Database > Document Folder...) to keep job documents.", True,
        )
    except (DocumentRootUnavailable, DocumentStoreError, DatabaseError, OSError) as error:
        return DocumentList([], f"Job documents are unavailable: {error}", True)
    if paths:
        return DocumentList(paths, f"{len(paths)} document(s) in {folder}")
    return DocumentList([], "No job documents on file - drop or add files here.", True)


def job_documents_folder(client: ApiClient, job_id: str) -> Path:
    with api_context(client):
        return ensure_job_folder_by_id(current_document_root(), job_id)


JOB_DOCUMENTS = DocumentSource(
    title="Job Documents", noun="document", add_label="Add Documents...",
    save_first="Save the traveler first.", listing=list_job_documents, folder=job_documents_folder,
    remove_question="Permanently delete these stored document copies from this job?",
    remove_note=(
        "This cannot be undone and affects the shared document folder on all computers. "
        "Original source files are left untouched."
    ),
    misplaced="The selected document is no longer a file in this job's folder.",
)


def current_output(
    production: RemoteProductionLookups, review: LineReview, line_id: str, component_id: str = "",
) -> tuple[Job, JobTraveler]:
    if not review.job or not review.traveler or review.changes or not review.build:
        raise ValueError("Create or update the traveler before printing.")
    po_id = review.order.entity_id
    job, traveler = production.require_current(review.traveler.entity_id)
    if (job.entity_id, job.purchase_order_id, job.purchase_order_line_item_id) != (
        review.job.entity_id, po_id, line_id,
    ):
        raise ValueError("The selected PO line changed. Refresh before printing.")
    if component_id:
        choices = production.travelers_for_job(component_id)
        if len(choices) != 1:
            raise ValueError("Update the assembly before printing this component traveler.")
        job, traveler = production.require_current(choices[0].entity_id)
        root = production.top_level_job(job.entity_id)
        if job.entity_id != component_id or not job.parent_job_id or not root or root.entity_id != review.job.entity_id:
            raise ValueError("The selected component changed. Refresh the assembly before printing.")
    if production.source_version(po_id, line_id) != review.version:
        raise ValueError("The PO, part build or traveler changed since review. Refresh before printing.")
    return job, traveler


class JobBuilderPage(RequestOwner, QScrollArea):
    changed = Signal()
    session_key = "job_traveler.job"
    # session_restore asks before replacing staged component edits, so the shell does not ask again.
    confirms_draft_restore = True

    def __init__(self, client: ApiClient | None = None, *, stock_allowed: bool = False,
                 initial_line: tuple[str, str] | None = None) -> None:
        super().__init__()
        self.client = client
        self.stock_allowed = stock_allowed
        self.inspection_open = lambda: False
        self.store = RemoteJobReviewStore(client) if client is not None else None
        self.stock_store = RemoteCrystalBallStore(client) if client is not None else None
        self.order: PurchaseOrder | None = None
        self.line_id = ""
        self.line_review: LineReview | None = None
        self.traveler = JobTraveler()
        self.job_tree: JobTree | None = None
        self._due_date_overrides: dict[tuple[str, ...], str] = {}
        self._received_overrides: dict[tuple[str, ...], bool] = {}
        self._pending_draft_restore: tuple[dict[str, Any], DraftRecord | None] | None = None
        self._saved_draft_snapshot: dict[str, Any] | None = None
        self._obsolete_part_approvals: set[tuple[str, str]] = set()
        self.stock_counts: StockCounts | None = None
        self.summaries: dict[str, str] = {}
        self.actions = {
            "Create Traveler": button("Create Traveler", self.save_traveler),
            "Generate PDF": button("Generate PDF", self.generate_pdf),
            "Traveler Packet...": button("Traveler Packet...", self.traveler_packet),
            "Component PDF...": button("Component PDF...", lambda: self.generate_pdf(component=True)),
            "Update Stock...": button("Update Stock...", self.update_stock),
        }
        self._filling_lines = False
        self.setWidgetResizable(True)
        self.setFrameShape(QScrollArea.Shape.NoFrame)

        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        toolbar = QHBoxLayout()
        toolbar.addWidget(QLabel("Find PO"))
        self.find_po = QLineEdit()
        self.find_po.setAccessibleName("Find PO")
        self.find_po.setPlaceholderText("PO number or customer")
        self.find_po.setFixedWidth(240)
        self.find_po.setEnabled(False)
        self.find_po.setAcceptDrops(False)
        self.completer = QCompleter([], self)
        self.completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.completer.setFilterMode(Qt.MatchFlag.MatchContains)
        self.completer.activated.connect(self._found_po)
        self.find_po.setCompleter(self.completer)
        toolbar.addWidget(self.find_po)
        self.choose_button = QPushButton("Choose PO...")
        self.choose_button.clicked.connect(self.choose_po)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        toolbar.addWidget(self.choose_button)
        toolbar.addWidget(self.refresh_button)
        toolbar.addStretch()
        layout.addLayout(toolbar)
        self.file_label = self.hint("Select a PO to review its lines.")
        layout.addWidget(self.file_label)

        self.notice = self.hint(
            "Review the selected PO line, then create or update its traveler."
            if client is not None else "No workspace connected. Job Builder layout only."
        )
        layout.addWidget(self.notice)

        lines_group = QGroupBox("PO Lines - select a line to review")
        lines_layout = QVBoxLayout(lines_group)
        lines_layout.setContentsMargins(12, 18, 12, 12)
        self.po_lines = table(["Part #", "Revision", "Qty", "Due Date", "Stock", "Traveler"])
        self.po_lines.setFixedHeight(150)
        self.po_lines.setAcceptDrops(False)
        self.po_lines.itemSelectionChanged.connect(self._line_selected)
        self.po_lines.cellDoubleClicked.connect(lambda _row, _column: self._retry_line())
        lines_layout.addWidget(self.po_lines)
        batch_row = QHBoxLayout()
        self.batch_button = QPushButton("Batch Travelers + PDFs...")
        self.batch_button.setToolTip(
            "Create or update the traveler of every ready line on this PO and write their PDFs. "
            "Shows what will happen to each line first."
        )
        self.batch_button.clicked.connect(self.batch_travelers)
        batch_row.addWidget(self.batch_button)
        batch_row.addStretch()
        lines_layout.addLayout(batch_row)
        layout.addWidget(lines_group)

        info = QWidget()
        grid = QGridLayout(info)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        self.fields: dict[str, QLineEdit] = {}
        for index, (key, label) in enumerate((
            ("po_number", "PO #"), ("customer", "Customer"), ("part_number", "Part #"),
            ("revision", "Revision"), ("quantity", "Quantity"), ("due_date", "Due Date"),
        )):
            row, column = divmod(index, 2)
            self.fields[key] = self.field(label)
            self.fields[key].setAcceptDrops(False)
            grid.addWidget(QLabel(label), row, column * 2)
            grid.addWidget(self.fields[key], row, column * 2 + 1)
        self.part_build_label = self.hint("")
        grid.addWidget(self.part_build_label, 3, 0, 1, 3)
        self.relink = QPushButton("Relink Part Build...")
        self.relink.clicked.connect(self.relink_build)
        self.relink.hide()
        grid.addWidget(self.relink, 3, 3, Qt.AlignmentFlag.AlignRight)
        self.stock_label = QLabel("")
        self.stock_label.setWordWrap(True)
        grid.addWidget(self.stock_label, 4, 0, 1, 3)
        grid.addWidget(self.actions["Update Stock..."], 4, 3, Qt.AlignmentFlag.AlignRight)
        self.job_info = DrawerBox("Job Info", info, key="job_builder/job_info")
        self.job_info.setToolTip("Read-only: these details come from the selected PO line. Change them in PO Builder.")
        layout.addWidget(self.job_info)

        documents_strip = DocumentStrip(client, JOB_DOCUMENTS, drop_area=body)
        self.documents = documents_strip.panel
        layout.addWidget(documents_strip)

        self.review_status = self.hint("Select a PO line.")
        layout.addWidget(self.review_status)

        components = QWidget()
        components_layout = QVBoxLayout(components)
        components_layout.setContentsMargins(0, 0, 0, 0)
        self.components = QTreeWidget()
        self.components.setHeaderLabels(["Type", "Part / Requirement", "Rev", "Required Qty", "Due Date", "Readiness"])
        self.components.setMinimumHeight(140)
        self.components.setAcceptDrops(False)
        self.components.header().setStretchLastSection(False)
        self.components.header().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.components.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        components_layout.addWidget(self.components)
        self.components.itemDoubleClicked.connect(self.edit_component)
        component_actions = QHBoxLayout()
        self.component_readiness = self.hint("")
        component_actions.addWidget(self.component_readiness, 1)
        component_actions.addWidget(self.actions["Component PDF..."])
        components_layout.addLayout(component_actions)
        self.component_group = DrawerBox("Assembly Components", components, key="job_builder/components")
        self.component_group.hide()
        layout.addWidget(self.component_group)

        actions = QHBoxLayout()
        for name in ("Create Traveler", "Generate PDF", "Traveler Packet..."):
            actions.addWidget(self.actions[name])
        actions.addStretch()
        layout.addLayout(actions)
        self.components.itemSelectionChanged.connect(self._update_output_actions)

        steps_group = QGroupBox("Operation Review")
        steps_layout = QVBoxLayout(steps_group)
        steps_layout.setContentsMargins(12, 18, 12, 12)
        self.steps = table(["Step", "Op Type", "Description", "Value Add"])
        self.steps.setMinimumHeight(180)
        self.steps.setAcceptDrops(False)
        self.steps.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        steps_header = self.steps.horizontalHeader()
        for column in (0, 1, 3):
            steps_header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        steps_layout.addWidget(self.steps)
        layout.addWidget(steps_group, 1)
        self.setWidget(body)
        self._set_busy(False)

        if client is not None:
            self.load_initial_order(initial_line)

    def ribbon_menu(self) -> QMenu:
        menu = QMenu("Job Builder", self)
        if self.client is not None:
            menu.addAction("Resume Draft...", self.resume_draft)
            menu.addSeparator()
        menu.addAction("(No additional settings yet)").setEnabled(False)
        return menu

    def load_initial_order(self, target: tuple[str, str] | None) -> None:
        if self.store is None or self.busy:
            return
        store, stock_store = self.store, self.stock_store

        def read() -> tuple[list[dict[str, str]], OrderSnapshot | None]:
            summaries = store.production_order_summaries()
            po_id, line_id = target or (store.newest_order_id(), "")
            return summaries, read_order(store, stock_store, po_id, line_id) if po_id else None

        self._start("Loading purchase orders...", read, self._initial_order_loaded)

    def _initial_order_loaded(self, result: tuple[list[dict[str, str]], OrderSnapshot | None]) -> None:
        summaries, snapshot = result
        self._set_summaries(summaries)
        self._set_busy(False)
        if snapshot is None:
            self.set_status("No open purchase orders. Choose a PO when one is saved.", "hint")
        else:
            self.show_order(snapshot)

    def choose_po(self) -> None:
        if self.store is None or self.busy:
            return
        self._start("Loading open purchase orders...", self.store.production_order_summaries, self._show_picker)

    def _show_picker(self, summaries: list[dict[str, str]]) -> None:
        self._set_summaries(summaries)
        self._set_busy(False)
        self.set_status("Choose a PO to review its lines.", "hint")
        selected = RecordPicker(self, summaries, title="Choose PO for Traveler Review", columns=(
            ("PO / Release", "display_number"), ("Customer", "customer"), ("Received", "date_received"),
            ("Type", "order_type"),
        ), **PO_CUSTOMER_FILTER).choose()
        if selected is not None:
            self.load_order(selected)

    def refresh(self) -> None:
        if self.order is None:
            self.choose_po()
        else:
            traveler_id = self.traveler.entity_id if self.line_review is not None and self.line_review.job else None
            self.load_order(self.order.entity_id, self.line_id, traveler_id)

    def load_order(self, po_id: str, line_id: str = "", traveler_id: str | None = None) -> None:
        if self.store is None or self.busy:
            return
        if self.has_unsaved_changes() and not self._confirm_discard_component_edits():
            return
        store, stock_store = self.store, self.stock_store
        self._start(
            "Loading purchase order...", lambda: read_order(store, stock_store, po_id, line_id, traveler_id),
            self._order_loaded,
        )

    def _order_loaded(self, snapshot: OrderSnapshot) -> None:
        self._set_busy(False)
        self.show_order(snapshot)
        if self._pending_draft_restore is not None:
            self._apply_pending_draft_restore()

    def show_order(self, snapshot: OrderSnapshot) -> None:
        review = snapshot.review
        order = review.order
        self.order = order
        self.stock_counts = snapshot.stock
        self.find_po.setText(order.display_number)
        self._filling_lines = True
        try:
            self.po_lines.clearSelection()
            self.po_lines.setRowCount(len(order.line_items))
            for row, line in enumerate(order.line_items):
                status = self._stock(order.customer, line.part_number, line.revision, line.quantity)
                traveler = (
                    "OUT OF SYNC" if line.entity_id in review.out_of_sync
                    else "Saved traveler" if line.entity_id in review.covered_lines else "Not created"
                )
                values = (
                    line.part_number, line.revision, str(line.quantity), line.due_date,
                    status.column_text if status else "-", traveler,
                )
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setData(Qt.ItemDataRole.UserRole, line.entity_id)
                    self.po_lines.setItem(row, column, item)
                if line.entity_id == snapshot.line_id:
                    self.po_lines.selectRow(row)
        finally:
            self._filling_lines = False
        self.clear_review()
        self.line_id = snapshot.line_id
        if snapshot.line is not None:
            self.show_line(snapshot.line, snapshot.line_id, review.component_job_id)
        elif snapshot.line_error:
            self._show_header(snapshot.line_id)
            self.set_status(snapshot.line_error, "warning")
        else:
            self.set_status("This PO has no lines.", "hint")

    def review_line(self, line_id: str, traveler_id: str | None = None, reviewed_version: str | None = None) -> None:
        if self.store is None or self.order is None or self.busy:
            return
        if self.has_unsaved_changes() and not self._confirm_discard_component_edits():
            self._restore_line_selection()
            return
        store, po_id = self.store, self.order.entity_id
        self.clear_review()
        self.line_id = line_id
        self._show_header(line_id)
        self._start(
            "Reviewing PO line...",
            lambda: store.review_line(po_id, line_id, traveler_id, reviewed_version=reviewed_version),
            lambda review: self._line_loaded(review, line_id),
        )

    def _line_loaded(self, review: LineReview, line_id: str) -> None:
        self._set_busy(False)
        if line_id == self.line_id:
            self.show_line(review, line_id)

    def show_line(self, review: LineReview, line_id: str, component_job_id: str = "") -> None:
        self.order = review.order
        self.line_id = line_id
        self._show_header(line_id)
        if review.job is None and len(review.choices) > 1:
            self._choose_traveler(review, line_id)
            return
        self.line_review = review
        self.documents.set_record(review.job.entity_id if review.job else "")
        if review.choices:
            if review.job is None or review.traveler is None:
                self.set_status("The saved job/traveler is no longer available.", "warning")
                return
            self.traveler = review.traveler
            self.actions["Create Traveler"].setText("Update Traveler")
            self.file_label.setText(f"Saved traveler [{review.traveler.entity_id[:8]}]")
            self.part_build_label.setText("Showing saved operation instructions.")
            if review.changes:
                self.set_status(
                    "OUT OF SYNC: " + ", ".join(review.changes)
                    + ". Update the traveler before printing.", "warning",
                )
            else:
                self.set_status("Saved traveler matches the PO.", "hint")
        elif review.tree is None:
            self._show_relink(review)
            return
        else:
            self.traveler = review.tree.traveler
            self.file_label.setText("Preview only - traveler not created")
            self.part_build_label.setText("Preview from the linked part build; browsing does not save it.")
            self.set_status("Review the preview, then choose Create Traveler.", "hint")
        if review.build is None:
            self._show_relink(review)
        self.job_tree = review.tree
        self._show_steps()
        self._show_components(component_job_id)
        if component_job_id and not self._selected_component_id():
            self.set_status("This component is no longer in the assembly. Review the changes.", "warning")
        self._set_busy(False)

    def save_traveler(self) -> None:
        review = self.line_review
        if not review or not review.tree or not self.store or self.busy:
            return
        traveler_id = review.traveler.entity_id if review.traveler else None
        line_id = self.line_id
        line = next((item for item in review.order.line_items if item.entity_id == line_id), None)
        if line is None:
            self.set_status("The selected PO line no longer exists. Refresh and review it again.", "warning")
            return
        due_date_overrides = dict(self._due_date_overrides)
        received_overrides = dict(self._received_overrides)
        rebuild = (
            traveler_id is None or review.job is None or review.traveler is None
            or needs_rebuild(line, review.job, review.traveler)
        )
        if rebuild:
            if review.build is None or self.client is None:
                self.set_status("The linked part build is unavailable. Relink it before saving.", "warning")
                return
            client, build_id = self.client, review.build.entity_id
            self._start(
                "Checking the linked part and its components...",
                lambda: obsolete_builds(client, build_id),
                lambda builds: self._continue_saving_traveler(
                    review, traveler_id, line_id, due_date_overrides, received_overrides, rebuild, builds,
                ),
            )
            return
        self._continue_saving_traveler(
            review, traveler_id, line_id, due_date_overrides, received_overrides, rebuild, [],
        )

    def _continue_saving_traveler(
        self, review: LineReview, traveler_id: str | None, line_id: str,
        due_date_overrides: dict[tuple[str, ...], str], received_overrides: dict[tuple[str, ...], bool],
        rebuild: bool, obsolete: list[PartBuild],
    ) -> None:
        self._set_busy(False)
        if self.line_review is not review or self.line_id != line_id:
            return
        if rebuild and not self._confirm_obsolete_part_use(obsolete):
            self.set_status("Traveler update cancelled.", "hint")
            return
        if traveler_id:
            changes = ", ".join(review.changes) or "Update the saved traveler from the reviewed PO and part build."
            if QMessageBox.question(
                self, "Update Traveler",
                f"{changes}\n\n"
                + ("The part/revision changed. Operation instructions will be rebuilt from the linked build."
                   if rebuild else "Saved operation instructions will be preserved.")
                + "\n\nPreviously generated PDFs are not rewritten. Generate a fresh report/packet afterward.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return
        removed_components: list[str] = []
        if review.tree is not None:
            nodes = [review.tree]
            while nodes:
                node = nodes.pop()
                removed_components.extend(node.removed_job_ids)
                nodes.extend(node.children)
        if removed_components and QMessageBox.question(
            self, "Remove Obsolete Component Jobs",
            f"The current BOM removes {len(removed_components)} saved component job(s).\n\n"
            "Their travelers and Shop Board routes will be removed. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        client = self.client
        if client is None:
            return
        po_id = review.order.entity_id
        inspection_open = self.inspection_open()

        def write():
            job, traveler = self.store.save_reviewed(
                po_id, line_id, traveler_id, reviewed_version=review.version,
                due_date_overrides=due_date_overrides or None,
                received_overrides=received_overrides or None,
                allow_component_removal=bool(removed_components),
            )
            note, _synced = sync_inspection(client, job, traveler, inspection_open)
            folder_plan = plan_job_folder_move(client, job) if traveler_id else None
            return job, traveler, note, folder_plan

        def saved(result):
            job, traveler, note, folder_plan = result
            self._set_busy(False)
            self._clear_component_edits()
            self.notice.setText(f"Traveler saved. {note}")
            self.changed.emit()
            if folder_plan is not None:
                self._offer_job_folder_move(
                    job, folder_plan, lambda: self.load_order(po_id, line_id, traveler.entity_id),
                )
            else:
                self.load_order(po_id, line_id, traveler.entity_id)

        self._start("Saving reviewed traveler...", write, saved)

    def batch_travelers(self) -> None:
        store, client, order = self.store, self.client, self.order
        if store is None or client is None or order is None or self.busy:
            return
        if self.has_unsaved_changes():
            if not self._confirm_discard_component_edits():
                return
            self._show_components(self._selected_component_id())
            self._update_output_actions()
        self._start(
            "Checking every line on this PO...", lambda: store.review_batch(order.entity_id), self._batch_planned,
        )

    def _batch_planned(self, plan: BatchPlan) -> None:
        self._set_busy(False)
        store, client = self.store, self.client
        if store is None or client is None:
            return
        if BatchPlanDialog(self, plan.order, plan.lines).exec() != QDialog.DialogCode.Accepted:
            self._restore_component_status()
            return
        work = [i for i, item in enumerate(plan.lines) if item.action != SKIP]
        results = []
        inspection_open = self.inspection_open()

        def step(index: int) -> None:
            if index == len(work):
                self._batch_finished(plan.order, plan.lines, results)
                return
            line_index = work[index]

            def done(result) -> None:
                results.append(result)
                self._set_busy(False)
                step(index + 1)

            self._start(
                f"Batch {index + 1} of {len(work)}: {plan.lines[line_index].label}...",
                lambda: run_line(store, client, plan, line_index, inspection_open=inspection_open), done,
            )

        step(0)

    def _batch_finished(self, order: PurchaseOrder, plan, results) -> None:
        text = summary_text(plan, results)
        self.notice.setText(text.splitlines()[0])
        if any(result.done in ("Created", "Updated") for result in results):
            self.changed.emit()
        selected = self.line_id if any(line.entity_id == self.line_id for line in order.line_items) else ""
        self.load_order(order.entity_id, selected)
        pdfs = [path for result in results for path in result.pdfs]
        if pdfs:
            copies = complete_generated_files(
                self, "Batch Travelers + PDFs", pdfs, downloads_subfolder="Open ERP - Travelers",
                erp_message="ERP copies were saved in each job's folder.", details=text,
            )
            if copies is not None:
                return
        QMessageBox.information(self, "Batch Travelers + PDFs", text)

    def _confirm_obsolete_part_use(self, builds: list[PartBuild]) -> bool:
        for build in builds:
            key = (build.entity_id, build.status_changed_at)
            if key in self._obsolete_part_approvals:
                continue
            answer = QMessageBox.question(
                self, "Obsolete Part",
                f"{build.part_number} Rev {build.revision or '-'} is OBSOLETE.\n\n"
                f"{build.status_reason or 'No reason recorded.'}\n\n"
                "Use this obsolete part for new work anyway? It will remain obsolete.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return False
            self._obsolete_part_approvals.add(key)
        return True

    def _offer_job_folder_move(self, job: Job, plan: JobFolderPlan, finished) -> None:
        if plan.error:
            message = f"Traveler saved, but its document folder could not be checked for a move:\n{plan.error}"
            self.notice.setText(message)
            QMessageBox.warning(self, "Update Traveler", message)
            finished()
            return
        if plan.move is None or plan.root is None or plan.target is None:
            finished()
            return
        current, destination = plan.move
        if QMessageBox.question(
            self, "Update Traveler",
            "This record's folder no longer matches its details.\n\n"
            f"Rename\n{current}\nto\n{destination}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            finished()
            return
        client = self.client
        if client is None:
            finished()
            return

        def move_folder() -> Path:
            with api_context(client):
                return move_record_folder(plan.root, JOB, job.entity_id, plan.target)

        def moved(folder: Path) -> None:
            self._set_busy(False)
            self.notice.setText(f"Traveler saved and its document folder moved to {folder}.")
            finished()

        def move_failed(error: Exception) -> None:
            self._set_busy(False)
            message = f"Traveler saved, but its document folder was not moved:\n{error}"
            self.notice.setText(message)
            QMessageBox.warning(self, "Update Traveler", message)
            finished()

        self.set_status("Moving the job document folder...", "hint")
        self._set_busy(True)
        self.launch(move_folder, moved, move_failed)

    def _selected_component_id(self) -> str:
        selected = self.components.selectedItems()
        return (selected[0].data(0, COMPONENT_JOB_ROLE) or "") if selected else ""

    def _update_output_actions(self, busy: bool = False) -> None:
        review = self.line_review
        ready = bool(
            self.client and not busy and not self.busy and review and review.job and review.traveler
            and review.build and not review.changes and not self.has_unsaved_changes()
        )
        self.actions["Generate PDF"].setEnabled(ready)
        self.actions["Traveler Packet..."].setEnabled(ready)
        self.actions["Component PDF..."].setEnabled(ready and bool(self._selected_component_id()))

    def generate_pdf(self, *, component: bool = False) -> None:
        client, review, line_id = self.client, self.line_review, self.line_id
        if not client or not review or self.busy:
            return
        component_id = self._selected_component_id() if component else ""
        if component and not component_id:
            self.set_status("Select a manufactured component first.", "warning")
            return
        production = RemoteProductionLookups(client)
        reference = review.order.display_number
        title = "Component Traveler PDF" if component else "Traveler PDF"

        def prepare():
            job, traveler = current_output(production, review, line_id, component_id)
            with api_context(client):
                destination = resolve_destination(
                    lambda root: ensure_job_folder_by_id(root, job.entity_id),
                    default_report_filename(traveler, reference), ".pdf",
                )
            return job, destination

        def choose(result):
            self._set_busy(False)
            self.set_status("Saved traveler matches the PO.", "hint")
            job, destination = result
            choice = choose_destination(self, f"Generate {title}", destination, extension=".pdf", filter="PDF (*.pdf)")
            if not choice:
                return
            target, managed = choice
            if target.suffix.lower() != ".pdf":
                self.set_status("Choose a filename with a .pdf extension.", "warning")
                return
            if not confirm_generated_replacement(self, f"Replace {title}", [target]):
                return

            def write():
                company = client.company_profile()
                parent, rows = report_component_context(job, production)
                _, traveler = current_output(production, review, line_id, component_id)
                return generate_report(
                    traveler, target, company, order_reference=reference,
                    assembly_reference=parent, component_requirements=rows,
                )

            def written(path: Path):
                self._set_busy(False)
                self.set_status(f"Saved {title}: {path}", "hint")
                complete_generated_files(
                    self, f"{title} Generated", [path], downloads_subfolder="Open ERP - Travelers",
                    erp_message=f"ERP copy saved: {path}" if managed else f"Saved outside ERP: {path}",
                )

            self._start(f"Generating {title}...", write, written)

        self._start("Checking saved traveler...", prepare, choose)

    def traveler_packet(self) -> None:
        client, review, line_id = self.client, self.line_review, self.line_id
        if not client or not review or self.busy:
            return
        production = RemoteProductionLookups(client)

        def gather():
            job, traveler = current_output(production, review, line_id)
            with api_context(client):
                root = current_document_root().resolve()
                part = DocumentPart(job.part_number, job.revision, line_id, job.part_build_id)
                found = collect_documents(root, job.customer, [part], review.order.entity_id)
                filename = default_report_filename(traveler, review.order.display_number)
                if not any(path.name.casefold() == filename.casefold() for path in found.paths):
                    found.warnings.append(
                        "No saved PDF for this traveler was found. Use Generate PDF to save it "
                        "in the ERP job folder, then gather documents again."
                    )
                folder = ensure_job_folder_by_id(root, job.entity_id).resolve()
                packets = ensure_folder(root, (folder.relative_to(root) / DOCUMENT_PACKETS_FOLDER).as_posix())
                suggested = packets / f"{sanitize_component(job.part_number)} TRAVELER PACKET.pdf"
                return found, found.unique_documents(), suggested

        def choose(result):
            self._set_busy(False)
            self.set_status("Saved traveler matches the PO.", "hint")
            found, documents, suggested = result
            choice = choose_packet(self, "Traveler Packet", found, documents, suggested)
            if not choice:
                return
            selected, target = choice

            def write():
                current_output(production, review, line_id)
                return combine_pdfs(selected, target, protected_paths=found.paths)

            def written(path: Path):
                self._set_busy(False)
                self.set_status(f"Saved traveler packet: {path}", "hint")
                complete_generated_files(
                    self, "Traveler Packet", [path], downloads_subfolder="Open ERP - Document Packets",
                    erp_message=f"Saved packet: {path}", open_output=True,
                )

            self._start("Combining traveler documents...", write, written)

        self._start("Gathering traveler documents...", gather, choose)

    def edit_component(self, item, _column: int) -> None:
        if self.busy:
            return
        kind, path = item.data(0, Qt.ItemDataRole.UserRole)
        key = tuple(path)
        if kind == "Purchased":
            current = self._received_overrides.get(key, item.text(5) == "Received")
            value = not current
            if value == item.data(0, COMPONENT_BASE_ROLE):
                self._received_overrides.pop(key, None)
            else:
                self._received_overrides[key] = value
        else:
            value = date_input_dialog(self, "Component Due Date", item.text(4))
            if value is None:
                return
            try:
                due_date = validate_due_date(value)
            except ValueError as error:
                QMessageBox.warning(self, "Component Due Date", str(error))
                return
            if due_date == item.data(0, COMPONENT_BASE_ROLE):
                self._due_date_overrides.pop(key, None)
            else:
                self._due_date_overrides[key] = due_date
        self._saved_draft_snapshot = None
        self._show_components(self._selected_component_id())
        self._update_output_actions()
        if self.has_unsaved_changes():
            self.set_status("Unsaved component changes. Save with Create / Update Traveler before printing.", "warning")
        else:
            self._restore_component_status()

    def relink_build(self) -> None:
        review = self.line_review
        if self.busy or not review or not review.relink_candidates:
            return
        key = PartPicker(
            self, review.relink_candidates, title="Relink Part Build", action="Save Link",
            customer=review.order.customer, active_only=True,
        ).choose()
        if key:
            if self.has_unsaved_changes() and not self._confirm_discard_component_edits():
                return
            po_id, line_id = review.order.entity_id, self.line_id
            self._start("Saving build link...",
                        lambda: self.store.relink_build(po_id, line_id, key, reviewed_version=review.version),
                        lambda _: self.load_order(po_id, line_id))

    def has_unsaved_changes(self) -> bool:
        return bool(self._due_date_overrides or self._received_overrides)

    def session_title(self) -> str:
        part = self.fields["part_number"].text().strip() or "component edits"
        po_number = self.fields["po_number"].text().strip()
        return f"Job Builder - {part}" + (f" ({po_number})" if po_number else "")

    def session_draft(self) -> dict[str, Any]:
        review = self.line_review
        if not self.has_unsaved_changes() or review is None or self.order is None:
            raise ValueError("There are no staged Job Builder component changes to keep.")
        selected = self.components.selectedItems()
        selection = ""
        if selected:
            data = selected[0].data(0, Qt.ItemDataRole.UserRole)
            if data:
                kind, path = data
                selection = ("job:" if kind == "Manufactured" else "req:") + "/".join(path)
        return {
            "po_id": self.order.entity_id,
            "line_id": self.line_id,
            "traveler_id": review.traveler.entity_id if review.traveler else "",
            "component_edits": {
                "version": review.version,
                "dates": [{"path": list(path), "value": value} for path, value in self._due_date_overrides.items()],
                "receipts": [{"path": list(path), "value": value} for path, value in self._received_overrides.items()],
            },
            "component_selection": selection,
        }

    def save_session_draft(self) -> Path | None:
        if not self.has_unsaved_changes():
            return None
        draft = self.session_draft()
        result = SessionSaveResult(
            self.session_key, self.session_title(), "draft",
            "Staged component edits were saved for recovery.", draft,
        )
        path = DraftStore().save("job_traveler", result, __version__)
        self._saved_draft_snapshot = draft
        self.notice.setText(f"Component draft saved locally: {path.name}")
        return path

    def confirm_close(self) -> bool:
        if self.busy:
            return False
        if not self.has_unsaved_changes() or self._saved_draft_snapshot == self.session_draft():
            return True
        prompt = QMessageBox(self)
        prompt.setWindowTitle("Unsaved Component Changes")
        prompt.setText("Keep the staged component changes as a draft before closing?")
        save_button = prompt.addButton("Save Draft", QMessageBox.ButtonRole.AcceptRole)
        discard_button = prompt.addButton("Discard", QMessageBox.ButtonRole.DestructiveRole)
        prompt.addButton(QMessageBox.StandardButton.Cancel)
        prompt.setDefaultButton(save_button)
        prompt.exec()
        clicked = prompt.clickedButton()
        if clicked is save_button:
            try:
                self.save_session_draft()
            except (OSError, RuntimeError, TypeError, ValueError) as error:
                QMessageBox.critical(self, "Save Draft", str(error))
                return False
            return True
        if clicked is discard_button:
            self._clear_component_edits()
            return True
        return False

    def resume_draft(self) -> None:
        if self.busy or self.client is None:
            return
        try:
            records = [
                record for record in DraftStore().list()
                if record.module_id == "job_traveler" and record.session_key == self.session_key
            ]
        except (OSError, RuntimeError, ValueError) as error:
            QMessageBox.critical(self, "Resume Draft", str(error))
            return
        if not records:
            QMessageBox.information(self, "Resume Draft", "No Job Builder drafts were found.")
            return
        options = [f"{index + 1}. {record.label}" for index, record in enumerate(records)]
        selected, accepted = QInputDialog.getItem(self, "Resume Job Builder Draft", "Draft:", options, 0, False)
        if not accepted:
            return
        record = records[options.index(selected)]
        try:
            self._begin_draft_restore(record.draft, record)
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            QMessageBox.warning(self, "Resume Job Builder Draft", str(error))

    def session_restore(self, draft: dict[str, Any]) -> None:
        self._begin_draft_restore(draft, None)

    def restore_draft_record(self, record: DraftRecord) -> bool:
        return self._begin_draft_restore(record.draft, record)

    def _begin_draft_restore(self, draft: dict[str, Any], record: DraftRecord | None) -> bool:
        if self.busy or self.store is None:
            raise RuntimeError("Wait for the Job Builder request to finish before restoring a draft.")
        normalized = self._normalize_component_draft(draft)
        if self.has_unsaved_changes() and not self._confirm_discard_component_edits():
            return False
        if self.busy or self.store is None:
            raise RuntimeError("Wait for the Job Builder request to finish before restoring a draft.")
        self._pending_draft_restore = normalized, record
        self.load_order(normalized["po_id"], normalized["line_id"], normalized["traveler_id"] or None)
        return True

    @staticmethod
    def _normalize_component_draft(draft: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(draft, dict):
            raise ValueError("This Job Builder draft is invalid.")
        job = draft.get("job", {})
        if not isinstance(job, dict):
            raise ValueError("This Job Builder draft has invalid job data.")
        po_id = draft.get("po_id") or job.get("purchase_order_id") or draft.get("active_purchase_order_id")
        line_id = draft.get("line_id") or job.get("purchase_order_line_item_id")
        traveler_id = draft.get("traveler_id") or draft.get("current_traveler_id") or ""
        if not isinstance(po_id, str) or not po_id or not isinstance(line_id, str) or not line_id:
            raise ValueError("This Job Builder draft has no saved PO line and cannot be restored.")
        edits = draft.get("component_edits") or draft
        if not isinstance(edits, dict):
            raise ValueError("This Job Builder draft has invalid component edits.")
        version = edits.get("version")
        if isinstance(version, list):
            version = review_stamp(version)
        if not isinstance(version, str) or not version:
            raise ValueError("This Job Builder draft has no review version and cannot be safely restored.")

        def keyed_values(name: str, *, dates: bool) -> dict[tuple[str, ...], Any]:
            entries = edits.get(name, [])
            if not isinstance(entries, list):
                raise ValueError("The Job Builder draft contains an invalid component edit list.")
            values: dict[tuple[str, ...], Any] = {}
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError("The Job Builder draft contains an invalid component edit.")
                path = entry.get("path")
                if not isinstance(path, list) or not path or any(not isinstance(part, str) or not part for part in path):
                    raise ValueError("The Job Builder draft contains an invalid component path.")
                value = entry.get("value")
                if dates:
                    value = validate_due_date(value) if isinstance(value, str) else None
                    if value is None:
                        raise ValueError("The Job Builder draft contains an invalid component due date.")
                elif not isinstance(value, bool):
                    raise ValueError("The Job Builder draft contains an invalid receipt status.")
                key = tuple(path)
                if key in values:
                    raise ValueError("The Job Builder draft contains duplicate component edits.")
                values[key] = value
            return values

        dates = keyed_values("dates", dates=True)
        receipts = keyed_values("receipts", dates=False)
        if not dates and not receipts:
            raise ValueError("This Job Builder draft contains no staged component changes.")
        if not isinstance(traveler_id, str):
            raise ValueError("The Job Builder draft has an invalid traveler ID.")
        selection = draft.get("component_selection", "")
        return {
            "po_id": po_id, "line_id": line_id, "traveler_id": traveler_id,
            "version": version, "dates": dates, "receipts": receipts,
            "selection": selection if isinstance(selection, str) else "",
        }

    def _apply_pending_draft_restore(self) -> None:
        pending, self._pending_draft_restore = self._pending_draft_restore, None
        if pending is None:
            return
        draft, record = pending
        try:
            review = self.line_review
            if (
                review is None or self.job_tree is None or self.order is None
                or self.order.entity_id != draft["po_id"] or self.line_id != draft["line_id"]
            ):
                raise ValueError("The saved PO line could not be restored. The draft is retained.")
            if review.version != draft["version"]:
                raise ValueError(
                    "Records changed since this component draft. The draft is retained; review the saved assembly."
                )
            job_paths: set[tuple[str, ...]] = set()
            receipt_paths: set[tuple[str, ...]] = set()

            def gather_paths(node: JobTree) -> None:
                for requirement in node.purchased_requirements:
                    receipt_paths.add((*node.component_path, requirement.source_expense_id))
                for child in node.children:
                    job_paths.add(child.component_path)
                    gather_paths(child)

            gather_paths(self.job_tree)
            if not set(draft["dates"]).issubset(job_paths) or not set(draft["receipts"]).issubset(receipt_paths):
                raise ValueError("A component in this draft is no longer in the assembly. The draft is retained.")
            self._due_date_overrides = draft["dates"]
            self._received_overrides = draft["receipts"]
            self._show_components(draft["selection"])
            self._update_output_actions()
            self.set_status("Restored component draft. Save with Create / Update Traveler before printing.", "warning")
            self._saved_draft_snapshot = None
            if record is not None:
                try:
                    DraftStore.delete(record)
                except OSError as error:
                    self.notice.setText(f"Draft restored, but its saved copy could not be removed: {error}")
                else:
                    self.notice.setText("Component draft restored and removed from the draft list.")
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            self.set_status(f"Could not restore the component draft: {error}", "warning")
            QMessageBox.warning(self, "Resume Job Builder Draft", str(error))

    def _clear_component_edits(self) -> None:
        self._due_date_overrides.clear()
        self._received_overrides.clear()
        self._saved_draft_snapshot = None

    def _confirm_discard_component_edits(self) -> bool:
        if not self.has_unsaved_changes():
            return True
        answer = QMessageBox.question(
            self, "Unsaved Component Changes",
            "Discard the staged component due dates and Received changes?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return False
        self._clear_component_edits()
        return True

    def _restore_line_selection(self) -> None:
        self._filling_lines = True
        try:
            for row in range(self.po_lines.rowCount()):
                item = self.po_lines.item(row, 0)
                if item and item.data(Qt.ItemDataRole.UserRole) == self.line_id:
                    self.po_lines.selectRow(row)
                    break
        finally:
            self._filling_lines = False

    def update_stock(self) -> None:
        if not self.stock_allowed or self.busy or not self.line_review or self.stock_store is None:
            return
        customer, part, revision = (self.fields[key].text() for key in ("customer", "part_number", "revision"))
        current = (self.stock_counts or {}).get(stock_key(customer, part, revision))
        value, ok = QInputDialog.getText(
            self, "Update Stock",
            f"New shelf count for {part} Rev {revision} (leave blank to clear)",
            QLineEdit.EchoMode.Normal, "" if current is None else str(current[0]),
        )
        if not ok:
            return
        entered = value.replace(",", "").strip()
        try:
            count = int(entered) if entered else None
            if count is not None and count < 0:
                raise ValueError
        except ValueError:
            QMessageBox.warning(self, "Update Stock", "Enter a whole number or leave blank to clear the count.")
            return
        if self.has_unsaved_changes() and not self._confirm_discard_component_edits():
            return
        stock_store = self.stock_store
        self._start("Saving stock...", lambda: stock_store.set_stock(customer, part, revision, count),
                    lambda _: self.refresh())

    def clear_review(self) -> None:
        self.line_id = ""
        self.line_review = None
        self.traveler = JobTraveler()
        self.job_tree = None
        self.documents.set_record("")
        self._clear_component_edits()
        self.actions["Create Traveler"].setText("Create Traveler")
        self.actions["Create Traveler"].setEnabled(False)
        self.actions["Update Stock..."].setEnabled(False)
        self._update_output_actions()
        self.relink.hide()
        for field in self.fields.values():
            field.clear()
        self.part_build_label.clear()
        self.file_label.setText("No traveler selected.")
        self._show_stock()
        self._show_steps()
        self._show_components()

    def failed(self, error: Exception) -> None:
        self._set_busy(False)
        if self._pending_draft_restore is not None:
            self._pending_draft_restore = None
            self.set_status(f"Could not load the saved PO for this draft: {error}. The draft was retained.", "warning")
            return
        self.set_status(f"Job Builder: {error}", "warning")

    def set_status(self, text: str, role: str) -> None:
        set_notice(self.review_status, text, warning=role == "warning")

    def _restore_component_status(self) -> None:
        review = self.line_review
        if review and review.changes:
            self.set_status("OUT OF SYNC: " + ", ".join(review.changes) + ". Update the traveler before printing.", "warning")
        elif review and review.job and review.traveler:
            self.set_status("Saved traveler matches the PO.", "hint")
        elif review:
            self.set_status("Review the preview, then choose Create Traveler.", "hint")

    def _start(self, message: str, action, finished) -> None:
        if self.busy:
            return
        self.set_status(message, "hint")
        self._set_busy(True)
        self.launch(action, finished, self.failed)

    def _set_busy(self, busy: bool) -> None:
        connected = self.store is not None
        for widget in (self.find_po, self.choose_button, self.refresh_button, self.po_lines, self.components):
            widget.setEnabled(connected and not busy)
        ready = connected and not busy and self.line_review is not None
        self.actions["Create Traveler"].setEnabled(bool(ready and self.line_review.tree))
        self.actions["Update Stock..."].setEnabled(ready and self.stock_allowed)
        self.relink.setEnabled(ready)
        self.batch_button.setEnabled(connected and not busy and self.order is not None)
        self._update_output_actions(busy)

    def _set_summaries(self, summaries: list[dict[str, str]]) -> None:
        self.summaries = {
            " | ".join(str(summary.get(key, "")) for key in ("display_number", "customer", "date_received", "order_type")):
            str(summary["id"])
            for summary in summaries
        }
        self.completer.model().setStringList(list(self.summaries))

    def _found_po(self, text: str) -> None:
        po_id = self.summaries.get(text)
        if po_id is not None:
            self.find_po.setText(text.split(" | ", 1)[0])
            self.load_order(po_id)

    def _line_selected(self) -> None:
        if self._filling_lines:
            return
        line_id = self._selected_line_id()
        if line_id and line_id != self.line_id:
            self.review_line(line_id)

    def _retry_line(self) -> None:
        line_id = self._selected_line_id()
        if line_id and self.line_review is None:
            self.review_line(line_id)

    def _selected_line_id(self) -> str:
        rows = self.po_lines.selectionModel().selectedRows()
        return self.po_lines.item(rows[0].row(), 0).data(Qt.ItemDataRole.UserRole) if rows else ""

    def _choose_traveler(self, review: LineReview, line_id: str) -> None:
        self.set_status(
            "Older duplicate travelers exist for this PO line. Choose one; no copies will be deleted.", "hint",
        )
        selected = RecordPicker(
            self, [{key: str(choice.get(key, "")) for key in ("id", "quantity", "due_date", "updated_at")}
                   for choice in review.choices],
            title="Choose Saved Traveler",
            columns=(("Traveler ID", "id"), ("Qty", "quantity"), ("Due Date", "due_date"), ("Last Saved", "updated_at")),
        ).choose()
        if selected is not None:
            self.review_line(line_id, selected, review.version)
        else:
            self.set_status("Double-click the line or Refresh to choose a saved traveler.", "hint")

    def _show_relink(self, review: LineReview) -> None:
        if review.relink_candidates:
            builds = ", ".join(f"{build['part_number']} (Rev {build['revision']})" for build in review.relink_candidates)
            text = f"Select Relink Part Build to repair this PO line. Matching builds: {builds}."
            self.relink.show()
            self.job_info.set_expanded(True)
            self._set_busy(False)
        else:
            text = "This PO line has no available matching part build. Link a saved build in PO Builder first."
        self.set_status(text, "warning")

    def _show_header(self, line_id: str) -> None:
        order = self.order
        line = next((item for item in order.line_items if item.entity_id == line_id), None) if order else None
        if order is None or line is None:
            return
        for key, value in expected_header(order, line).items():
            self.fields[key].setText(str(value))
        self.fields["po_number"].setText(order.display_number)
        self.job_info.set_summary(
            f"PO {order.display_number}  |  {order.customer}  |  {line.part_number} Rev {line.revision or '-'}  |  "
            f"Qty {line.quantity}  |  Due {line.due_date}"
        )
        self._show_stock()

    def _stock(self, customer: str, part_number: str, revision: str, quantity: int):
        if self.stock_counts is None:
            return None
        return stock_status(self.stock_counts, customer, part_number, revision, quantity)

    def _show_stock(self) -> None:
        part_number = self.fields["part_number"].text()
        if not part_number:
            self.stock_label.clear()
            set_style_property(self.stock_label, "stock", "")
            return
        try:
            quantity = int(self.fields["quantity"].text().replace(",", "") or 0)
        except ValueError:
            quantity = 0
        status = self._stock(self.fields["customer"].text(), part_number, self.fields["revision"].text(), quantity)
        self.stock_label.setText("Stock: not available right now." if status is None else status.message)
        set_style_property(self.stock_label, "stock", "none" if status is None else status.level)

    def _show_steps(self) -> None:
        steps = self.traveler.operation_steps
        self.steps.setRowCount(len(steps))
        for row, step in enumerate(steps):
            values = (
                str(row + 1), step.op_type if step.step_kind == "operation" else "Note",
                step.description, "Yes" if step.value_add else "No",
            )
            for column, value in enumerate(values):
                self.steps.setItem(row, column, QTableWidgetItem(value))

    def _show_components(self, selected_id: str = "") -> None:
        self.components.clear()
        tree = self.job_tree
        if tree is None or not tree.children and not tree.purchased_requirements:
            self.component_group.hide()
            return

        def requirement_item(parent, requirement, path) -> None:
            component_path = (*path, requirement.source_expense_id)
            received = self._received_overrides.get(component_path, requirement.received)
            item = QTreeWidgetItem(parent, [
                "Purchased", requirement.name, "", quantity_text(requirement.required_quantity), "",
                "Received" if received else "Needed",
            ])
            item.setData(0, Qt.ItemDataRole.UserRole, ("Purchased", component_path))
            item.setData(0, COMPONENT_BASE_ROLE, requirement.received)
            if selected_id == "req:" + "/".join(component_path):
                self.components.setCurrentItem(item)

        def job_item(parent, node: JobTree) -> None:
            job = node.job
            due_date = self._due_date_overrides.get(node.component_path, job.due_date)
            item = QTreeWidgetItem(parent, [
                "Manufactured", job.part_number, job.revision, str(job.quantity), due_date,
                "Complete" if job.status.casefold() == "complete" else "Open",
            ])
            item.setData(0, Qt.ItemDataRole.UserRole, ("Manufactured", node.component_path))
            item.setData(0, COMPONENT_JOB_ROLE, job.entity_id)
            item.setData(0, COMPONENT_BASE_ROLE, job.due_date)
            if selected_id in (job.entity_id, "job:" + "/".join(node.component_path)):
                self.components.setCurrentItem(item)
            for requirement in node.purchased_requirements:
                requirement_item(item, requirement, node.component_path)
            for child in node.children:
                job_item(item, child)

        for child in tree.children:
            job_item(self.components, child)
        for requirement in tree.purchased_requirements:
            requirement_item(self.components, requirement, tree.component_path)
        self.components.expandAll()
        requirements, jobs = [], []

        def gather(node: JobTree) -> None:
            requirements.extend(
                (item, (*node.component_path, item.source_expense_id))
                for item in node.purchased_requirements
            )
            jobs.extend(node.children)
            for child in node.children:
                gather(child)

        gather(tree)
        ready = sum(
            self._received_overrides.get(path, requirement.received)
            for requirement, path in requirements
        ) + sum(
            item.job.status.casefold() == "complete" for item in jobs
        )
        self.component_readiness.setText(
            f"Ready: {ready} of {len(requirements) + len(jobs)} (informational). "
            "Select a manufactured row for its PDF. Double-click to edit a due date or receipt."
        )
        self.component_group.set_summary(
            f"{len(jobs)} made, {len(requirements)} purchased  |  Ready: {ready} of {len(requirements) + len(jobs)}"
        )
        self.component_group.show()

    @staticmethod
    def hint(text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("hint")
        label.setWordWrap(True)
        return label

    def field(self, name: str) -> QLineEdit:
        field = QLineEdit()
        field.setAccessibleName(name)
        field.setReadOnly(True)
        field.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        field.setEnabled(self.client is not None)
        return field
