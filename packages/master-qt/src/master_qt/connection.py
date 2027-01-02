"""Qt workspace selection using the same connection and access helpers as Tk."""

from collections import Counter
from dataclasses import dataclass
from http.client import HTTPException
import logging
import sqlite3
from pathlib import Path

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMenu, QMessageBox, QPlainTextEdit, QPushButton, QTabWidget, QToolButton, QVBoxLayout, QWidget,
)

from erp_api.access import Access, AccessDenied, FULL_ACCESS, sign_in
from erp_api.client import ApiClient, IncompatibleServerError, server_origin
from erp_api.compatibility import ServerContract
from erp_api.local import LocalApiServer
from erp_api.recovery import (
    missing_known_module_exports, restore_database_from_exports, restore_database_from_sqlite,
)
from master_front_end import __version__
from master_front_end.example_setup import create_example_database, example_database_path
from master_front_end.sync_guard_dialog import in_use_message, stale_message
from master_front_end.updates import Release, fetch_releases, release_for_server
from master_front_end.workspace_connection import ServerProfiles, ServerSession, WorkspaceMismatch, connect_server
from master_front_end.workspace_startup import LocalApiStartupError, start_local_api
from qms_common import sync_guard
from qms_common.database import (
    DatabaseError, DatabaseRegistry, RetiredWorkspace, configure_database, create_database_file, require_active_workspace,
)
from qms_common.database_picker import check_database
from qms_common.session_core import server_draft_folder, use_draft_folder

from .connection_code_dialog import ConnectionCodeDialog
from .requests import RequestOwner
from .troubleshooting import OpeningCancelled, OpeningProgress, TroubleshootingDialog
from .updates import UpdateChecker
from .widgets import forget_customer_filters

logger = logging.getLogger("open_erp.connection")
PATH_ROLE = Qt.ItemDataRole.UserRole
RETRY_DELAYS = (3, 10, 20)


def workspace_names(paths: list[str]) -> list[str]:
    """Short list names: the file name without its extension, plus its folder when two names match."""
    stems = [Path(path).stem for path in paths]
    counts = Counter(stem.casefold() for stem in stems)
    return [
        f"{stem} ({Path(path).parent.name or Path(path).parent})" if counts[stem.casefold()] > 1 else stem
        for stem, path in zip(stems, paths)
    ]


class SyncConfirmationRequired(ValueError):
    def __init__(self, path: Path, *, stale=None, marker=None) -> None:
        super().__init__("The workspace needs confirmation before opening.")
        self.path, self.stale, self.marker = path, stale, marker


class WorkspacePreparationError(RuntimeError):
    pass


class FileCheckError(ValueError):
    def __init__(self, state: str, message: str) -> None:
        self.state = state
        super().__init__(f"{state}: {message}")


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
    opening: OpeningProgress | None = None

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
    progress: OpeningProgress | None = None,
) -> WorkspaceSession:
    progress = progress or OpeningProgress()
    attempt = 0
    while True:
        try:
            resolved, access, is_example, stale = _preflight(path, employee, accepted_stale, accepted_marker, progress)
        except (sqlite3.OperationalError, OSError) as error:
            if isinstance(error, sqlite3.OperationalError):
                code = getattr(error, "sqlite_errorcode", 0) & 255
                if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_CANTOPEN):
                    raise
                reason = "File unavailable" if code == sqlite3.SQLITE_CANTOPEN else "Database locked"
            elif isinstance(error, (FileNotFoundError, TimeoutError)) or getattr(error, "winerror", 0) in (32, 33, 362):
                reason = "File unavailable"
            else:
                raise
            if attempt >= len(RETRY_DELAYS):
                raise FileCheckError(reason, f"{error}\nCheck drive access and sync. Close any other copy "
                                     "of Open ERP before retrying.") from error
        else:
            try:
                return _open_local(resolved, access, registry, is_example, stale, progress)
            except LocalApiStartupError as error:
                if attempt >= len(RETRY_DELAYS):
                    raise FileCheckError("Local API unavailable", str(error)) from error
                reason = "Local API unavailable"
        progress.wait_for_retry(attempt + 1, RETRY_DELAYS[attempt], reason)
        attempt += 1


def _preflight(
    path: Path, employee: str,
    accepted_stale: sync_guard.StaleCopy | None, accepted_marker: sync_guard.InUseMarker | None,
    progress: OpeningProgress,
) -> tuple[Path, Access, bool, sync_guard.StaleCopy | None]:
    progress.step("Locating database file", cancellable=True)
    path = path.expanduser()
    try:
        require_active_workspace(path)
    except RetiredWorkspace as error:
        raise FileCheckError("Retired", str(error)) from error
    path = path.resolve(strict=True)
    progress.step("Checking SQLite integrity", cancellable=True)
    state, message = check_database(path, time_limit=None, lock_timeout=10,
                                    cancelled=progress.cancelled.is_set, raise_busy=True)
    if progress.cancelled.is_set():
        raise OpeningCancelled()
    if state != "Ready":
        raise FileCheckError(state, message)
    example = example_database_path()
    is_example = example.exists() and example.resolve() == path.resolve()
    access = FULL_ACCESS
    stale = None
    if not is_example:
        progress.step("Verifying employee access", cancellable=True)
        access = sign_in(path, employee)
        progress.step("Checking for newer save stamps", cancellable=True)
        stale = sync_guard.check_stale(path)
        if stale is not None and stale != accepted_stale:
            raise SyncConfirmationRequired(path, stale=stale)
        progress.step("Checking for another computer", cancellable=True)
        marker = sync_guard.open_elsewhere(path)
        if marker is not None and marker != accepted_marker:
            raise SyncConfirmationRequired(path, marker=marker)
    return path, access, is_example, stale


def _open_local(
    path: Path, access: Access, registry: DatabaseRegistry, is_example: bool,
    stale: sync_guard.StaleCopy | None, progress: OpeningProgress,
) -> WorkspaceSession:
    progress.step("Starting local API")
    configure_database(path)
    server = None
    try:
        try:
            server, client = start_local_api(path, progress=progress.step)
        except LocalApiStartupError:
            raise
        except (ImportError, OSError, RuntimeError, sqlite3.Error) as error:
            raise WorkspacePreparationError(
                f"Unable to prepare workspace: {error}\n\nCheck drive access and sync before retrying. "
                "Use Troubleshoot... for details."
            ) from error
        progress.step("Opening workspace")
        identity = client.workspace()
        registry.remember(path, workspace_id=identity["workspace_id"])
        if not is_example:
            if stale is not None:
                sync_guard.begin_session(path, adopt=True)
            else:
                sync_guard.begin_session(path)
        progress.finish("Done")
        return WorkspaceSession(client, access, path.name, local_server=server, opening=progress)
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
        if not session.is_admin:
            session.client.logout()
            raise ValueError(
                "This account has no business role. Ask a server administrator to assign one in Users & Permissions."
            )
        # Setup access is separate from every business permission, including the Admin role.
        access = Access(session.username, frozenset())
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
    def __init__(self, parent: QWidget | None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Choose Open ERP Workspace")
        self.resize(650, 460)
        self.session: WorkspaceSession | None = None
        self.opening: OpeningProgress | None = None
        self.opening_path: Path | None = None
        self.progress_timer = QTimer(self)
        self.progress_timer.timeout.connect(self._show_progress)
        self.registry = DatabaseRegistry()
        self.profiles = ServerProfiles()
        self._workspace_to_reset: tuple[str, str] | None = None
        self._update_server = ""
        self.update_checker = self._make_update_checker()
        self.finished.connect(lambda: self.update_checker.stop())
        layout = QVBoxLayout(self)
        self.title = QLabel("Choose an Open ERP workspace")
        self.title.setObjectName("pageTitle")
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        self.title.setWordWrap(True)
        heading = QHBoxLayout()
        heading.addWidget(self.title, 1)
        self.updates = QPushButton("Check for Updates...")
        self.updates.setAutoDefault(False)
        self.updates.setToolTip("Check for a published Windows app update without signing in.")
        self.updates.clicked.connect(lambda: self.check_updates(manual=True))
        heading.addWidget(self.updates)
        self.troubleshoot = QPushButton("Troubleshoot...")
        self.troubleshoot.clicked.connect(self.show_diagnostics)
        heading.addWidget(self.troubleshoot)
        self.copy_progress = QPushButton("Copy Progress")
        self.copy_progress.clicked.connect(self._copy_progress)
        self.copy_progress.hide()
        heading.addWidget(self.copy_progress)
        layout.addLayout(heading)
        self.tabs = QTabWidget()
        local = QWidget()
        form = QFormLayout(local)
        self.employee = QLineEdit()
        self.employee.setAccessibleName("Employee number")
        form.addRow("Employee #", self.employee)
        self.workspaces = QListWidget()
        self.workspaces.setObjectName("workspaceList")
        self.workspaces.setAccessibleName("Local workspaces")
        self.workspaces.currentItemChanged.connect(self._show_location)
        self.workspaces.itemDoubleClicked.connect(lambda _item: self.connect())
        self.workspaces.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.workspaces.customContextMenuRequested.connect(self._workspace_menu)
        form.addRow("Workspace", self.workspaces)
        self.location = QLabel()
        self.location.setObjectName("hint")
        self.location.setWordWrap(True)
        self.location.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        form.addRow("", self.location)
        hint = QLabel("Use one active copy at a time. Recovery creates a new file and preserves the original.")
        hint.setWordWrap(True)
        form.addRow(hint)
        self.tabs.addTab(local, "Local Workspace")
        remote = QWidget()
        server_form = QFormLayout(remote)
        self.url = QComboBox()
        self.url.setEditable(True)
        self.url.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.url.setAccessibleName("Private server URL")
        self.forget_button = QPushButton("Forget Server")
        self.forget_button.setAutoDefault(False)
        self.forget_button.setEnabled(False)
        self.forget_button.setToolTip("Remove the selected server and its saved certificate from Open ERP on this PC.")
        self.forget_button.clicked.connect(self.forget_server)
        self.url.currentTextChanged.connect(self._server_changed)
        server_row = QHBoxLayout()
        server_row.addWidget(self.url, 1)
        server_row.addWidget(self.forget_button)
        self.username = QLineEdit()
        self.username.setAccessibleName("Username")
        self.password = QLineEdit()
        self.password.setAccessibleName("Password")
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        server_form.addRow("Server URL (HTTPS)", server_row)
        server_form.addRow("Username", self.username)
        server_form.addRow("Password", self.password)
        server_hint = QLabel("New PC? Choose Connection Code... below and paste the code your administrator sent.")
        server_hint.setWordWrap(True)
        server_form.addRow(server_hint)
        self.tabs.addTab(remote, "Private Server")
        layout.addWidget(self.tabs)
        self.steps = QPlainTextEdit()
        self.steps.setAccessibleName("Workspace opening progress")
        self.steps.setReadOnly(True)
        self.steps.hide()
        layout.addWidget(self.steps)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.reset_workspace_button = QPushButton("Reset Workspace")
        self.reset_workspace_button.setAutoDefault(False)
        self.reset_workspace_button.clicked.connect(self.reset_workspace)
        self.reset_workspace_button.hide()
        notice = QHBoxLayout()
        notice.addWidget(self.status, 1)
        notice.addWidget(self.reset_workspace_button)
        layout.addLayout(notice)
        buttons = QHBoxLayout()
        self.open_button = QPushButton("Open Workspace")
        self.open_button.setDefault(True)
        self.open_button.clicked.connect(self.connect)
        buttons.addWidget(self.open_button)
        self.recover_button = QPushButton("Recover Database...")
        self.recover_button.clicked.connect(self.recover)
        buttons.addWidget(self.recover_button)
        # Every way to reach a workspace that is not in the list shares one button.
        self.open_existing = QToolButton()
        self.open_existing.setObjectName("splitButton")
        self.open_existing.setText("Open Existing...")
        self.open_existing.setAccessibleName("Open existing workspace file")
        self.open_existing.setToolTip("Find a workspace file. Use the arrow to create a local workspace "
                                      "or open the example workspace.")
        self.open_existing.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.open_existing.clicked.connect(self.browse)
        choices = QMenu(self.open_existing)
        choices.addAction("Create Local Workspace...", self.create_local)
        choices.addAction("Example Workspace...", self.open_example)
        self.open_existing.setMenu(choices)
        buttons.addWidget(self.open_existing)
        self.code_button = QPushButton("Connection Code...")
        self.code_button.setToolTip("Add a shop server to this PC with the code your administrator sent.")
        self.code_button.clicked.connect(self.add_server_with_code)
        self.code_button.hide()
        buttons.addWidget(self.code_button)
        buttons.addStretch()
        self.cancel = QPushButton("Cancel")
        self.cancel.clicked.connect(self.reject)
        buttons.addWidget(self.cancel)
        layout.addLayout(buttons)
        self.tabs.currentChanged.connect(self._tab_changed)
        self.tabs.currentChanged.connect(self._update_target_changed)
        self.url.currentTextChanged.connect(self._update_target_changed)
        for field in (self.employee, self.username, self.password):
            field.returnPressed.connect(self.connect)
        try:
            saved = self.registry.load()
            paths = saved["databases"]
            default = saved["default"]
            if isinstance(paths, list):
                self._show_workspaces(paths, default if isinstance(default, str) else None)
            self.url.addItems(self.profiles.servers())
            if not paths:
                self._create_example(first_run=True)
        except (RuntimeError, OSError, ValueError) as error:
            logger.exception("Could not load Qt workspace profiles")
            self.status.setText(str(error))
        self.employee.setFocus()

    def _set_busy(self, busy: bool) -> None:
        for widget in (self.tabs, self.open_button, self.recover_button, self.open_existing, self.code_button,
                       self.troubleshoot, self.updates):
            widget.setEnabled(not busy)
        if not busy:
            self.progress_timer.stop()
            self.title.setText("Choose an Open ERP workspace")
            self.copy_progress.hide()
            self.troubleshoot.show()
            self.updates.show()
            self.steps.hide()
            self.tabs.show()
            self.cancel.setEnabled(True)

    def _make_update_checker(self) -> UpdateChecker:
        return UpdateChecker(self, lambda: not self.busy, self.reject, can_prompt=lambda: not self.busy,
                             startup_check=self.check_updates)

    def _update_target_changed(self) -> None:
        # A result for a different server must not turn into an install prompt here.
        previous = self.update_checker
        if previous.running:
            previous.stop()
            self.update_checker = self._make_update_checker()
            self.update_checker.schedule_startup(previous)

    def check_updates(self, *, manual: bool = False) -> None:
        url = self.url.currentText().strip() if self.tabs.currentIndex() == 1 else ""
        # Never contact a partially typed address on a timer or read Qt fields on the worker.
        selected = url if manual or self.url.findText(url) >= 0 else ""
        if selected != self._update_server:
            self._update_target_changed()
            self._update_server = selected
        profiles = self.profiles

        def compatibility() -> ServerContract | None:
            if selected:
                try:
                    client = ApiClient.for_server(selected, authority=profiles.authority(selected), timeout=3)
                    return client.compatibility()
                except (DatabaseError, HTTPException, OSError, ValueError) as error:
                    logger.warning("Cannot check the server version before sign-in: %s", error)
            return None

        self.update_checker.check(manual=manual, before_sign_in=compatibility)

    def show_diagnostics(self) -> None:
        path = self.selected_path() if self.tabs.currentIndex() == 0 else None
        opening = self.opening if path == self.opening_path else None
        dialog = TroubleshootingDialog(self, path, opening, retry=opening is not None)
        result = dialog.exec()
        dialog.deleteLater()
        if result == QDialog.DialogCode.Accepted:
            self.connect()

    def _show_progress(self) -> None:
        if self.opening is not None:
            text, can_cancel = self.opening.snapshot()
            self.steps.setPlainText(text)
            scroll = self.steps.verticalScrollBar()
            scroll.setValue(scroll.maximum())
            self.cancel.setEnabled(can_cancel)

    def _copy_progress(self) -> None:
        if self.opening is not None:
            QApplication.clipboard().setText(self.opening.snapshot()[0])
            self.status.setText("Opening steps and times copied. The workspace path is excluded.")

    def _tab_changed(self, index: int) -> None:
        self._clear_workspace_mismatch()
        self.recover_button.setVisible(index == 0)
        self.open_existing.setVisible(index == 0)
        self.code_button.setVisible(index == 1)

    def _saved_server_index(self) -> int:
        # Typing in an editable combo can leave its index pointing at the previous server.
        try:
            origin = server_origin(self.url.currentText())
        except ValueError:
            return -1
        return self.url.findText(origin)

    def _server_changed(self) -> None:
        self._clear_workspace_mismatch()
        self.forget_button.setEnabled(self._saved_server_index() >= 0)

    def _clear_workspace_mismatch(self) -> None:
        if self._workspace_to_reset is not None:
            self._workspace_to_reset = None
            self.reset_workspace_button.hide()
            self.status.clear()

    def reset_workspace(self) -> None:
        if self.busy or self._workspace_to_reset is None:
            return
        server, saved_id = self._workspace_to_reset
        answer = QMessageBox.question(
            self, "Reset Workspace",
            f"Has your administrator confirmed the workspace change at {server}?\n\n"
            "Yes clears only the old workspace ID on this PC. Open ERP keeps the server certificate. "
            "Your drafts and the data on the server will not change.\n\n"
            "Sign in again to open the new workspace.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            has_certificate = self.profiles.authority(server) is not None
            self.profiles.reset_workspace(server, saved_id)
        except (DatabaseError, OSError, ValueError) as error:
            self.status.setText(f"Could not reset the saved workspace: {error}")
            return
        self._clear_workspace_mismatch()
        if not has_certificate:
            # The address is no longer saved, but keep it filled in for the next sign-in.
            self.url.setCurrentIndex(-1)
            self.url.removeItem(self.url.findText(server))
            self.url.setEditText(server)
        self.password.clear()
        self.password.setFocus()
        self.status.setText(f"Cleared the old workspace ID for {server}. Sign in again.")

    def forget_server(self) -> None:
        if self.busy:
            return
        index = self._saved_server_index()
        if index < 0:
            self.status.setText("Select a saved server to forget.")
            return
        server = self.url.itemText(index)
        answer = QMessageBox.question(
            self, "Forget Server",
            f"Forget {server} on this PC?\n\n"
            "Open ERP will remove the saved workspace ID and any certificate it saved for this server. "
            "Your drafts and the data on the server will not change.\n\n"
            "You may need a connection code to add the server again.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self.profiles.forget(server)
        except (DatabaseError, OSError, ValueError) as error:
            self.status.setText(f"Could not forget {server}: {error}")
            return
        self.username.clear()
        self.password.clear()
        self.url.setCurrentIndex(-1)
        self.url.removeItem(index)
        self.url.setFocus()
        self.status.setText(f"Forgot {server} on this PC. Choose Connection Code... to add it again.")

    def add_server_with_code(self) -> None:
        if self.busy:
            return
        dialog = ConnectionCodeDialog(self, self.profiles)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        server = dialog.server
        dialog.deleteLater()
        if server is None:
            return
        if self.url.findText(server) < 0:
            self.url.addItem(server)
        self.url.setCurrentIndex(self.url.findText(server))
        self._server_changed()
        self.username.clear()
        self.password.clear()
        self.status.setText(f"This PC now recognizes {server}. Sign in with the username and password from your "
                            "administrator.")
        if accepted:
            self.username.setFocus()

    def _show_workspaces(self, paths: list[str], selected: str | None = None) -> None:
        self.workspaces.clear()
        for path, name in zip(paths, workspace_names(paths)):
            item = QListWidgetItem(name)
            item.setData(PATH_ROLE, path)
            item.setToolTip(path)
            self.workspaces.addItem(item)
            if selected is not None and Path(path) == Path(selected):
                self.workspaces.setCurrentItem(item)
        if self.workspaces.currentItem() is None and self.workspaces.count():
            self.workspaces.setCurrentRow(0)
        self._show_location()

    def _listed_paths(self) -> list[str]:
        return [self.workspaces.item(row).data(PATH_ROLE) for row in range(self.workspaces.count())]

    def _add_workspace(self, path: str | Path) -> None:
        value = str(Path(path).expanduser().resolve())
        others = [listed for listed in self._listed_paths() if Path(listed) != Path(value)]
        self._show_workspaces([value, *others], value)

    def _show_location(self, *_args) -> None:
        path = self.selected_path()
        self.location.setText(str(path) if path is not None else "")

    def selected_path(self) -> Path | None:
        item = self.workspaces.currentItem()
        return None if item is None else Path(item.data(PATH_ROLE))

    def _workspace_menu(self, position: QPoint) -> None:
        item = self.workspaces.itemAt(position)
        if item is None or self.busy:
            return
        menu = QMenu(self)
        menu.addAction("Remove from List", lambda: self.remove_workspace(item))
        menu.exec(self.workspaces.viewport().mapToGlobal(position))

    def remove_workspace(self, item: QListWidgetItem) -> None:
        if self.busy:
            return
        path, name = item.data(PATH_ROLE), item.text()
        try:
            self.registry.forget(path)
        except (RuntimeError, OSError, ValueError) as error:
            self.status.setText(f"Could not update the workspace list: {error}")
            return
        self._show_workspaces([listed for listed in self._listed_paths() if listed != path])
        self.status.setText(f"Removed {name} from the list. The file itself was not changed.")

    def browse(self) -> None:
        if self.busy:
            return
        path, _ = QFileDialog.getOpenFileName(self, "Open Existing Workspace", "",
                                             "SQLite workspace (*.db *.sqlite *.sqlite3)")
        if path:
            self._add_workspace(path)
            self.status.setText("Workspace added to the list. Select Open Workspace to continue.")

    def _workspace_created(self, path: Path, *, open_after: bool) -> None:
        self._set_busy(False)
        self._add_workspace(path)
        self.status.setText("Workspace ready. Select Open Workspace to continue.")
        if open_after:
            self.connect()

    def _create(self, action, *, open_after: bool, message: str) -> None:
        self.status.setText(message)
        self._set_busy(True)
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
        self._set_busy(True)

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
        self._clear_workspace_mismatch()
        if self.tabs.currentIndex() == 0:
            path = self.selected_path()
            if path is None:
                self.status.setText("Select a workspace from the list, or use Open Existing... to find one.")
                return
            self._connect_local(path, self.employee.text())
            return
        else:
            url, username, password = self.url.currentText(), self.username.text(), self.password.text()
            self.password.clear()
            action = lambda: connect_private_server(self.profiles, url, username, password)
        self.status.setText("Connecting and checking workspace access...")
        self._set_busy(True)
        self.launch(action, self.connected, self._server_failed)

    def _server_failed(self, error: Exception) -> None:
        self.failed(error)
        if isinstance(error, WorkspaceMismatch):
            self._workspace_to_reset = (error.url, error.saved_workspace_id)
            self.status.setText(f"{error} If confirmed, choose Reset Workspace and sign in again.")
            self.reset_workspace_button.show()
        elif isinstance(error, IncompatibleServerError):
            self._find_release_for_server(error)

    def _find_release_for_server(self, refusal: IncompatibleServerError) -> None:
        """Look up the published version that works with the server that refused this copy, then offer it."""
        self.update_checker.stop()
        self.update_checker = self._make_update_checker()
        server: ServerContract = refusal.server
        self.status.setText(f"{refusal}\n\nLooking for the Open ERP version that works with this server...")
        self._set_busy(True)
        self.launch(
            lambda: release_for_server(fetch_releases(), server, __version__, refusal.problem),
            lambda release: self._offer_release_for_server(refusal, release),
            lambda error: self.failed(ValueError(f"{refusal}\n\nCould not look for a matching version: {error}")),
        )

    def _offer_release_for_server(self, refusal: IncompatibleServerError, release: Release | None) -> None:
        self.failed(refusal)
        if release is None:
            QMessageBox.information(
                self, "Open ERP Version for This Server",
                f"{refusal}\n\nNo published Open ERP version works with this server. "
                "Ask your administrator to update the server.",
            )
            return
        # Nobody is signed in yet, so there is no unsaved work; closing the chooser ends Open ERP for Setup.
        self.update_checker.offer_update(release, problem=refusal.problem)

    def _connect_local(self, path: Path, employee: str, *, stale=None, marker=None) -> None:
        self.status.setText(
            "Checking the workspace file and access... A file on Google Drive or another synced "
            "folder can take a few minutes while it downloads."
        )
        self._set_busy(True)
        progress = self.opening = OpeningProgress()
        self.opening_path = path
        self.title.setText(f"Opening {path.name}")
        self.troubleshoot.hide()
        self.updates.hide()
        self.copy_progress.show()
        self.tabs.hide()
        self.steps.show()
        self._show_progress()
        self.progress_timer.start(200)
        registry = self.registry

        def attempt():
            try:
                return connect_local(path, employee, registry, accepted_stale=stale, accepted_marker=marker,
                                     progress=progress)
            except (SyncConfirmationRequired, OpeningCancelled) as confirmation:
                return confirmation

        def completed(result):
            self.progress_timer.stop()
            if isinstance(result, Exception):
                self._local_failed(result, path, employee, stale, marker)
            else:
                self.connected(result)

        self.launch(attempt, completed, lambda error: self._local_failed(error, path, employee, stale, marker))

    def _local_failed(self, error: Exception, path: Path, employee: str, stale, marker) -> None:
        if self.opening is not None:
            if isinstance(error, SyncConfirmationRequired):
                result = "Newer copy detected" if error.stale else "Other computer detected"
            elif isinstance(error, OpeningCancelled):
                result = "Canceled"
            elif isinstance(error, FileCheckError):
                result = error.state
            elif isinstance(error, AccessDenied):
                result = "Access denied"
            else:
                cause = error
                while cause.__cause__ is not None:
                    cause = cause.__cause__
                result = f"Failed ({type(cause).__name__})"
            self.opening.finish(result)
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
        self._set_busy(False)

    def reject(self) -> None:
        if self.busy:
            if self.progress_timer.isActive() and self.opening is not None:
                self.opening.cancel()
                if self.opening.cancelled.is_set():
                    self.status.setText("Canceling after the current file operation finishes...")
                    self._show_progress()
                    return
            self.status.setText("Wait for the workspace request to finish before closing.")
            return
        super().reject()
