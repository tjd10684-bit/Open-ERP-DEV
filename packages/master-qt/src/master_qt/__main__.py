"""Launch the Qt workspace chooser and read-only client."""

import argparse
import logging
import sys

from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from master_front_end.diagnostics import setup_logging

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
            window = MasterQtShell(session.access, session=session)
        window.show()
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
