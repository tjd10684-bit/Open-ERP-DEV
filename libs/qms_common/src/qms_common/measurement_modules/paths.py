"""Per-user folders for module programs, module settings and module logs."""

from __future__ import annotations

import os
from pathlib import Path

HOME_ENVIRONMENT_VARIABLE = "OPEN_ERP_MODULES_HOME"


def modules_home() -> Path:
    """``%LOCALAPPDATA%\\Open ERP``, outside the install folder that every update replaces."""
    override = os.environ.get(HOME_ENVIRONMENT_VARIABLE, "").strip()
    if override:
        return Path(override)
    local = os.environ.get("LOCALAPPDATA", "").strip()
    return (Path(local) if local else Path.home() / "AppData" / "Local") / "Open ERP"


def modules_root() -> Path:
    return modules_home() / "modules"


def module_data_dir(module_id: str) -> Path:
    """Settings a module keeps across its own updates and removal."""
    return modules_home() / "module-data" / module_id


def module_log_path(module_id: str) -> Path:
    return modules_home() / "module-logs" / f"{module_id}.log"
