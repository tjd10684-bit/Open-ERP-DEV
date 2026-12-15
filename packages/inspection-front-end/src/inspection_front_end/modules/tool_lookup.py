"""Read calibrated-tool asset tags from the selected Open ERP database.

This module queries the shared tool inventory without modifying it.
"""

from __future__ import annotations

from datetime import date

from qms_common.database import (
    DatabaseError, get_database_path, get_database_target, open_connection, table_exists,
)


def asset_option_matches(option, asset_tag: str, asset_id: str = "") -> bool:
    if asset_id:
        return option.get("id") == asset_id
    return asset_tag.casefold() in {
        str(value).casefold() for value in [option["tag"], *option.get("aliases", [])]
    }


def asset_options_for_method(options, method: str, *, requires_category: bool = True):
    if not requires_category:
        return list(options)
    method = method.strip().casefold()
    return [
        option for option in options
        if method and option.get("category", "").strip().casefold() == method
    ]


def _active_database_path():
    try:
        database_path = get_database_path()
    except RuntimeError:
        return None
    except DatabaseError:
        return get_database_target()  # PostgreSQL has no local file to check.
    return database_path if database_path.is_file() else None


def load_asset_tag_options():
    """Return calibrated tools with tag, name, display and category.

    Unserviceable, retired, and overdue tools are excluded. An unconfigured database
    yields no options; query failures are reported to the caller.
    """
    from ..stores import active

    return active().metrology.asset_options()


def local_asset_tag_options():
    database_path = _active_database_path()
    if not database_path:
        return []

    try:
        with open_connection(database_path) as connection:
            if not table_exists(connection, "inspection_tools"):
                return []
            cursor = connection.execute(
                "SELECT id, asset_tag, name, category FROM inspection_tools "
                "WHERE status = 'serviceable' "
                "AND (next_calibration_due_on IS NULL OR next_calibration_due_on >= ?) "
                "ORDER BY asset_tag",
                (date.today().isoformat(),),
            )
            rows = cursor.fetchall()
            aliases = {}
            if table_exists(connection, "metrology_tag_aliases"):
                for alias, tool_id in connection.execute("SELECT tag, tool_id FROM metrology_tag_aliases"):
                    aliases.setdefault(tool_id, []).append(alias)
    except DatabaseError as error:
        raise RuntimeError(f"Could not load Metrology asset choices: {error}") from error

    options = []
    for tool_id, tag, name, category in rows:
        tag = str(tag) if tag is not None else ""
        name = str(name) if name is not None else ""
        options.append({
            "id": tool_id,
            "tag": tag,
            "aliases": aliases.get(tool_id, []),
            "name": name,
            "display": f"{tag} - {name}" if tag else name,
            "category": str(category or "").strip(),
        })
    return options
