"""Recorded equipment evidence, independent of later plan or calibration changes."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from qms_common.database import open_connection, table_exists
from qms_common.inspection_documents import certificate_link as certificate_link


@dataclass(frozen=True)
class AssetEvidence:
    name: str = ""
    event_id: str = ""
    certificate_number: str = ""
    certificate_path: str = ""
    asset_id: str = ""
    current_tag: str = ""


def _find_tool(connection, tag: str, asset_id: str = ""):
    if asset_id:
        rows = connection.execute("SELECT * FROM inspection_tools WHERE id = ?", (asset_id,)).fetchall()
    else:
        rows = connection.execute(
            "SELECT * FROM inspection_tools WHERE LOWER(asset_tag) = LOWER(?)", (tag,),
        ).fetchall()
        if table_exists(connection, "metrology_tag_aliases"):
            aliases = connection.execute(
                "SELECT t.* FROM metrology_tag_aliases a JOIN inspection_tools t ON t.id=a.tool_id "
                "WHERE LOWER(a.tag) = LOWER(?)", (tag,),
            ).fetchall()
            rows = list({row["id"]: row for row in [*rows, *aliases]}.values())
    if len(rows) != 1:
        raise ValueError(f"Asset {tag or asset_id!r} is missing or ambiguous in Metrology.")
    return rows[0]


def asset_evidence(
    tag: str, measured_on: str, expected_category: str | None = None, *, asset_id: str = "",
) -> AssetEvidence:
    """Select the calibration effective on the measurement date, never a future event."""
    from ..stores import active

    return active().metrology.asset_evidence(tag, measured_on, expected_category, asset_id=asset_id)


def local_asset_evidence(
    tag: str, measured_on: str, expected_category: str | None = None, *, asset_id: str = "",
) -> AssetEvidence:
    if not tag.strip() and not asset_id:
        raise ValueError("Select an Asset Tag before recording a Pass/Fail measurement.")
    if expected_category is not None and not expected_category.strip():
        raise ValueError("Set the characteristic's Inspection Method to a Metrology category before recording Pass/Fail.")
    day = date.fromisoformat(measured_on[:10])
    with open_connection() as connection:
        if not table_exists(connection, "inspection_tools"):
            raise ValueError("No Metrology asset inventory is available in the selected database.")
        tool = _find_tool(connection, tag, asset_id)
        if not (tool["asset_tag"] or "").strip():
            raise ValueError("The selected Metrology tool has no asset tag.")
        if expected_category is not None and (tool["category"] or "").strip().casefold() != expected_category.strip().casefold():
            raise ValueError(f"Asset {tag} has category {tool['category']!r}; this characteristic requires "
                             f"{expected_category!r}. Select a matching asset or correct the inspection plan.")
        if tool["status"] != "serviceable":
            raise ValueError(f"Asset {tag} is not serviceable. Select another asset.")
        if tool["last_calibrated_on"] and tool["last_calibrated_on"] > day.isoformat():
            raise ValueError(f"Asset {tag}'s calibration date is in the future.")
        if tool["next_calibration_due_on"] and tool["next_calibration_due_on"] < day.isoformat():
            raise ValueError(f"Asset {tag} is overdue for calibration. Select another asset.")
        if not table_exists(connection, "calibration_events"):
            return AssetEvidence(name=tool["name"], asset_id=tool["id"], current_tag=tool["asset_tag"] or "")
        events = connection.execute(
            "SELECT * FROM calibration_events WHERE tool_id = ? AND performed_on <= ? "
            "ORDER BY performed_on DESC, created_at DESC, id DESC",
            (tool["id"], day.isoformat()),
        ).fetchall()
        if not events:
            return AssetEvidence(name=tool["name"], asset_id=tool["id"], current_tag=tool["asset_tag"] or "")
        event = events[0]
        if event["next_due_on"] and event["next_due_on"] < day.isoformat():
            raise ValueError(f"Asset {tag}'s calibration was overdue on {day}. Select another asset.")
        return AssetEvidence(
            name=tool["name"], event_id=event["id"],
            certificate_number=event["certificate_number"] or "",
            certificate_path=(event["certificate_path"] or "") if "certificate_path" in event.keys() else "",
            asset_id=tool["id"], current_tag=tool["asset_tag"] or "",
        )


def same_asset(tag: str, asset_id: str) -> bool:
    """Resolve a historical tag without guessing when it is missing or ambiguous."""
    from ..stores import active

    return active().metrology.same_asset(tag, asset_id)


def local_same_asset(tag: str, asset_id: str) -> bool:
    if not tag or not asset_id:
        return False
    with open_connection() as connection:
        if not table_exists(connection, "inspection_tools"):
            return False
        try:
            return _find_tool(connection, tag)["id"] == asset_id
        except ValueError:
            return False
