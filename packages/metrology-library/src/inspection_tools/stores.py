"""Metrology record stores. Local mode uses the selected database; API mode injects a remote store."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol
from uuid import UUID

from . import asset_tags, certificates, db
from .models import CalibrationEvent, InspectionTool
from .reference_data import ReferenceData


class MetrologyStore(Protocol):
    def list_tools(self) -> list[InspectionTool]: ...
    def find_tool_by_asset_tag(self, tag: str) -> InspectionTool | None: ...
    def get_tool(self, tool_id: UUID) -> InspectionTool | None: ...
    def add_tool(self, values: dict[str, object]) -> InspectionTool: ...
    def update_tool(self, tool_id: UUID, values: dict[str, object], *, expected_updated_at=None) -> InspectionTool: ...
    def list_calibration_events(self, tool_id: UUID) -> list[CalibrationEvent]: ...
    def get_calibration_event(self, event_id: UUID) -> CalibrationEvent | None: ...
    def record_calibration_event(
        self, tool_id: UUID, values: dict[str, object], certificate_source: str | Path | None = None,
    ) -> CalibrationEvent: ...
    def attach_calibration_certificate(self, event_id: UUID, source: str | Path) -> CalibrationEvent: ...
    def preview_asset_tag(self, category: str) -> str: ...
    def get_tag_settings(self) -> asset_tags.TagSettings: ...
    def set_prefix(self, prefix: str, *, expected: str | None = None) -> str: ...
    def list_type_codes(self) -> list[asset_tags.TypeCode]: ...
    def set_type_code(self, category: str, code: str, *, expected: str | None = None) -> str: ...
    def retag_legacy_tools(self, expected: dict[str, str]) -> dict[str, str]: ...
    def load_lookup_lists(self) -> dict[str, list[str]]: ...
    def set_lookup_list(self, key: str, items: list[str], *, expected: list[str] | None = None) -> None: ...


class LocalMetrologyStore:
    @staticmethod
    def _ensure(connection) -> None:
        db.has_inventory_schema(connection)
        asset_tags.ensure_schema(connection)

    def list_tools(self) -> list[InspectionTool]:
        with db.open_connection() as connection:
            self._ensure(connection)
            return db.list_tools(connection)

    def find_tool_by_asset_tag(self, tag: str) -> InspectionTool | None:
        with db.open_connection() as connection:
            self._ensure(connection)
            return db.find_tool_by_asset_tag(connection, tag)

    def get_tool(self, tool_id: UUID) -> InspectionTool | None:
        with db.open_connection() as connection:
            self._ensure(connection)
            return db.get_tool(connection, tool_id)

    def add_tool(self, values: dict[str, object]) -> InspectionTool:
        with db.open_connection() as connection:
            self._ensure(connection)
            return asset_tags.add_tool_with_new_tag(connection, values)

    def update_tool(self, tool_id: UUID, values: dict[str, object], *, expected_updated_at=None) -> InspectionTool:
        with db.open_connection() as connection:
            self._ensure(connection)
            return db.update_tool(connection, tool_id, values)

    def list_calibration_events(self, tool_id: UUID) -> list[CalibrationEvent]:
        with db.open_connection() as connection:
            self._ensure(connection)
            return db.list_calibration_events(connection, tool_id)

    def get_calibration_event(self, event_id: UUID) -> CalibrationEvent | None:
        with db.open_connection() as connection:
            self._ensure(connection)
            return db.get_calibration_event(connection, event_id)

    def record_calibration_event(
        self, tool_id: UUID, values: dict[str, object], certificate_source: str | Path | None = None,
    ) -> CalibrationEvent:
        return certificates.record_calibration_event(tool_id, values, certificate_source)

    def attach_calibration_certificate(self, event_id: UUID, source: str | Path) -> CalibrationEvent:
        return certificates.attach_calibration_certificate(event_id, source)

    def preview_asset_tag(self, category: str) -> str:
        with db.open_connection() as connection:
            self._ensure(connection)
            return asset_tags.preview_asset_tag(connection, category)

    def get_tag_settings(self) -> asset_tags.TagSettings:
        with db.open_connection() as connection:
            self._ensure(connection)
            return asset_tags.get_settings(connection)

    def set_prefix(self, prefix: str, *, expected: str | None = None) -> str:
        with db.open_connection() as connection:
            self._ensure(connection)
            return asset_tags.set_prefix(connection, prefix, expected=expected)

    def list_type_codes(self) -> list[asset_tags.TypeCode]:
        categories = ReferenceData(db.get_database_path()).get_categories()
        with db.open_connection() as connection:
            self._ensure(connection)
            return asset_tags.list_type_codes(connection, categories)

    def set_type_code(self, category: str, code: str, *, expected: str | None = None) -> str:
        categories = ReferenceData(db.get_database_path()).get_categories()
        with db.open_connection() as connection:
            self._ensure(connection)
            return asset_tags.set_type_code(
                connection, category, code, expected=expected, known_categories=categories,
            )

    def retag_legacy_tools(self, expected: dict[str, str]) -> dict[str, str]:
        with db.open_connection() as connection:
            self._ensure(connection)
            return asset_tags.retag_legacy_tools(connection, expected)

    def load_lookup_lists(self) -> dict[str, list[str]]:
        return ReferenceData(db.get_database_path()).load()

    def set_lookup_list(self, key: str, items: list[str], *, expected: list[str] | None = None) -> None:
        reference = ReferenceData(db.get_database_path())
        current = reference.load()
        if expected is not None and current.get(key) != expected:
            raise RuntimeError(f"The {key} list changed on another computer. Reopen Manage Lookup Lists.")
        if key == "categories":
            reference.set_categories(items)
        elif key == "manufacturers":
            reference.set_manufacturers(items)
        else:
            raise ValueError(f"Unknown lookup list: {key}")


_active: MetrologyStore = LocalMetrologyStore()


def active() -> MetrologyStore:
    return _active


def configure(store: MetrologyStore | None) -> None:
    global _active
    _active = store if store is not None else LocalMetrologyStore()
