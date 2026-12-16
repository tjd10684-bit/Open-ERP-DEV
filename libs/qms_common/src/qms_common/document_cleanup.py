"""Shared cleanup provenance and reminder state, included in document recovery exports."""

from __future__ import annotations

import sqlite3
from datetime import date

from . import desktop_api
from .database import open_connection, schema_setup


@schema_setup
def ensure_schema(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS deleted_part_folders (
            root_id TEXT NOT NULL,
            part_build_id TEXT NOT NULL,
            folder_path TEXT NOT NULL,
            customer TEXT NOT NULL,
            part_number TEXT NOT NULL,
            revision TEXT NOT NULL,
            deleted_at TEXT NOT NULL,
            cleaned_at TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (root_id, part_build_id)
        )"""
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS document_cleanup_reminders (
            root_id TEXT PRIMARY KEY,
            reviewed_month TEXT NOT NULL
        )"""
    )


def reminder_due(root_id: str, today: date | None = None) -> bool:
    today = today or date.today()
    client = desktop_api.current()
    if client is not None:
        return client._get("/v1/documents/reminder", {"root_id": root_id, "today": today.isoformat()})["due"]
    month = today.strftime("%Y-%m")
    with open_connection() as connection:
        ensure_schema(connection)
        row = connection.execute(
            "SELECT reviewed_month FROM document_cleanup_reminders WHERE root_id=?", (root_id,),
        ).fetchone()
    return row is None or row["reviewed_month"] < month


def acknowledge_reminder(root_id: str, today: date | None = None) -> None:
    today = today or date.today()
    client = desktop_api.current()
    if client is not None:
        client._put("/v1/documents/reminder", {"root_id": root_id, "today": today.isoformat()})
        return
    with open_connection() as connection:
        ensure_schema(connection)
        connection.execute(
            """INSERT INTO document_cleanup_reminders VALUES (?, ?)
               ON CONFLICT(root_id) DO UPDATE SET reviewed_month=excluded.reviewed_month""",
            (root_id, today.strftime("%Y-%m")),
        )
