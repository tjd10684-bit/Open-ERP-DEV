"""Launch the Qt workspace chooser and read-only client."""

import argparse
import logging
import sys

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from erp_api.client import ApiError
from master_front_end.diagnostics import setup_logging

from .company_profile import apply_window_icon
from .connection import WorkspaceDialog
from .shell import MasterQtShell

logger = logging.getLogger(__name__)

def main() -> int:
    parser = argparse.ArgumentParser(description="Open ERP Qt client migration")
    parser.add_argument("--layout", action="store_true", help="preview the shell without connecting a workspace")
    args = parser.parse_args()
    setup_logging()
    app = QApplication(sys.argv[:1])
    app.setStyle("Fusion")
    apply_window_icon()
    preview = MasterQtShell()
    session = None
    try:
        if args.layout:
            window = preview
        else:
            chooser = WorkspaceDialog(preview)
            if chooser.exec() != QDialog.DialogCode.Accepted:
                return 0
            session = chooser.session
            try:
                # Like Tk, the workspace's own icon replaces the default once it is open.
                apply_window_icon(session.client.company_profile().application_icon)
            except (ApiError, OSError, ValueError) as error:
                logger.warning("Could not load the company profile for the window icon; using the default: %s", error)
            window = MasterQtShell(session.access, session=session)
        window.show()
        if not args.layout:
            window.update_checker.schedule_startup()
            if session.local_server is not None:
                QTimer.singleShot(500, window.offer_drafts)
                QTimer.singleShot(1000, lambda: window.show_todo(automatic=True))
                window.start_cleanup_reminders()
        return app.exec()
    finally:
        if session is not None:
            try:
                session.close()
            except (RuntimeError, OSError, ValueError) as error:
                logger.exception("Could not close Qt workspace session")
                QMessageBox.warning(None, "Workspace Sign Out", str(error))


if __name__ == "__main__":
    raise SystemExit(main())
