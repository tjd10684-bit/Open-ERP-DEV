"""Launch the Qt workspace chooser and read-only client."""

import argparse
import logging
import sys

from PySide6.QtCore import QObject, QTimer, Qt, Signal, Slot
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from erp_api.client import ApiError
from master_front_end.diagnostics import log_exception, log_path, setup_logging
from qms_common.measurement_modules.host import stop_measurement_modules

from .company_profile import apply_window_icon
from .connection import WorkspaceDialog
from .shell import MasterQtShell
from .updates import check_previous_install
from .wheel_guard import install_wheel_guard

logger = logging.getLogger(__name__)


class ErrorReporter(QObject):
    raised = Signal(str)

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self.raised.connect(self.show_error, Qt.ConnectionType.QueuedConnection)

    def report(self, exc_type, error, traceback) -> None:
        log_exception("Unhandled error in the Open ERP window", exc_type, error, traceback)
        self.raised.emit(str(error))

    @Slot(str)
    def show_error(self, message: str) -> None:
        QMessageBox.critical(
            None, "Open ERP Error",
            f"Something went wrong:\n\n{message}\n\nDetails were saved to:\n{log_path()}\n\n"
            "Please send that file along with what you were doing.",
        )


def workspace_chooser(preview: MasterQtShell) -> WorkspaceDialog:
    """The startup chooser as a window of its own, so Windows gives it a taskbar button.

    A window owned by another (even a hidden one) gets no taskbar button, so the chooser has no
    parent and takes the shell's theme directly instead of inheriting it.
    """
    chooser = WorkspaceDialog(None)
    chooser.setPalette(preview.palette())
    chooser.setStyleSheet(preview.styleSheet())
    return chooser


def main() -> int:
    parser = argparse.ArgumentParser(description="Open ERP Qt desktop client")
    parser.add_argument("--layout", action="store_true", help="preview the shell without connecting a workspace")
    args = parser.parse_args()
    setup_logging()
    app = QApplication(sys.argv[:1])
    app.setStyle("Fusion")
    install_wheel_guard(app)
    reporter = ErrorReporter(app)
    sys.excepthook = reporter.report
    apply_window_icon()
    session = None
    measurements_started = False
    try:
        preview = MasterQtShell()
        if args.layout:
            window = preview
        else:
            chooser = workspace_chooser(preview)
            check_previous_install(chooser)
            chooser.update_checker.schedule_startup()
            if chooser.exec() != QDialog.DialogCode.Accepted:
                return 0
            session = chooser.session
            try:
                # Like Tk, the workspace's own icon replaces the default once it is open.
                apply_window_icon(session.client.company_profile().application_icon)
            except (ApiError, OSError, ValueError) as error:
                logger.warning("Could not load the company profile for the window icon; using the default: %s", error)
            window = MasterQtShell(session.access, session=session)
            if window.modules:
                from .quality_builder import start_measurement_helpers

                start_measurement_helpers()
                measurements_started = True
        window.show()
        if not args.layout:
            window.update_checker.schedule_startup(chooser.update_checker)
            if window.modules:
                window.cpi_startup.schedule_startup()
                QTimer.singleShot(500, window.offer_drafts)
                QTimer.singleShot(1000, lambda: window.show_todo(automatic=True))
                window.start_cleanup_reminders()
        return app.exec()
    except Exception as error:  # noqa: BLE001 - unexpected startup errors must be visible in windowed builds.
        log_exception("Unhandled error starting Open ERP", *sys.exc_info())
        reporter.show_error(str(error))
        return 1
    finally:
        if measurements_started:
            try:
                stop_measurement_modules()
            except (RuntimeError, OSError, ValueError) as error:
                logger.exception("Could not stop measurement modules")
                QMessageBox.warning(None, "Measurement Modules", str(error))
        if session is not None:
            try:
                session.close()
            except (RuntimeError, OSError, ValueError) as error:
                logger.exception("Could not close Qt workspace session")
                QMessageBox.warning(None, "Workspace Sign Out", str(error))


if __name__ == "__main__":
    raise SystemExit(main())
