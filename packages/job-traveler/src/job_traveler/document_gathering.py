"""Resolve saved part/order/job documents without depending on Invoicing."""

from collections.abc import Iterable
import os
from pathlib import Path

from customer_registry.folders import customer_by_name, customer_folder_relative
from part_builder.folders import part_build_target
from part_builder.persistence import PartBuildStore
from po_builder.folders import purchase_order_target
from po_builder.persistence import PurchaseOrderStore
from qms_common.document_gathering import (
    AddDocument, DocumentCollector, DocumentPart, GatheredDocuments, is_working_file, walk_error,
)
from qms_common.document_store import DocumentStoreError, part_folder, revision_folder
from qms_common.record_folders import JOB, PART_BUILD, PURCHASE_ORDER, locate_record_folder
from quote_builder.persistence import QuoteStore
from quote_builder.report_generator import default_report_filename as quote_report_filename

from .folders import job_target
from .inspection_documents import collect_workbook_documents
from .persistence import JobStore


def collect_documents(
    root: Path, customer: str, parts: Iterable[DocumentPart], purchase_order_id: str = "",
) -> GatheredDocuments:
    selected_order = PurchaseOrderStore.load(purchase_order_id) if purchase_order_id else None
    if purchase_order_id and selected_order is None:
        raise DocumentStoreError("This purchase order is no longer saved in the database.")
    requested = list(parts)
    if not requested:
        raise DocumentStoreError("Add at least one part before gathering documents.")
    wanted = {(part.part_number.strip().casefold(), part.revision.strip().casefold()) for part in requested}
    line_ids = {part.line_id for part in requested if part.line_id}
    selected_jobs = []
    if purchase_order_id:
        for summary in JobStore.list_for_purchase_order(purchase_order_id):
            if summary["purchase_order_line_item_id"] not in line_ids:
                continue
            job = JobStore.load(summary["id"])
            if job is None:
                raise DocumentStoreError("A linked job is no longer saved in the database.")
            folder = locate_record_folder(root, JOB, job.entity_id)
            if folder is None:
                folder = root.joinpath(*job_target(root, job).parts)
            selected_jobs.append((job, folder))
        for job_id in line_ids:
            job = JobStore.load(job_id)
            if job is None or job.purchase_order_id != purchase_order_id or not job.parent_job_id:
                continue
            folder = locate_record_folder(root, JOB, job.entity_id)
            if folder is None:
                folder = root.joinpath(*job_target(root, job).parts)
            selected_jobs.append((job, folder))
    selected_job_folders = {folder.resolve() for _job, folder in selected_jobs}

    def collect_workbook(path: Path, add: AddDocument, warnings: list[str]) -> None:
        selected_job = any(path.resolve().is_relative_to(folder) for folder in selected_job_folders)
        order_reference = (
            None if selected_job else selected_order.display_number if selected_order else None
        )
        collect_workbook_documents(path, root, wanted, order_reference, add=add, warnings=warnings)

    collector = DocumentCollector(
        root, collect_workbook,
        order_reference=selected_order.display_number if selected_order else "",
        selected_order_folders=selected_job_folders,
    )
    gathered = collector.gathered
    for part in requested:
        build_id = part.part_build_id
        if not build_id:
            matches = [
                summary for summary in PartBuildStore.list_summaries()
                if (summary["customer"].strip().casefold(), summary["part_number"].strip().casefold(),
                    summary["revision"].strip().casefold()) == (
                    customer.strip().casefold(), part.part_number.strip().casefold(), part.revision.strip().casefold()
                )
            ]
            if matches:
                build_id = max(matches, key=lambda summary: summary["updated_at"])["id"]
        if build_id:
            build = PartBuildStore.load(build_id)
            if build is None:
                raise DocumentStoreError(f"The saved part build for {part.part_number} no longer exists.")
            if ((build.customer or customer).strip().casefold(), build.part_number.strip().casefold(),
                build.revision.strip().casefold()) != (
                customer.strip().casefold(),
                part.part_number.strip().casefold(), part.revision.strip().casefold()
            ):
                raise DocumentStoreError(f"The linked build does not match {customer} / {part.part_number} / {part.revision}.")
            folder = locate_record_folder(root, PART_BUILD, build.entity_id)
            if folder is None:
                folder = root.joinpath(*part_build_target(root, build).parts)
        else:
            relative = revision_folder(
                part_folder(customer_folder_relative(root, customer_by_name(customer)), part.part_number),
                part.revision,
            )
            folder = root.joinpath(*relative.parts)
        collector.scan(folder)

    quote_names: set[str] = set()
    for summary in QuoteStore.list_summaries():
        if summary["customer"].strip().casefold() != customer.strip().casefold():
            continue
        quote = QuoteStore.load(summary["id"])
        if quote is None:
            raise DocumentStoreError("A saved quote no longer exists.")
        identities = {(quote.part_number.strip().casefold(), quote.revision.strip().casefold())}
        identities.update((line.part_number.strip().casefold(), line.revision.strip().casefold())
                          for line in quote.line_items)
        if wanted & identities:
            quote_names.add(quote_report_filename(quote).casefold())
    if quote_names:
        quotes_folder = root.joinpath(*customer_folder_relative(root, customer_by_name(customer)).parts) / "QUOTES"
        if quotes_folder.is_dir():
            for directory, subfolders, files in os.walk(quotes_folder, onerror=walk_error):
                subfolders[:] = sorted(name for name in subfolders if not is_working_file(Path(name)))
                for name in sorted(files):
                    if name.casefold() in quote_names:
                        collector.add(Path(directory) / name, "Quotes")

    if purchase_order_id:
        purchase_order = PurchaseOrderStore.load(purchase_order_id)
        if purchase_order is None:
            raise DocumentStoreError("This purchase order is no longer saved in the database.")
        orders = [purchase_order]
        if purchase_order.order_type == "Release" and purchase_order.blanket_order_id:
            blanket = PurchaseOrderStore.load(purchase_order.blanket_order_id)
            if blanket is None:
                gathered.warnings.append("The release's parent blanket order no longer exists.")
            else:
                orders.append(blanket)
        for order in orders:
            folder = locate_record_folder(root, PURCHASE_ORDER, order.entity_id)
            if folder is None:
                folder = root.joinpath(*purchase_order_target(root, order).parts)
            # Other releases are separate orders, even when their PO numbers are the same.
            if folder.is_dir():
                collector.scan(folder, order_id=order.entity_id, category="PO Attachments")
        for _job, folder in selected_jobs:
            collector.scan(folder, category="Travelers")
    return gathered
