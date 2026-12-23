"""Qt workspace selection using the same connection and access helpers as Tk."""

from dataclasses import dataclass
import logging
import sqlite3
from pathlib import Path

from PySide6.QtWidgets import (
    QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QPushButton, QTabWidget, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient
from erp_api.local import LocalApiServer
from master_front_end.access import Access, FULL_ACCESS, sign_in
from master_front_end.example_setup import create_example_database, example_database_path
from master_front_end.recovery import (
    missing_known_module_exports, restore_database_from_exports, restore_database_from_sqlite,
)
from master_front_end.sync_guard_dialog import in_use_message, stale_message
from master_front_end.workspace_connection import ServerProfiles, ServerSession, connect_server
from master_front_end.workspace_startup import start_local_api
from qms_common import sync_guard
from qms_common.database import DatabaseRegistry, configure_database, create_database_file
from qms_common.database_picker import check_database
from qms_common.session_core import server_draft_folder, use_draft_folder

from .requests import RequestOwner
from .widgets import forget_customer_filters

logger = logging.getLogger(__name__)


class SyncConfirmationRequired(ValueError):
    def __init__(self, path: Path, *, stale=None, marker=None) -> None:
        super().__init__("The workspace needs confirmation before opening.")
        self.path, self.stale, self.marker = path, stale, marker


class WorkspacePreparationError(RuntimeError):
    pass


class StaleCopyDialog(QDialog):
    def __init__(self, parent: QWidget, path: Path, stale: sync_guard.StaleCopy) -> None:
        super().__init__(parent)
        self.setWindowTitle("Database Copy Is Out of Date")
        self.choice = "exit"
        layout = QVBoxLayout(self)
        text = QLabel(stale_message(path, stale))
        text.setWordWrap(True)
        layout.addWidget(text)
        layout.addWidget(QLabel("To open this copy anyway, type OPEN:"))
        self.confirmation = QLineEdit()
        layout.addWidget(self.confirmation)
        buttons = QHBoxLayout()
        self.open_button = QPushButton("Open Anyway")
        self.open_button.setEnabled(False)
        self.confirmation.textChanged.connect(
            lambda text: self.open_button.setEnabled(text.strip().upper() == "OPEN")
        )
        self.open_button.clicked.connect(lambda: self._finish("open"))
        exit_button = QPushButton("Exit")
        exit_button.clicked.connect(self.reject)
        retry = QPushButton("Retry")
        retry.clicked.connect(lambda: self._finish("retry"))
        for button in (self.open_button, exit_button, retry):
            buttons.addWidget(button)
        layout.addLayout(buttons)
        retry.setFocus()

    def _finish(self, choice: str) -> None:
        if choice == "open" and self.confirmation.text().strip().upper() != "OPEN":
            return
        self.choice = choice
        self.accept()


@dataclass
class WorkspaceSession:
    client: ApiClient
    access: Access
    label: str
    local_server: LocalApiServer | None = None
    server_session: ServerSession | None = None

    def close(self) -> None:
        # Choosers remember customers per workspace; the next workspace starts on All customers.
        forget_customer_filters()
        if self.local_server is not None:
            try:
                self.local_server.stop()
            finally:
                sync_guard.end_session()
                configure_database(None)
        else:
            try:
                self.client.logout()
            finally:
                use_draft_folder(None)


def connect_local(
    path: Path, employee: str, registry: DatabaseRegistry, *,
    accepted_stale: sync_guard.StaleCopy | None = None, accepted_marker: sync_guard.InUseMarker | None = None,
) -> WorkspaceSession:
    state, message = check_database(path, time_limit=None)
    if state != "Ready":
        raise ValueError(f"{state}: {message}")
    example = example_database_path()
    is_example = example.exists() and example.resolve() == path.resolve()
    access = FULL_ACCESS if is_example else sign_in(path, employee)
    stale = None
    if not is_example:
        stale = sync_guard.check_stale(path)
        if stale is not None and stale != accepted_stale:
            raise SyncConfirmationRequired(path, stale=stale)
        marker = sync_guard.open_elsewhere(path)
        if marker is not None and marker != accepted_marker:
            raise SyncConfirmationRequired(path, marker=marker)
    configure_database(path)
    server = None
    try:
        try:
            server, client = start_local_api(path)
        except (ImportError, OSError, RuntimeError, sqlite3.Error) as error:
            raise WorkspacePreparationError(
                f"Unable to prepare workspace: {error}\n\n"
                "The chooser is still open. Use Recover Database... to restore a backup to a new file."
            ) from error
        identity = client.workspace()
        registry.remember(path, workspace_id=identity["workspace_id"])
        if not is_example:
            if stale is not None:
                sync_guard.begin_session(path, adopt=True)
            else:
                sync_guard.begin_session(path)
        return WorkspaceSession(client, access, path.name, local_server=server)
    except BaseException:
        if server is not None:
            server.stop()
        sync_guard.end_session()
        configure_database(None)
        raise


def connect_private_server(
    profiles: ServerProfiles, url: str, username: str, password: str,
) -> WorkspaceSession:
    session = connect_server(profiles, url, username, password)
    access = session.access
    if access is None:
        session.client.logout()
        raise ValueError(
            "This account has no business role. Use the Tk server setup screen to assign one; "
            "Qt setup/admin screens are not migrated yet."
        )
    try:
        drafts = server_draft_folder(session.workspace_id, session.account_id)
    except ValueError:
        session.client.logout()
        raise
    # Unsaved work is kept on this PC, separately for each server workspace and account.
    use_draft_folder(drafts)
    return WorkspaceSession(session.client, access, f"{session.username} | {session.client.base_url}",
                            server_session=session)


class WorkspaceDialog(RequestOwner, QDialog):
    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle("Choose Open ERP Workspace")
        self.resize(650, 360)
        self.session: WorkspaceSession | None = None
        self.registry = DatabaseRegistry()
        self.profiles = ServerProfiles()
        layout = QVBoxLayout(self)
        title = QLabel("Choose an Open ERP workspace")
        title.setObjectName("pageTitle")
        layout.addWidget(title)
        self.tabs = QTabWidget()
        local = QWidget()
        form = QFormLayout(local)
        self.path = QComboBox()
        self.path.setEditable(True)
        self.path.setAccessibleName("Local workspace file")
        self.employee = QLineEdit()
        self.employee.setAccessibleName("Employee number")
        form.addRow("Workspace", self.path)
        browse = QPushButton("Open Existing File...")
        browse.clicked.connect(self.browse)
        form.addRow("", browse)
        create = QPushButton("Create Local Workspace...")
        create.clicked.connect(self.create_local)
        example = QPushButton("Example Workspace...")
        example.clicked.connect(self.open_example)
        choices = QHBoxLayout()
        choices.addWidget(create)
        choices.addWidget(example)
        form.addRow("", choices)
        recover = QPushButton("Recover Database...")
        recover.clicked.connect(self.recover)
        form.addRow("", recover)
        form.addRow("Employee #", self.employee)
        hint = QLabel("Use one active copy at a time. Recovery creates a new file and preserves the original.")
        hint.setWordWrap(True)
        form.addRow(hint)
        self.tabs.addTab(local, "Local Workspace")
        remote = QWidget()
        server_form = QFormLayout(remote)
        self.url = QComboBox()
        self.url.setEditable(True)
        self.url.setAccessibleName("Private server URL")
        self.username = QLineEdit()
        self.username.setAccessibleName("Username")
        self.password = QLineEdit()
        self.password.setAccessibleName("Password")
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        server_form.addRow("Server URL (HTTPS)", self.url)
        server_form.addRow("Username", self.username)
        server_form.addRow("Password", self.password)
        server_form.addRow(QLabel("Uses the same saved server profiles as the Tk application."))
        self.tabs.addTab(remote, "Private Server")
        layout.addWidget(self.tabs)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        buttons = QHBoxLayout()
        self.open_button = QPushButton("Open Workspace")
        self.open_button.clicked.connect(self.connect)
        buttons.addWidget(self.open_button)
        buttons.addStretch()
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        layout.addLayout(buttons)
        for field in (self.employee, self.username, self.password):
            field.returnPressed.connect(self.connect)
        try:
            saved = self.registry.load()
            paths = saved["databases"]
            if isinstance(paths, list):
                self.path.addItems(paths)
            if isinstance(saved["default"], str) and not saved["default"].startswith("postgresql:"):
                self.path.setCurrentText(saved["default"])
            self.url.addItems(list(self.profiles.load()))
            if not paths:
                self._create_example(first_run=True)
        except (RuntimeError, OSError, ValueError) as error:
            logger.exception("Could not load Qt workspace profiles")
            self.status.setText(str(error))

    def browse(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Open Existing Workspace", "",
                                             "SQLite workspace (*.db *.sqlite *.sqlite3)")
        if path:
            self.path.setCurrentText(path)

    def _workspace_created(self, path: Path, *, open_after: bool) -> None:
        self.tabs.setEnabled(True)
        self.open_button.setEnabled(True)
        value = str(path)
        if self.path.findText(value) < 0:
            self.path.insertItem(0, value)
        self.path.setCurrentText(value)
        self.status.setText("Workspace ready. Select Open Workspace to continue.")
        if open_after:
            self.connect()

    def _create(self, action, *, open_after: bool, message: str) -> None:
        self.status.setText(message)
        self.tabs.setEnabled(False)
        self.open_button.setEnabled(False)
        registry = self.registry

        def create_and_remember():
            path = action()
            try:
                registry.remember(path)
            except (OSError, RuntimeError, ValueError) as error:
                raise RuntimeError(f"Workspace created at {path}, but it could not be added to the list: {error}") from error
            return path

        self.launch(create_and_remember, lambda path: self._workspace_created(path, open_after=open_after), self.failed)

    def create_local(self) -> None:
        if self.busy:
            return
        filename, _ = QFileDialog.getSaveFileName(
            self, "Create Local Workspace", "", "SQLite workspace (*.sqlite3 *.db *.sqlite)",
            options=QFileDialog.Option.DontConfirmOverwrite,
        )
        if not filename:
            return
        path = Path(filename).expanduser().resolve()
        if path.exists():
            self.status.setText("That file already exists. Choose another name or open the existing file.")
            return
        self._create(lambda: create_database_file(path), open_after=True, message="Creating local workspace...")

    def _create_example(self, *, first_run: bool = False, replace: bool = False) -> None:
        target = example_database_path()
        self._create(lambda: create_example_database(target, replace=replace), open_after=not first_run,
                     message="Preparing example workspace...")

    def open_example(self) -> None:
        if self.busy:
            return
        replace = False
        if example_database_path().exists():
            answer = QMessageBox.question(
                self, "Example Workspace",
                "Open the existing example workspace?\n\n"
                "Yes - keep your changes.\nNo - replace it with a fresh example workspace.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if answer == QMessageBox.StandardButton.Cancel:
                return
            replace = answer == QMessageBox.StandardButton.No
        self._create_example(replace=replace)

    def recover(self) -> None:
        if self.busy:
            return
        choice = QMessageBox.question(
            self, "Recover Database",
            "Recover to a NEW database; originals and backups will not be overwritten.\n\n"
            "Yes - copy an intact SQLite backup (preferred).\n"
            "No - rebuild from a snapshot's JSON exports.\n\n"
            "External documents need their own backup.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if choice == QMessageBox.StandardButton.Cancel:
            return
        if choice == QMessageBox.StandardButton.Yes:
            selected, _ = QFileDialog.getOpenFileName(
                self, "Select a SQLite Recovery Backup", "", "SQLite workspace (*.sqlite3 *.db *.sqlite)",
            )
        else:
            selected = QFileDialog.getExistingDirectory(self, "Select a Recovery Snapshot Folder")
        if not selected:
            return
        filename, _ = QFileDialog.getSaveFileName(
            self, "Recover to a New Database", "", "SQLite workspace (*.sqlite3 *.db *.sqlite)",
            options=QFileDialog.Option.DontConfirmOverwrite,
        )
        if not filename:
            return
        source, target = Path(selected), Path(filename)
        registry = self.registry
        self.status.setText("Recovering database...")
        self.tabs.setEnabled(False)
        self.open_button.setEnabled(False)

        def restore():
            missing = [] if choice == QMessageBox.StandardButton.Yes else missing_known_module_exports(source)
            path = (restore_database_from_sqlite(target, source) if choice == QMessageBox.StandardButton.Yes
                    else restore_database_from_exports(target, source))
            try:
                registry.remember(path)
            except (OSError, RuntimeError, ValueError) as error:
                raise RuntimeError(f"Database recovered at {path}, but it could not be added to the list: {error}") from error
            return path, missing

        def recovered(result):
            path, missing = result
            self._workspace_created(path, open_after=False)
            warning = "\n\nOlder snapshot: these exports were absent:\n" + "\n".join(missing) if missing else ""
            QMessageBox.information(
                self, "Database Recovered", f"Recovered database:\n{path}\n\n"
                "The original files were preserved. The recovered database will now be checked "
                f"before opening.{warning}",
            )
            self.connect()

        self.launch(restore, recovered, self.failed)

    def connect(self) -> None:
        if self.busy:
            return
        if self.tabs.currentIndex() == 0:
            path = self.path.currentText().strip()
            employee = self.employee.text()
            if not path:
                self.status.setText("Select a local workspace file.")
                return
            self._connect_local(Path(path).expanduser().resolve(), employee)
            return
        else:
            url, username, password = self.url.currentText(), self.username.text(), self.password.text()
            self.password.clear()
            action = lambda: connect_private_server(self.profiles, url, username, password)
        self.status.setText("Connecting and checking workspace access...")
        self.tabs.setEnabled(False)
        self.open_button.setEnabled(False)
        self.launch(action, self.connected, self.failed)

    def _connect_local(self, path: Path, employee: str, *, stale=None, marker=None) -> None:
        self.status.setText(
            "Checking the workspace file and access... A file on Google Drive or another synced "
            "folder can take a few minutes while it downloads."
        )
        self.tabs.setEnabled(False)
        self.open_button.setEnabled(False)
        registry = self.registry
        options = {}
        if stale is not None:
            options["accepted_stale"] = stale
        if marker is not None:
            options["accepted_marker"] = marker

        def attempt():
            try:
                return connect_local(path, employee, registry, **options)
            except SyncConfirmationRequired as confirmation:
                return confirmation

        def completed(result):
            if isinstance(result, SyncConfirmationRequired):
                self._local_failed(result, path, employee, stale, marker)
            else:
                self.connected(result)

        self.launch(attempt, completed, self.failed)

    def _local_failed(self, error: Exception, path: Path, employee: str, stale, marker) -> None:
        self.failed(error)
        if not isinstance(error, SyncConfirmationRequired):
            return
        if error.stale is not None:
            dialog = StaleCopyDialog(self, path, error.stale)
            dialog.exec()
            if dialog.choice == "exit":
                self.status.setText("Workspace was not opened.")
                return
            self._connect_local(path, employee, stale=error.stale if dialog.choice == "open" else None, marker=marker)
        elif error.marker is not None:
            answer = QMessageBox.question(
                self, "Database May Be Open on Another Computer", in_use_message(path, error.marker),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            )
            if answer == QMessageBox.StandardButton.Yes:
                self._connect_local(path, employee, stale=stale, marker=error.marker)
            else:
                self.status.setText("Workspace was not opened.")

    def connected(self, session: WorkspaceSession) -> None:
        self.session = session
        self.accept()

    def failed(self, error: Exception) -> None:
        self.status.setText(str(error))
        self.tabs.setEnabled(True)
        self.open_button.setEnabled(True)

    def reject(self) -> None:
        if self.busy:
            self.status.setText("Wait for the workspace request to finish before closing.")
            return
        super().reject()
