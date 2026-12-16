"""Database operations for document workflows. Only the workstation accesses folders."""

from datetime import date
from pathlib import PureWindowsPath

from fastapi import FastAPI
from pydantic import BaseModel, field_validator

from job_traveler.persistence import JobStore
from part_builder import folder_cleanup as cleanup
from qms_common import document_cleanup, record_folders
from qms_common.document_store import DocumentStoreError
from qms_common.inspection_documents import calibration_link


class FolderLink(BaseModel):
    link: str

    @field_validator("link", "old_link", check_fields=False)
    @classmethod
    def relative_link(cls, value: str) -> str:
        path = PureWindowsPath(value)
        if path.anchor or not path.parts or ".." in path.parts or path.as_posix() != value:
            raise ValueError("Expected a root-relative document link.")
        return value


class RecordLink(FolderLink):
    record_type: str
    record_id: str


class MovedLink(RecordLink):
    old_link: str


class Reminder(BaseModel):
    root_id: str
    today: date


class CleanupCheck(BaseModel):
    root_id: str
    part_id: str
    part_number: str
    revision: str
    deleting: bool


class DeletedFolder(BaseModel):
    root_id: str
    part_id: str
    deleted_at: str


class RenamedFolder(FolderLink):
    root_id: str
    part_id: str
    old_link: str


def register(app: FastAPI) -> None:
    @app.get("/v1/documents/jobs")
    def jobs(purchase_order_id: str | None = None) -> dict:
        return {"jobs": JobStore.list_summaries() if purchase_order_id is None
                else JobStore.list_for_purchase_order(purchase_order_id)}

    @app.get("/v1/documents/calibration")
    def certificate(event_id: str) -> dict:
        return {"link": calibration_link(event_id)}

    @app.get("/v1/documents/folder")
    def folder(record_type: str, record_id: str) -> dict:
        return {"link": record_folders.get_record_folder(record_type, record_id)}

    @app.put("/v1/documents/folder", status_code=204)
    def save_folder(body: RecordLink) -> None:
        record_folders.set_record_folder(body.record_type, body.record_id, body.link)

    @app.put("/v1/documents/move", status_code=204)
    def move_folder(body: MovedLink) -> None:
        record_folders.move_folder_links(body.record_type, body.record_id, body.old_link, body.link)

    @app.get("/v1/documents/reminder")
    def reminder(root_id: str, today: date) -> dict:
        return {"due": document_cleanup.reminder_due(root_id, today)}

    @app.put("/v1/documents/reminder", status_code=204)
    def acknowledge(body: Reminder) -> None:
        document_cleanup.acknowledge_reminder(body.root_id, body.today)

    @app.get("/v1/documents/cleanup")
    def inventory(root_id: str) -> dict:
        with cleanup.cleanup_transaction() as connection:
            return cleanup.cleanup_inventory(connection, root_id)

    @app.post("/v1/documents/cleanup/check")
    def check(body: CleanupCheck) -> dict:
        with cleanup.cleanup_transaction() as connection:
            try:
                return cleanup.cleanup_protections(connection, **body.model_dump())
            except DocumentStoreError as error:
                return {"blocked": str(error)}

    @app.put("/v1/documents/cleanup/deleted", status_code=204)
    def deleted(body: DeletedFolder) -> None:
        with cleanup.cleanup_transaction(write=True) as connection:
            cleanup.mark_cleaned(connection, **body.model_dump())

    @app.put("/v1/documents/cleanup/renamed", status_code=204)
    def renamed(body: RenamedFolder) -> None:
        with cleanup.cleanup_transaction(write=True) as connection:
            cleanup.mark_renamed(connection, **body.model_dump())
