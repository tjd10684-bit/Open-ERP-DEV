"""Entry point for the Open ERP master front end."""

import os
import sqlite3
import sys
import tkinter as tk
from pathlib import Path
from tkinter import messagebox

from erp_api.access import FULL_ACCESS, Access, sign_in
from inspection_tools import db as metrology_db
from qms_common.database import (
    DatabaseRegistry, configure_database, create_database_file,
)
from qms_common.database_picker import choose_database
from qms_common.measurement_modules.host import start_measurement_modules, stop_measurement_modules
from qms_common.theme import apply_saved_theme
from qms_common import sync_guard
from . import __version__
from .application_icon import set_window_icon as _set_window_icon
from .diagnostics import log_exception, log_path, logger, setup_logging
from .example_setup import create_example_database, example_database_path, register_example_on_first_run
from .shell import MasterShell
from .recovery import recover_database_dialog
from .sync_guard_dialog import confirm_safe_to_open
from .workspace_startup import prepare_database as _prepare_database, start_local_api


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


def _is_shared_database_file(database_path) -> bool:
    """Real local database files get the synced-copy check; the example database does not."""
    if not isinstance(database_path, Path) or not database_path.is_file():
        return False
    example = example_database_path()
    return not (example.exists() and database_path.resolve() == example.resolve())


def _api_enabled() -> bool:
    """Source runs and installed builds use the local API by default.

    ``OPEN_ERP_API=0`` forces direct database access and ``OPEN_ERP_API=1`` forces the API.
    """
    setting = os.environ.get("OPEN_ERP_API", "").strip()
    if setting in ("0", "1"):
        return setting == "1"
    return True


def _start_local_api(database_path: Path):
    return start_local_api(database_path, prepare_workspace=_prepare_database)


def _check_libraries(root: tk.Tk, folder: Path) -> list[str]:
    """Exercise the lazily loaded libraries that opening a module does not touch."""

    def write_pdf_with_barcode() -> None:
        from reportlab.graphics.barcode import createBarcodeDrawing
        from reportlab.graphics.shapes import Drawing
        from reportlab.graphics import renderPDF
        from reportlab.pdfgen import canvas

        pdf = canvas.Canvas(str(folder / "check.pdf"))
        pdf.drawString(72, 720, "Open ERP self-test")
        renderPDF.draw(createBarcodeDrawing("Code128", value="SELFTEST"), pdf, 72, 600)
        renderPDF.draw(createBarcodeDrawing("QR", value="SELFTEST"), pdf, 72, 400)
        pdf.save()
        assert isinstance(createBarcodeDrawing("Code128", value="X"), Drawing)

    def read_pdf() -> None:
        import fitz

        with fitz.open(folder / "check.pdf") as document:
            document[0].get_pixmap(dpi=36)

    def write_workbook() -> None:
        from openpyxl import Workbook, load_workbook

        workbook = Workbook()
        workbook.active["A1"] = "Open ERP"
        workbook.save(folder / "check.xlsx")
        load_workbook(folder / "check.xlsx").close()

    def load_drag_and_drop() -> None:
        from qms_common.file_field import enable_drag_and_drop

        if not enable_drag_and_drop(root):
            raise RuntimeError("tkdnd could not be loaded")

    def write_sales_document() -> None:
        from customer_registry.customer_model import Customer
        from .sales_documents import contact_document, save_new_document

        save_new_document(folder / "contact-notes.docx", contact_document(Customer(name="Self-test")))

    failures: list[str] = []
    for name, check in (
        ("PDF and barcodes", write_pdf_with_barcode),
        ("PDF reader", read_pdf),
        ("Excel files", write_workbook),
        ("Sales Word template", write_sales_document),
        ("drag and drop", load_drag_and_drop),
    ):
        try:
            check()
            logger.info("Self-test checked %s", name)
        except Exception as error:  # noqa: BLE001
            logger.exception("Self-test check failed: %s", name)
            failures.append(f"{name}: {error}")
    return failures


def run_self_test() -> int:
    """Open every module against a throwaway database; return 0 if all of them load.

    ``OpenERP.exe --self-test`` checks an installed build without touching real data. Dialogs
    are logged and auto-answered so nothing waits for a click. Results go to the error log.
    """
    from tkinter import simpledialog
    from .module_registry import MODULES

    setup_logging()
    failures: list[str] = []

    def quiet(name: str, answer=None):
        def respond(*args, **_kwargs):
            logger.info("Self-test dialog %s: %s", name, " | ".join(str(arg) for arg in args[:2]))
            if name == "showerror":
                details = " | ".join(str(arg) for arg in args[:2])
                if not details:
                    details = f"{_kwargs.get('title', '')}: {_kwargs.get('message', '')}"
                failures.append(f"error dialog: {details}")
            return answer
        return respond

    patched: list[tuple[object, str, object]] = []
    for target, names, answer in (
        (messagebox, ("showinfo", "showwarning", "showerror"), None),
        (messagebox, ("askyesno", "askokcancel", "askyesnocancel", "askretrycancel", "askquestion"), False),
        (simpledialog, ("askstring", "askinteger", "askfloat"), None),
    ):
        for name in names:
            patched.append((target, name, getattr(target, name)))
            setattr(target, name, quiet(name, answer))

    try:
        failures.extend(_run_self_test_session(MODULES))
    finally:
        for target, name, original in patched:
            setattr(target, name, original)
    if failures:
        logger.error("Self-test FAILED: %s", "; ".join(failures))
        return 1
    logger.info("Self-test passed: %d modules opened", len(MODULES))
    return 0


def _run_self_test_session(modules) -> list[str]:
    import tempfile
    from qms_common import database
    from .module_registry import set_api_client

    previous_database = database._database_path
    previous_metrology_database = metrology_db._database_path
    failures: list[str] = []
    local_api_server = None
    with tempfile.TemporaryDirectory(prefix="open-erp-self-test-") as folder:
        database_path = create_database_file(Path(folder) / "self-test.sqlite3")
        configure_database(database_path)
        root = tk.Tk()
        try:
            _set_window_icon(root)
            apply_saved_theme(root)

            def record(exc_type, exc, tb) -> None:
                log_exception("Self-test callback error", exc_type, exc, tb)
                failures.append(f"callback: {exc}")

            root.report_callback_exception = record
            api_client = None
            if _api_enabled():
                local_api_server, api_client = _start_local_api(database_path)
                logger.info("Self-test is using the local API")
            else:
                _prepare_database(database_path)
            shell = MasterShell(root, api_client=api_client)
            root.update()
            for module in modules:
                try:
                    shell.open_module(module.module_id)
                    root.update()
                    logger.info("Self-test opened %s", module.module_id)
                except Exception as error:  # noqa: BLE001 - report every module, then fail.
                    logger.exception("Self-test could not open %s", module.module_id)
                    failures.append(f"{module.module_id}: {error}")
            failures.extend(_check_libraries(root, Path(folder)))
        except Exception as error:  # noqa: BLE001
            logger.exception("Self-test startup failed")
            failures.append(f"startup: {error}")
        finally:
            root.destroy()
            # The shell routed shared screens through this temporary API and database.
            set_api_client(None)
            if local_api_server is not None:
                local_api_server.stop()
            configure_database(previous_database)
            metrology_db.configure_database(previous_metrology_database)
    return failures


def main() -> None:
    if "--self-test" in sys.argv[1:]:
        sys.exit(run_self_test())
    setup_logging()
    root = tk.Tk()
    root.withdraw()
    install_error_handler(root)
    _set_window_icon(root)
    apply_saved_theme(root)
    try:
        registry = DatabaseRegistry()
        if register_example_on_first_run(registry) is not None:
            logger.info("Created the example database for first run")
    except (RuntimeError, OSError) as error:
        logger.exception("Startup failed while choosing a database")
        messagebox.showerror("Open ERP Startup Failed", str(error), parent=root)
        root.destroy()
        return
    signed_in: list[Access] = [FULL_ACCESS]
    api_enabled = _api_enabled()

    def authorize(path: Path, employee_number: str) -> None:
        # The made-up example database is for trying things out, so it never asks.
        example = example_database_path()
        same_file = example.exists() and path.resolve() == example.resolve()
        signed_in[0] = FULL_ACCESS if same_file else sign_in(path, employee_number)

    def open_servers(parent: tk.Misc) -> None:
        from .server_workspace_dialog import show_server_workspaces

        show_server_workspaces(parent)

    while True:
        try:
            database_path = choose_database(
                root, registry, example_path=example_database_path(),
                create_example=lambda replace: create_example_database(replace=replace),
                recover_database=recover_database_dialog, authorize=authorize, workspace_view=True,
                open_server_workspaces=open_servers,
            )
            if database_path is None:
                root.destroy()
                return
        except (RuntimeError, OSError, sqlite3.Error) as error:
            logger.exception("Startup failed while choosing the database")
            messagebox.showerror("Open ERP Startup Failed", str(error), parent=root)
            root.destroy()
            return
        guarded = _is_shared_database_file(database_path)
        if guarded:
            safe, adopt = confirm_safe_to_open(root, database_path)
            if not safe:
                logger.info("Start-up stopped by the synced-copy check for %s", database_path)
                configure_database(None)
                root.destroy()
                return
        local_api_server = None
        api_client = None
        try:
            if api_enabled:
                local_api_server, api_client = _start_local_api(database_path)
            else:
                _prepare_database(database_path)
        except (ImportError, RuntimeError, OSError, sqlite3.Error) as error:
            logger.exception("Startup failed while preparing the workspace")
            if local_api_server is not None:
                local_api_server.stop()
            configure_database(None)
            messagebox.showerror(
                "Unable to Prepare Workspace",
                f"{error}\n\nReturning to the workspace chooser. "
                "Use Recover Database... to recover a backup to a new file.",
                parent=root,
            )
            continue
        break

    if guarded:
        try:
            sync_guard.begin_session(database_path, adopt=adopt)
        except (RuntimeError, OSError, sqlite3.Error):
            logger.exception("Could not start the synced-copy check for %s", database_path)
    logger.info("Using database %s", database_path)
    if signed_in[0].employee_name:
        logger.info("Signed in as %s", signed_in[0].employee_name)
    shell = None
    try:
        try:
            start_measurement_modules(__version__)
        except Exception:  # noqa: BLE001 - device modules must never stop Open ERP from opening.
            logger.exception("Could not start measurement modules")
        shell = MasterShell(root, access=signed_in[0], api_client=api_client)
        root.deiconify()
        root.after(500, shell.offer_drafts)
        root.after(1000, lambda: shell.show_todo(automatic=True))
        shell.update_checker.schedule_startup()
        shell.cpi_updater.schedule_startup()
        root.mainloop()
    finally:
        if shell is not None:
            shell.stop_agent_api()
        if local_api_server is not None:
            local_api_server.stop()
        stop_measurement_modules()
        sync_guard.end_session()


if __name__ == "__main__":
    main()
