"""Registry of every module shown in the master front end's sidebar.

Each entry knows how to build its own content (packed inside a per-module container Frame
that the shell shows/hides) and, optionally, how to contribute to the shared menu bar when
it's the active module. Content is built lazily - the first time a module is selected - not at
shell startup, since some modules (Metrology) need to prompt for a database connection.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from functools import partial
from tkinter import Menu, Widget, messagebox, ttk
from typing import TYPE_CHECKING, Callable, Optional

from .access import ADMIN_PERMISSION, FULL_ACCESS, Access

if TYPE_CHECKING:
    from erp_api.client import ApiClient
    from master_schedule.schedule_model import ScheduleRow

MenuBuilder = Callable[[Menu], None]
ScheduleRowsLoader = Callable[[], list["ScheduleRow"]]
ScheduleCommentSaver = Callable[[str, str], None]


@dataclass(frozen=True)
class ModuleEntry:
    module_id: str
    label: str
    # Sidebar section this module belongs to; see ``GROUPS`` for the display order.
    group: str
    # Populates ``parent`` in place; returns an optional menu-builder for when this module is active.
    build: Callable[[Widget], Optional[MenuBuilder]]


# Sidebar section headers, in display order. Each module's ``group`` must be one of these.
GROUPS: list[str] = [
    "Job Pipeline",
    "Planning & Reports",
    "Business Operations",
    "Quality & Tooling",
]

# Cross-module navigation (e.g. Master Schedule -> Invoice Builder). The shell registers how
# to switch to a module; builders record the content frames other modules need to drive.
_open_module: Callable[[str], bool | None] | None = None
_content: dict[str, Widget] = {}
_access = FULL_ACCESS
_schedule_rows_loader: ScheduleRowsLoader | None = None
_schedule_comment_saver: ScheduleCommentSaver | None = None
# Set when screens migrated to the API should use it instead of the local database.
_api_client: "ApiClient | None" = None

def set_module_opener(open_module: Callable[[str], bool | None] | None, access: Access = FULL_ACCESS) -> None:
    """Called by the shell so modules can ask it to show (and build, if needed) another module.

    ``open_module`` returns False when the signed-in employee may not use that module.
    """
    global _open_module, _access
    _open_module = open_module
    _access = access
    _content.clear()


def set_schedule_rows_loader(loader: ScheduleRowsLoader | None) -> None:
    """Set an optional API-backed Master Schedule loader for the development pilot."""
    global _schedule_rows_loader
    _schedule_rows_loader = loader


def set_schedule_comment_saver(saver: ScheduleCommentSaver | None) -> None:
    """Set an optional API-backed Master Schedule comment saver for the development pilot."""
    global _schedule_comment_saver
    _schedule_comment_saver = saver


def set_api_client(client: "ApiClient | None") -> None:
    """Route the screens migrated to the API through ``client`` (None = local database)."""
    global _api_client
    _api_client = client
    from inspection_front_end import stores

    if client is None:
        stores.configure(None)
        return
    from erp_api.client import (
        RemoteCertificateStore, RemoteCustomerStore, RemoteEmployeeStore, RemoteJobCertificates,
        RemoteMetrologyLookups, RemotePartBuildStore, RemoteProductionLookups, RemotePurchaseOrderStore,
    )

    stores.configure(stores.QualityStores(
        part_builds=RemotePartBuildStore(client),
        purchase_orders=RemotePurchaseOrderStore(client),
        certificates=RemoteCertificateStore(client),
        job_certificates=RemoteJobCertificates(client),
        customers=RemoteCustomerStore(client),
        employees=RemoteEmployeeStore(client),
        production=RemoteProductionLookups(client),
        metrology=RemoteMetrologyLookups(client),
    ))


def _jump(module_id: str) -> bool:
    return _open_module is not None and _open_module(module_id) is not False


def _build_placeholder(parent: Widget, title: str, description: str) -> None:
    frame = ttk.Frame(parent, padding=24)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text=title, font=("", 18, "bold")).pack(anchor="w")
    ttk.Label(frame, text="Placeholder - not yet implemented.", style="Hint.TLabel").pack(
        anchor="w", pady=(4, 16)
    )
    ttk.Label(frame, text=description, wraplength=760, justify="left").pack(anchor="w")


def _build_inspection_front_end(parent: Widget) -> MenuBuilder:
    from inspection_front_end.app import add_menu, build_content

    notebook = build_content(parent)
    _content["inspection_front_end"] = notebook
    notebook.pack(fill="both", expand=True)
    return partial(add_menu, dialog_parent=parent)


def _build_material_certificates(parent: Widget) -> None:
    from material_certificates.gui import CertificateRegistryFrame

    stores = {}
    if _api_client is not None:
        from erp_api.client import RemoteCertificateStore, RemoteCustomerStore

        stores = {
            "store": RemoteCertificateStore(_api_client),
            "supplier_store": RemoteCustomerStore(_api_client),
        }
    CertificateRegistryFrame(parent, **stores).pack(fill="both", expand=True)


def _build_material_planner(parent: Widget) -> None:
    from material_planner.gui import MaterialPlannerFrame

    stores = {}
    if _api_client is not None:
        from erp_api.client import (
            RemoteCertificateStore, RemoteMaterialPlannerStore, RemotePartBuildStore, RemotePurchaseOrderStore,
        )

        plan_store = RemoteMaterialPlannerStore(_api_client)
        stores = {
            "store": plan_store,
            "purchase_order_store": RemotePurchaseOrderStore(_api_client),
            "part_build_store": RemotePartBuildStore(_api_client),
            "certificate_store": RemoteCertificateStore(_api_client),
            "line_loader": plan_store.lines_from_purchase_order,
        }
    frame = MaterialPlannerFrame(parent, on_open_part=_open_in_part_builder, **stores)
    _content["material_planner"] = frame
    frame.pack(fill="both", expand=True)


def _build_tooling_library(parent: Widget) -> None:
    from tooling_library.gui import ToolingLibraryFrame

    options = {}
    if _api_client is not None:
        from erp_api.client import RemoteCustomerStore, RemoteToolingStore

        options["store"] = RemoteToolingStore(_api_client)
        options["supplier_store"] = RemoteCustomerStore(_api_client)
    ToolingLibraryFrame(parent, **options).pack(fill="both", expand=True)


def _build_part_builder(parent: Widget) -> MenuBuilder:
    from part_builder.app import add_menu, build_content

    options = {}
    if _api_client is not None:
        from erp_api.client import (
            RemoteOperationRates, RemotePartBuildDeletion, RemotePartBuildStore, RemoteToolingStore,
        )

        options = {
            "store": RemotePartBuildStore(_api_client),
            "rates": RemoteOperationRates(_api_client),
            "deletion": RemotePartBuildDeletion(_api_client),
            "tooling_store": RemoteToolingStore(_api_client),
        }
    frame = build_content(parent, **options)
    frame.pack(fill="both", expand=True)
    _content["part_builder"] = frame
    return partial(add_menu, dialog_parent=parent, frame=frame)


def _build_quote_builder(parent: Widget) -> MenuBuilder:
    from quote_builder.app import add_menu, build_content

    options = {}
    if _api_client is not None:
        from erp_api.client import (
            RemoteCustomerStore,
            RemoteEmployeeRegistryStore,
            RemoteEmployeeStore,
            RemoteOperationRates,
            RemotePartBuildStore,
            RemoteQuoteFollowUpStore,
            RemoteQuoteSettingsStore,
            RemoteQuoteStore,
        )

        options = {
            "quote_store": RemoteQuoteStore(_api_client),
            "part_store": RemotePartBuildStore(_api_client),
            "rates": RemoteOperationRates(_api_client),
            "settings_store": RemoteQuoteSettingsStore(_api_client),
            "customer_store": RemoteCustomerStore(_api_client),
            "employee_store": RemoteEmployeeStore(_api_client),
            "follow_up_store": RemoteQuoteFollowUpStore(_api_client),
            "employee_registry_store": RemoteEmployeeRegistryStore(_api_client),
        }
    frame = build_content(parent, **options)
    frame.pack(fill="both", expand=True)
    _content["quote_builder"] = frame
    return partial(
        add_menu, dialog_parent=parent, employee_registry_store=options.get("employee_registry_store"),
    )


def _build_po_builder(parent: Widget) -> MenuBuilder:
    from po_builder.app import add_menu, build_content

    options = {}
    if _api_client is not None:
        from erp_api.client import (
            RemoteCustomerStore,
            RemotePartBuildStore,
            RemotePurchaseOrderDeletion,
            RemotePurchaseOrderStore,
            RemoteQuoteStore,
        )

        options = {
            "store": RemotePurchaseOrderStore(_api_client),
            "deletion": RemotePurchaseOrderDeletion(_api_client),
            "customer_store": RemoteCustomerStore(_api_client),
            "part_store": RemotePartBuildStore(_api_client),
            "quote_store": RemoteQuoteStore(_api_client),
        }
    frame = build_content(parent, **options)
    frame.pack(fill="both", expand=True)
    _content["po_builder"] = frame
    return partial(add_menu, dialog_parent=parent, frame=frame)


def _build_job_traveler(parent: Widget) -> MenuBuilder:
    from job_traveler.app import add_menu, build_content

    options = {}
    if _api_client is not None:
        from erp_api.client import (
            RemoteCrystalBallStore, RemoteJobReviewStore, RemotePartBuildStore, RemoteProductionLookups,
        )

        options = {
            "review_store": RemoteJobReviewStore(_api_client),
            "production": RemoteProductionLookups(_api_client),
            "part_store": RemotePartBuildStore(_api_client),
            "stock_store": RemoteCrystalBallStore(_api_client),
        }
    frame = build_content(parent, **options)
    frame.on_traveler_saved = _sync_traveler_inspection
    frame.stock_update_allowed = lambda: _access.module_allowed("crystal_ball")
    frame.pack(fill="both", expand=True)
    _content["job_traveler"] = frame
    return partial(add_menu, dialog_parent=parent)


def _sync_traveler_inspection(job, traveler):
    from inspection_front_end.gui.job_info import JobInfoFrame
    from inspection_front_end.stores import active
    from inspection_front_end.traveler_jobs import sync_traveler_inspection

    production = active().production
    def descendants(widget):
        for child in widget.winfo_children():
            yield child
            yield from descendants(child)

    notebook = _content.get("inspection_front_end")
    editor = next((child for child in descendants(notebook) if isinstance(child, JobInfoFrame)), None) \
        if notebook is not None else None
    if editor is not None and editor.current_job_path and any(
        child.has_unsaved_changes() for child in descendants(notebook)
        if callable(getattr(child, "has_unsaved_changes", None))
    ):
        raise ValueError("Save or close the inspection editor's pending changes, then Update Traveler to retry.")
    pending = [(job, traveler)]
    results = []
    visited = set()
    while pending:
        current_job, current_traveler = pending.pop()
        if current_job.entity_id in visited:
            raise ValueError("The saved job hierarchy contains a cycle. Review it before updating inspections.")
        visited.add(current_job.entity_id)
        path, note = sync_traveler_inspection(current_job, current_traveler)
        results.append((current_job.part_number, path, note))
        if editor is not None and path is not None and editor.current_job_path == path:
            if not editor.load_job(path, notify=False):
                raise RuntimeError("The inspection header was saved, but the open editor could not reload it. "
                                   "Close and reopen Quality Builder before continuing.")
        for child in production.child_jobs(current_job.entity_id):
            travelers = production.travelers_for_job(child.entity_id)
            if len(travelers) != 1:
                raise ValueError(f"{child.part_number} needs exactly one saved component traveler.")
            pending.append((child, travelers[0]))
    _, path, note = results[0]
    if len(results) > 1:
        ready = sum(path is not None for _, path, _ in results[1:])
        missing = [part for part, path, _ in results[1:] if path is None]
        note += f"\nComponent inspections ready: {ready} of {len(results) - 1}."
        if missing:
            note += " Setup needed: " + ", ".join(missing) + "."
    return path, note


def _build_invoicing(parent: Widget) -> MenuBuilder:
    from invoicing.app import add_menu, build_content

    options = {}
    if _api_client is not None:
        from erp_api.client import (
            RemoteCustomerStore,
            RemoteInvoiceStore,
            RemoteOperationRates,
            RemotePartBuildStore,
            RemoteProductionLookups,
            RemotePurchaseOrderStore,
            RemoteQuoteSettingsStore,
            RemoteQuoteStore,
        )

        options = {
            "store": RemoteInvoiceStore(_api_client),
            "purchase_order_store": RemotePurchaseOrderStore(_api_client),
            "customer_store": RemoteCustomerStore(_api_client),
            "quote_store": RemoteQuoteStore(_api_client),
            "part_build_store": RemotePartBuildStore(_api_client),
            "operation_rates": RemoteOperationRates(_api_client),
            "quote_settings_store": RemoteQuoteSettingsStore(_api_client),
            "traveler_lookups": RemoteProductionLookups(_api_client),
        }
    frame = build_content(parent, **options)
    frame.on_open_job = _open_in_job_builder if _access.module_allowed("job_traveler") else None
    frame.pack(fill="both", expand=True)
    _content["invoicing"] = frame
    return partial(add_menu, dialog_parent=parent)


def _build_customer_registry(parent: Widget) -> MenuBuilder:
    from customer_registry.app import add_menu, build_content

    store = None
    if _api_client is not None:
        from erp_api.client import RemoteCustomerStore

        store = RemoteCustomerStore(_api_client)
    frame = build_content(parent, store)
    frame.pack(fill="both", expand=True)
    return partial(add_menu, dialog_parent=parent)


def _build_employee_registry(parent: Widget) -> None:
    from employee_registry.gui import EmployeeRegistryFrame

    store = None
    if _api_client is not None:
        from erp_api.client import RemoteEmployeeRegistryStore

        store = RemoteEmployeeRegistryStore(_api_client)
    EmployeeRegistryFrame(parent, store=store).pack(fill="both", expand=True)


def _build_time_tracker(parent: Widget) -> None:
    from time_tracker.gui import TimeTrackerFrame

    options = {}
    if _api_client is not None:
        from erp_api.client import RemoteEmployeeStore, RemoteSessionStore

        options = {
            "employee_store": RemoteEmployeeStore(_api_client),
            "session_store": RemoteSessionStore(_api_client),
        }
    TimeTrackerFrame(parent, employee_id=_access.own_time_only, **options).pack(fill="both", expand=True)


def _build_sales(parent: Widget) -> None:
    from .sales import SalesFrame

    store = None
    if _api_client is not None:
        from erp_api.client import RemoteCustomerStore

        store = RemoteCustomerStore(_api_client)
    SalesFrame(parent, store=store).pack(fill="both", expand=True)


def _build_expense_tracker(parent: Widget) -> MenuBuilder:
    from expense_tracker.app import add_menu, build_content

    store = None
    if _api_client is not None:
        from erp_api.client import RemoteExpenseStore

        store = RemoteExpenseStore(_api_client)
    frame = build_content(parent, store=store)
    frame.pack(fill="both", expand=True)
    _content["expense_tracker"] = frame
    return partial(add_menu, dialog_parent=parent, frame=frame)


def _build_finance(parent: Widget) -> MenuBuilder:
    from finance.app import add_menu, build_content

    options = {}
    if _api_client is not None:
        from erp_api.client import RemoteExpenseStore, RemoteFinanceStore, RemoteReconciliationStore

        options = {
            "store": RemoteFinanceStore(_api_client),
            "reconciliation_store": RemoteReconciliationStore(_api_client),
            "expense_store": RemoteExpenseStore(_api_client),
        }
    frame = build_content(
        parent, on_open_source=_open_finance_source, period_actor=_access.employee_name,
        can_reopen_periods=_access.allows(ADMIN_PERMISSION), **options,
    )
    frame.pack(fill="both", expand=True)
    return partial(add_menu, dialog_parent=parent, frame=frame)


def _open_finance_source(source: str, entity_id: str) -> None:
    if _open_module is None:
        raise RuntimeError("Finance source navigation is not connected to the shell.")
    modules = {"Invoice": "invoicing", "Expense": "expense_tracker", "PO": "po_builder"}
    if source not in modules:
        raise ValueError(f"Unknown Finance source: {source}.")
    module = modules[source]
    if not _jump(module):
        return
    frame = _content.get(module)
    if frame is None:
        raise RuntimeError(f"The {module} screen did not initialize.")
    if source == "Invoice":
        frame.open_invoice_id(entity_id)
    elif source == "Expense":
        frame.open_purchase_id(entity_id)
    else:
        frame.open_po_id(entity_id)


def _build_master_schedule(parent: Widget) -> MenuBuilder:
    from master_schedule.app import add_menu, build_content

    def allowed(module_id: str, callback):
        # Leave out links to modules this employee can't open, so their menu entries disappear.
        return callback if _access.module_allowed(module_id) else None

    rows_loader = _schedule_rows_loader
    comment_saver = _schedule_comment_saver
    options = {}
    if _api_client is not None:
        from erp_api.blankets import RemoteBlanketActions
        from erp_api.client import (
            RemoteBoardStore, RemoteCrystalBallStore, RemoteInvoiceStore, RemoteMachineCapacityStore,
            RemoteProductionLookups, RemotePurchaseOrderStore,
            RemoteQuoteFollowUpStore, RemoteQuoteStore, RemoteScheduleStore,
        )

        rows_loader = rows_loader or _api_client.master_schedule_rows
        comment_saver = comment_saver or _api_client.set_master_schedule_comment
        options = {
            "schedule_store": RemoteScheduleStore(_api_client),
            "blanket_actions": RemoteBlanketActions(_api_client),
            "order_loader": RemotePurchaseOrderStore(_api_client).load,
            "job_loader": RemoteProductionLookups(_api_client).job,
            "invoice_store": RemoteInvoiceStore(_api_client),
            "board_store": RemoteBoardStore(_api_client),
            "capacity_store": RemoteMachineCapacityStore(_api_client),
            "quote_store": RemoteQuoteStore(_api_client),
            "quote_follow_up_store": RemoteQuoteFollowUpStore(_api_client),
            "stock_store": RemoteCrystalBallStore(_api_client),
        }
    frame = build_content(parent, on_deliver=allowed("invoicing", _deliver_in_invoice_builder),
                          on_open_part=allowed("part_builder", _open_in_part_builder),
                          on_open_po=allowed("po_builder", _open_in_po_builder),
                          on_open_invoice=allowed("invoicing", _open_existing_invoice),
                          on_open_job=allowed("job_traveler", _open_in_job_builder),
                          on_open_quote=allowed("quote_builder", _open_in_quote_builder),
                          on_show_crystal_ball=allowed("crystal_ball", _show_crystal_ball_parts),
                          limited=_access.schedule_limited, schedule_rows_loader=rows_loader,
                          schedule_comment_saver=comment_saver, **options)
    frame.on_traveler_saved = _sync_traveler_inspection
    frame.pack(fill="both", expand=True)
    return partial(add_menu, dialog_parent=parent)


def _open_in_quote_builder(quote_id: str) -> bool:
    """Master Schedule's Quotes tab: switch to Quote Builder with the saved quote loaded."""
    if _open_module is None:
        raise RuntimeError("Quote navigation is not connected to the shell.")
    if not _jump("quote_builder"):
        return False
    frame = _content.get("quote_builder")
    if frame is None:
        raise RuntimeError("The Quote Builder screen did not initialize.")
    return bool(frame.open_quote_id(quote_id))


def _record_opener(kind: str) -> tuple[Callable[[str], bool], str, str]:
    return {
        "po": (_open_in_po_builder, "po_builder", "PO Builder"),
        "invoice": (_open_existing_invoice, "invoicing", "Invoice Builder"),
        "quote": (_open_in_quote_builder, "quote_builder", "Quote Builder"),
    }[kind]


def open_todo_record(kind: str, record_id: str) -> None:
    """The To Do window: show a PO, invoice or quote in its builder, if this employee may open it."""
    opener, module_id, label = _record_opener(kind)
    if not _access.module_allowed(module_id):
        raise ValueError(f"You don't have access to {label}.")
    opener(record_id)


def open_saved_record(kind: str, record_id: str, line_id: str = "") -> bool:
    """Show a saved PO, quote or invoice, or a PO line in Job Builder, through each builder's discard prompt."""
    if kind == "job":
        opener, module_id, label = partial(_open_in_job_builder, line_id=line_id), "job_traveler", "Job Builder"
    else:
        opener, module_id, label = _record_opener(kind)
    if not _access.module_allowed(module_id):
        raise PermissionError(f"You don't have access to {label}.")
    return bool(opener(record_id))


def _open_existing_invoice(invoice_id: str) -> bool:
    """Master Schedule's "Open Invoice...": switch to Invoice Builder with a saved invoice loaded."""
    if _open_module is None:
        raise RuntimeError("Invoice navigation is not connected to the shell.")
    if not _jump("invoicing"):
        return False
    frame = _content.get("invoicing")
    if frame is None:
        raise RuntimeError("The Invoice Builder screen did not initialize.")
    return bool(frame.open_invoice_id(invoice_id))


def _open_in_job_builder(purchase_order_id: str, line_id: str) -> bool:
    if _open_module is None:
        raise RuntimeError("Job navigation is not connected to the shell.")
    if not _jump("job_traveler"):
        return False
    frame = _content.get("job_traveler")
    if frame is None:
        raise RuntimeError("Job Builder did not initialize.")
    return bool(frame.open_po_line(purchase_order_id, line_id))


def _open_in_po_builder(purchase_order_id: str) -> bool:
    if _open_module is None:
        raise RuntimeError("PO navigation is not connected to the shell.")
    if not _jump("po_builder"):
        return False
    frame = _content.get("po_builder")
    if frame is None:
        raise RuntimeError("The PO Builder screen did not initialize.")
    return bool(frame.open_po_id(purchase_order_id))


def open_part_build(customer: str, part_number: str, revision: str, part_build_id: str) -> bool:
    """Open one saved Part Builder build through its existing unsaved-work confirmation."""
    if not _access.module_allowed("part_builder"):
        raise PermissionError("You don't have access to Part Builder.")
    return _open_in_part_builder(customer, part_number, revision, part_build_id, require_existing=True)


def review_part_build_step_edit(
    customer: str,
    part_number: str,
    revision: str,
    part_build_id: str,
    position: int,
    current: dict[str, str],
    changes: dict,
) -> bool:
    """Open a saved build and show a proposed step edit for review; nothing is saved here."""
    if not open_part_build(customer, part_number, revision, part_build_id):
        return False
    frame = _content.get("part_builder")
    if frame is None:
        raise RuntimeError("The Part Builder screen did not initialize.")
    return bool(frame.review_operation_edit(position, current, changes))


def add_lines_to_material_plan(
    week_of: date, line_refs: list[tuple[str, str]], material: str = "", notes: str = "",
) -> dict:
    """Save chosen PO lines into that week's standard plan, then show it in Material Planner when safe.

    Refuses while Material Planner holds unsaved changes to the same plan, so neither copy is lost.
    """
    from material_planner.persistence import add_order_lines_to_plan, weekly_plan_name

    if not _access.module_allowed("material_planner"):
        raise PermissionError("You don't have access to Material Planner.")
    plan_name = weekly_plan_name(week_of)
    frame = _content.get("material_planner")
    if frame is not None and frame.has_unsaved_plan_named(plan_name):
        raise ValueError(
            f"Material Planner has unsaved changes to {plan_name}. Save or discard them there, then ask again."
        )
    if _api_client is None:
        result = add_order_lines_to_plan(plan_name, line_refs, material=material, notes=notes)
    else:
        from erp_api.client import RemoteMaterialPlannerStore

        result = RemoteMaterialPlannerStore(_api_client).add_order_lines_to_plan(
            plan_name, line_refs, material=material, notes=notes,
        )
    shown = False
    if result["saved"] and _jump("material_planner"):
        frame = _content.get("material_planner")
        shown = frame is not None and bool(frame.show_saved_plan(str(result["plan_id"])))
    return {**result, "shown": shown}


def show_saved_document_pdf(kind: str, record_id: str) -> dict:
    """Select a saved quote or invoice's generated PDF in File Explorer; creates and generates nothing.

    Looks where Quote Builder and Invoice Builder save it: ``<customer>/QUOTES`` or ``INVOICES``,
    under the file name they generate.
    """
    import os
    from pathlib import Path

    from customer_registry.folders import customer_by_name, customer_folder_relative
    from qms_common.document_gathering import is_working_file
    from qms_common.document_store import DocumentStoreError, current_document_root
    from qms_common.documents import show_in_file_manager

    if kind == "quote":
        from quote_builder.persistence import QuoteStore as store
        from quote_builder.report_generator import default_report_filename

        module_id, label, folder_name = "quote_builder", "Quote Builder", "QUOTES"
    elif kind == "invoice":
        from invoicing.persistence import InvoiceStore as store
        from invoicing.report_generator import default_report_filename

        module_id, label, folder_name = "invoicing", "Invoice Builder", "INVOICES"
    else:
        raise ValueError("kind must be quote or invoice.")
    if not _access.module_allowed(module_id):
        raise PermissionError(f"You don't have access to {label}.")
    if _api_client is not None:
        from erp_api.client import RemoteInvoiceStore, RemoteQuoteStore

        store = RemoteQuoteStore(_api_client) if kind == "quote" else RemoteInvoiceStore(_api_client)
    record = store.load(record_id)
    if record is None:
        raise ValueError(f"The saved {kind} no longer exists.")
    file_name = default_report_filename(record)
    try:
        root = current_document_root().resolve()
        folder = root.joinpath(*customer_folder_relative(root, customer_by_name(record.customer)).parts) / folder_name
    except DocumentStoreError as error:
        raise ValueError(str(error)) from error
    matches: list[Path] = []
    if folder.is_dir():
        for directory, subfolders, files in os.walk(folder):
            subfolders[:] = [name for name in subfolders if not is_working_file(Path(name))]
            matches.extend(Path(directory) / name for name in files if name.casefold() == file_name.casefold())
    if not matches:
        return {"found": False, "file_name": file_name, "folder": str(folder)}
    path = max(matches, key=lambda item: item.stat().st_mtime)
    show_in_file_manager(path)
    return {"found": True, "file_name": path.name, "path": str(path), "other_copies": len(matches) - 1}


_DOCUMENT_FOLDER_MODULES = {
    "part_build": ("part_builder", "Part Builder"),
    "purchase_order": ("po_builder", "PO Builder"),
    "job": ("job_traveler", "Job Builder"),
    "customer": ("customer_registry", "Contact Registry"),
}


def _assistant_record_folder(record_type: str, record_id: str):
    """The record's existing document folder, or None; never creates one."""
    from qms_common.document_store import DocumentStoreError, current_document_root
    from qms_common.record_folders import locate_record_folder

    module_id, label = _DOCUMENT_FOLDER_MODULES[record_type]
    if not _access.module_allowed(module_id):
        raise PermissionError(f"You don't have access to {label}.")
    try:
        folder = locate_record_folder(current_document_root().resolve(), record_type, record_id)
    except DocumentStoreError as error:
        raise ValueError(str(error)) from error
    return folder if folder is not None and folder.is_dir() else None


def list_record_folder_documents(record_type: str, record_id: str, subfolder: str = "") -> dict:
    """The files in a saved record's document folder, as the assistant may list them."""
    from qms_common.document_store import DocumentStoreError
    from qms_common.documents import record_documents

    folder = _assistant_record_folder(record_type, record_id)
    if folder is None:
        return {"found": False}
    try:
        listing = record_documents(folder, record_type, record_id, subfolder)
    except DocumentStoreError as error:
        raise ValueError(str(error)) from error
    return {
        "found": True,
        "folder": str(folder),
        "files": [
            {
                "path": document.path.as_posix(),
                "modified": document.modified.isoformat(timespec="seconds") if document.modified else None,
                "size": document.size,
                "openable": document.openable,
            }
            for document in listing.documents
        ],
        "other_record_folders": [
            {"path": linked.path.as_posix(), "record_type": linked.record_type} for linked in listing.linked_folders
        ],
        "truncated": listing.truncated,
    }


def open_record_folder_document(record_type: str, record_id: str, path: str) -> dict:
    """Open one file from a saved record's document folder with this computer's default program."""
    from qms_common.document_store import DocumentStoreError
    from qms_common.documents import open_file, record_document_file

    folder = _assistant_record_folder(record_type, record_id)
    if folder is None:
        raise ValueError("This record does not have a document folder yet.")
    try:
        file = record_document_file(folder, record_type, record_id, path)
    except DocumentStoreError as error:
        raise ValueError(str(error)) from error
    try:
        open_file(file)
    except OSError as error:
        raise ValueError(f"This computer could not open {file.name}: {error}") from error
    return {"file_name": file.name, "path": file.relative_to(folder).as_posix()}


def _open_in_part_builder(
    customer: str,
    part_number: str,
    revision: str,
    part_build_id: str,
    *,
    require_existing: bool = False,
) -> bool:
    """Open in Part Builder from Master Schedule or Material Planner: show the part's build, or start a new one."""
    if not _jump("part_builder"):
        return False
    frame = _content.get("part_builder")
    if frame is None:
        raise RuntimeError("The Part Builder screen did not initialize.")
    return bool(frame.open_part_for(
        customer, part_number, revision, part_build_id, require_existing=require_existing,
    ))


def _deliver_in_invoice_builder(purchase_order_id: str, line_id: str) -> None:
    """Master Schedule's "Open in Invoice Builder...": switch to Invoice Builder with the line loaded."""
    if not _jump("invoicing"):
        return
    frame = _content.get("invoicing")
    if frame is not None:
        frame.start_invoice_for_po_line(purchase_order_id, line_id)


def _build_crystal_ball(parent: Widget) -> MenuBuilder:
    from crystal_ball.app import add_menu, build_content

    store = None
    if _api_client is not None:
        from erp_api.client import RemoteCrystalBallStore

        store = RemoteCrystalBallStore(_api_client)
    frame = build_content(parent, store=store)
    _content["crystal_ball"] = frame
    frame.pack(fill="both", expand=True)
    return partial(add_menu, dialog_parent=parent, frame=frame)


def _crystal_ball_frame():
    from crystal_ball.gui import CrystalBallFrame

    if not _jump("crystal_ball"):
        return None
    frame = _content.get("crystal_ball")
    if not isinstance(frame, CrystalBallFrame):
        raise RuntimeError("Crystal Ball did not initialize.")
    return frame


def _show_crystal_ball_parts(parts: list[tuple[str, str, str]], source: str) -> None:
    frame = _crystal_ball_frame()
    if frame is not None:
        frame.show_schedule_parts(parts, source)


def show_assistant_parts_in_crystal_ball(parts: list[tuple[str, str, str]], source: str) -> dict:
    """Edgar: limit Crystal Ball's Projections to these parts, with the same banner Master Schedule uses."""
    if not _access.module_allowed("crystal_ball"):
        raise PermissionError("You don't have access to Crystal Ball.")
    frame = _crystal_ball_frame()
    if frame is None:
        return {"opened": False, "found": 0}
    return {"opened": True, "found": frame.show_schedule_parts(parts, source, origin="Edgar")}


def _build_metrology(parent: Widget) -> Optional[MenuBuilder]:
    from inspection_tools import db
    from inspection_tools.app import MetrologyApplication
    from qms_common.database import get_database_target, open_connection

    try:
        database_path = get_database_target()
        store = None
        if _api_client is not None:
            from erp_api.client import RemoteMetrologyStore

            store = RemoteMetrologyStore(_api_client)
        else:
            with open_connection(database_path) as connection:
                db.initialize_schema(connection)
                db.has_inventory_schema(connection)
    except RuntimeError as error:
        messagebox.showerror("Metrology startup failed", str(error), parent=parent)
        _build_placeholder(parent, "Metrology Library", "Metrology could not start - see the error dialog above.")
        return None

    app = MetrologyApplication(
        parent,
        database_path,
        title_window=None,
        allow_database_switch=False,
        store=store,
    )
    return app.build_menu


# MODULES is grouped and ordered for sidebar display: within a group, entries appear in the
# order below. The shell renders a header for each group in GROUPS order, then its modules.
MODULES: list[ModuleEntry] = [
    # --- Job Pipeline: the steps that touch every job, in process order ---
    ModuleEntry(
        "part_builder",
        "Part Builder",
        "Job Pipeline",
        _build_part_builder,
    ),
    ModuleEntry(
        "quote_builder",
        "Quote Builder",
        "Job Pipeline",
        _build_quote_builder,
    ),
    ModuleEntry(
        "po_builder",
        "PO Builder",
        "Job Pipeline",
        _build_po_builder,
    ),
    ModuleEntry(
        "job_traveler",
        "Job Builder",
        "Job Pipeline",
        _build_job_traveler,
    ),
    ModuleEntry("inspection_front_end", "Quality Builder", "Job Pipeline", _build_inspection_front_end),
    ModuleEntry(
        "invoicing",
        "Invoice Builder",
        "Job Pipeline",
        _build_invoicing,
    ),
    # --- Planning & Reports: interactive views over jobs already in the pipeline ---
    ModuleEntry(
        "master_schedule",
        "Master Schedule",
        "Planning & Reports",
        _build_master_schedule,
    ),
    ModuleEntry(
        "crystal_ball",
        "Crystal Ball",
        "Planning & Reports",
        _build_crystal_ball,
    ),
    ModuleEntry("material_planner", "Material Planner", "Planning & Reports", _build_material_planner),
    # --- Business Operations: shared reference data and money, cutting across every job ---
    ModuleEntry("employee_registry", "Employee Registry", "Business Operations", _build_employee_registry),
    ModuleEntry("time_tracker", "Time Tracker", "Business Operations", _build_time_tracker),
    ModuleEntry(
        "customer_registry",
        "Contact Registry",
        "Business Operations",
        _build_customer_registry,
    ),
    ModuleEntry("sales", "Sales", "Business Operations", _build_sales),
    ModuleEntry(
        "expense_tracker",
        "Expense Tracker",
        "Business Operations",
        _build_expense_tracker,
    ),
    ModuleEntry(
        "finance",
        "Finance",
        "Business Operations",
        _build_finance,
    ),
    # --- Quality & Tooling: standalone compliance/reference systems ---
    ModuleEntry("metrology_library", "Metrology Library", "Quality & Tooling", _build_metrology),
    ModuleEntry("material_certificates", "Material Library", "Quality & Tooling", _build_material_certificates),
    ModuleEntry("tooling_library", "Tooling Library", "Quality & Tooling", _build_tooling_library),
]
