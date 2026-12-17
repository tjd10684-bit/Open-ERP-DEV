"""Qt workspace selection using the same connection and access helpers as Tk."""

from dataclasses import dataclass
import logging
from pathlib import Path

from PySide6.QtWidgets import (
    QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QLabel,
    QLineEdit, QPushButton, QTabWidget, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient
from erp_api.local import LocalApiServer
from master_front_end.access import Access, FULL_ACCESS, sign_in
from master_front_end.example_setup import example_database_path
from master_front_end.workspace_connection import ServerProfiles, ServerSession, connect_server
from qms_common import sync_guard
from qms_common.database import DatabaseRegistry, configure_database
from qms_common.database_picker import check_database

from .requests import Request

logger = logging.getLogger(__name__)

@dataclass
class WorkspaceSession:
    client: ApiClient
    access: Access
    label: str
    local_server: LocalApiServer | None = None
    server_session: ServerSession | None = None

    def close(self) -> None:
        if self.local_server is not None:
            try:
                self.local_server.stop()
            finally:
                sync_guard.end_session()
                configure_database(None)
        else:
            self.client.logout()


def connect_local(path: Path, employee: str, registry: DatabaseRegistry) -> WorkspaceSession:
    state, message = check_database(path)
    if state != "Ready":
        raise ValueError(f"{state}: {message}")
    example = example_database_path()
    is_example = example.exists() and example.resolve() == path.resolve()
    access = FULL_ACCESS if is_example else sign_in(path, employee)
    if not is_example:
        if sync_guard.check_stale(path) is not None:
            raise ValueError("This workspace copy is out of date. Let file sync finish before opening it.")
        if sync_guard.open_elsewhere(path) is not None:
            raise ValueError("This workspace may be open elsewhere. Close it there before opening it here.")
    configure_database(path)
    server = None
    try:
        # Use the existing workspace preparation path, not a second schema implementation.
        from master_front_end.__main__ import _start_local_api

        server, client = _start_local_api(path)
        identity = client.workspace()
        registry.remember(path, workspace_id=identity["workspace_id"])
        if not is_example:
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
    return WorkspaceSession(session.client, access, f"{session.username} | {session.client.base_url}",
                            server_session=session)


class WorkspaceDialog(QDialog):
    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle("Choose Open ERP Workspace")
        self.resize(650, 360)
        self.session: WorkspaceSession | None = None
        self.request: Request[WorkspaceSession] | None = None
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
        form.addRow("Employee #", self.employee)
        hint = QLabel("Use one active copy at a time. Workspace creation and recovery remain in the Tk application.")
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
        except (RuntimeError, OSError, ValueError) as error:
            logger.exception("Could not load Qt workspace profiles")
            self.status.setText(str(error))

    def browse(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Open Existing Workspace", "",
                                             "SQLite workspace (*.db *.sqlite *.sqlite3)")
        if path:
            self.path.setCurrentText(path)

    def connect(self) -> None:
        if self.request is not None and self.request.running:
            return
        if self.tabs.currentIndex() == 0:
            path = self.path.currentText().strip()
            employee = self.employee.text()
            if not path:
                self.status.setText("Select a local workspace file.")
                return
            action = lambda: connect_local(Path(path).expanduser().resolve(), employee, self.registry)
        else:
            url, username, password = self.url.currentText(), self.username.text(), self.password.text()
            self.password.clear()
            action = lambda: connect_private_server(self.profiles, url, username, password)
        self.status.setText("Connecting and checking workspace access...")
        self.tabs.setEnabled(False)
        self.open_button.setEnabled(False)
        self.request = Request(self, action, self.connected, self.failed)

    def connected(self, session: WorkspaceSession) -> None:
        self.session = session
        self.accept()

    def failed(self, error: Exception) -> None:
        self.status.setText(str(error))
        self.tabs.setEnabled(True)
        self.open_button.setEnabled(True)

    def reject(self) -> None:
        if self.request is not None and self.request.running:
            self.status.setText("Wait for the workspace request to finish before closing.")
            return
        super().reject()
