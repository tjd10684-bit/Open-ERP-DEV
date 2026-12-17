"""Version, error log, and crash reporting for the Open ERP window.

Testers run a windowed build with no console, so unexpected errors are written to a per-user
log (``%APPDATA%\\Open ERP\\logs``) and shown in a dialog instead of disappearing.
"""

from __future__ import annotations

import logging
import platform
import sys
import tkinter as tk
from logging.handlers import RotatingFileHandler
from pathlib import Path
from tkinter import messagebox

from qms_common.database import get_config_dir

from . import __version__

LOG_FILE_NAME = "open-erp.log"
OUTPUT_FILE_NAME = "open-erp-output.log"
COPYRIGHT_NOTICE = "Copyright (C) 2026 TD Manufacturing."
# Where every release's matching source code is published, as the AGPL requires.
SOURCE_URL = "https://github.com/tjd10684-bit/Open-ERP-Downloads/releases"
logger = logging.getLogger("open_erp")


def log_dir() -> Path:
    path = get_config_dir() / "logs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def log_path() -> Path:
    return log_dir() / LOG_FILE_NAME


def is_packaged() -> bool:
    return bool(getattr(sys, "frozen", False))


def setup_logging() -> Path:
    """Start the rotating error log and capture stray output and uncaught errors."""
    path = log_path()
    handler = next((
        existing for existing in logger.handlers
        if isinstance(existing, RotatingFileHandler) and Path(existing.baseFilename) == path
    ), None)
    if handler is None:
        handler = RotatingFileHandler(path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
    # The local API runs on asyncio and uvicorn; their failures belong in the same log.
    for name in ("asyncio", "uvicorn"):
        library_logger = logging.getLogger(name)
        if handler not in library_logger.handlers:
            library_logger.addHandler(handler)
    # A windowed build has no console; libraries that write to stdout/stderr would fail.
    if sys.stdout is None or sys.stderr is None:
        stream = open(path.with_name(OUTPUT_FILE_NAME), "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = stream
        if sys.stderr is None:
            sys.stderr = stream
    sys.excepthook = lambda exc_type, exc, tb: log_exception("Uncaught error", exc_type, exc, tb)
    logger.info(
        "Open ERP %s starting (%s, Python %s, %s)",
        __version__, "packaged" if is_packaged() else "source", platform.python_version(), platform.platform(),
    )
    return path


def log_exception(message: str, exc_type, exc, tb) -> None:
    logger.error(message, exc_info=(exc_type, exc, tb))


def install_error_handler(root: tk.Tk) -> None:
    """Log Tk callback errors and tell the user where the details went."""

    def report(exc_type, exc, tb) -> None:
        log_exception("Unhandled error in the Open ERP window", exc_type, exc, tb)
        try:
            if not root.winfo_exists():
                return
            messagebox.showerror(
                "Open ERP Error",
                f"Something went wrong:\n\n{exc}\n\nDetails were saved to:\n{log_path()}\n\n"
                "Please send that file along with what you were doing.",
                parent=root,
            )
        except tk.TclError:
            pass

    root.report_callback_exception = report


def license_folder() -> Path | None:
    """The folder holding LICENSE and THIRD-PARTY-NOTICES.txt: the install folder, or the source tree."""
    folder = Path(sys.executable).parent if is_packaged() else Path(__file__).resolve().parents[4]
    return folder if (folder / "LICENSE").is_file() else None


def about_text(database_path: Path | str | None) -> str:
    folder = license_folder()
    lines = [
        f"Open ERP version {__version__}",
        "Installed build" if is_packaged() else "Running from source",
        "",
        COPYRIGHT_NOTICE,
        "Open ERP is free software, licensed under the GNU Affero General Public License, "
        "version 3 or (at your option) any later version. It comes with NO WARRANTY.",
        "",
    ]
    if folder:
        what = "licence and third-party notices are" if (folder / "THIRD-PARTY-NOTICES.txt").is_file() else "licence is"
        lines += [f"The full {what} in:\n{folder}", ""]
    lines += [
        f"Source code for this version:\n{SOURCE_URL}",
        "",
        f"Database:\n{database_path or '(none selected)'}",
        "",
        f"Error log:\n{log_path()}",
    ]
    return "\n".join(lines)
