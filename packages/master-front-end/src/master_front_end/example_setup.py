"""Where the example database lives, and creating it on first run or on request."""

from __future__ import annotations

import logging
import os
from pathlib import Path

from qms_common.database import DatabaseRegistry

logger = logging.getLogger(__name__)

EXAMPLE_FILENAME = "Example.sqlite3"


def example_database_path() -> Path:
    return Path.home() / "Documents" / "Open ERP Example" / EXAMPLE_FILENAME


def create_example_database(path: str | Path | None = None, *, replace: bool = False) -> Path:
    """Build the example database at ``path``; an existing copy is kept unless ``replace``."""
    from .example_data import build_example_database

    target = Path(path) if path else example_database_path()
    if target.exists() and not replace:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.with_name(f"{target.stem}.building{target.suffix}")
    staging.unlink(missing_ok=True)
    try:
        build_example_database(staging)
        os.replace(staging, target)
    finally:
        staging.unlink(missing_ok=True)
    return target


def register_example_on_first_run(registry: DatabaseRegistry) -> Path | None:
    """On a computer with no databases listed yet, create the example and select it."""
    databases = registry.load()["databases"]
    if databases:
        return None
    try:
        path = create_example_database()
        registry.remember(path)
    except Exception:  # noqa: BLE001 - a broken example must never block startup.
        logger.exception("Could not create the example database")
        return None
    return path
