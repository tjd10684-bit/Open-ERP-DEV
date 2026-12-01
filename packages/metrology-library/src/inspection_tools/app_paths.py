from __future__ import annotations

import sys
from pathlib import Path


def get_app_root() -> Path:
    """Return the folder that holds the running application.

    When Metrology is packaged as a frozen executable (e.g. with PyInstaller),
    this is the folder containing the .exe. When running from source, this is
    the ``metrology-library`` package root (the folder containing
    ``pyproject.toml`` and ``config/``).
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    # Source layout is <package_root>/src/inspection_tools/app_paths.py, so
    # three levels up from this file is <package_root> (where config/ lives).
    return Path(__file__).resolve().parent.parent.parent


def get_config_dir() -> Path:
    """Return the folder where user-editable configuration files live.

    Settings, the database list, and lookup lists (categories, manufacturers,
    ...) are stored next to the application itself rather than hidden in a
    per-user profile folder, so a customer can find, back up, and edit their
    own configuration directly - no reinstall or new build required.
    """
    config_dir = get_app_root() / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    return config_dir
