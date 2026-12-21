"""Suite-wide pytest setup shared by every package's tests.

Fast disposable SQLite: on Windows every SQLite commit pays for a journal-file create/delete
plus FlushFileBuffers; that was most of the suite's wall time. While tests run, connections to
databases that pytest itself
created (files beneath this session's pytest basetemp) and explicit ``:memory:`` databases get
``synchronous=OFF`` and ``journal_mode=MEMORY``. Transactions, rollback, locking and SQL
behaviour are unchanged in-process; only OS-crash durability of throwaway files is dropped.

Everything else keeps SQLite's defaults: any path outside basetemp (including a selected or
live database), ``uri=True`` opens other than ``mode=rw`` file URIs (read-only URIs), existing
files that are not SQLite
databases, read-only files, directories, and connections already inside a transaction.
Subprocess-based tests do not load this file. Set OPEN_ERP_TEST_DURABLE_SQLITE=1 to keep the
defaults everywhere.

No native modal dialogs: a real messagebox/filedialog is an OS dialog that Tk callbacks
cannot close, so it blocks the run until someone clicks it (an unexpected error dialog once
stalled a full run for minutes). Every test gets non-blocking stand-ins that record the call;
tests that expect a dialog keep patching it themselves, and any unexpected dialog fails the
test at teardown instead of hanging. Tk-built dialogs such as simpledialog stay real because
tests drive and close them with after() callbacks.

No real databases or settings: a test that opens a store without selecting a temporary
database would otherwise fall through to this computer's saved default, the live business
database, and silently upgrade or change it. OPEN_ERP_DATABASE_PATH points at a missing file
so such a test fails loudly instead, and APPDATA points at an empty folder so the real database
list and settings are never read or written. The Qt client's preferences, normally kept in the
Windows registry, go to an INI file in the session's temporary folder (OPEN_ERP_QT_SETTINGS), so
tests never change them and parallel test processes never share them. Tests select their own
database as before.

No real measurement modules: OPEN_ERP_MODULES_HOME points at an empty folder, so a test that
starts the module host never launches a module installed on this computer (a real helper
program, possibly holding a real COM port, whose worker threads could crash the whole run with
a Tcl_AsyncDelete error). Tests that need modules set the variable to their own folder.

No leaked Metrology database: Metrology keeps its own process-wide database selection, which
any Metrology screen sets. It is restored after every test, so a later test (or the API it
starts) falls back to its own selected database instead of an earlier test's deleted file.
"""

import gc
import importlib
import os
import sqlite3
import time
import warnings
from pathlib import Path
from urllib.parse import parse_qs, unquote
import pytest

from dashboard_helper import record_timing, write_snapshot

DURABLE_SQLITE_ENV = "OPEN_ERP_TEST_DURABLE_SQLITE"
FAST_SQLITE_PRAGMAS = ("PRAGMA synchronous = OFF", "PRAGMA journal_mode = MEMORY")
_SQLITE_HEADER = b"SQLite format 3\x00"
_URI_ARG_POSITION = 7  # sqlite3.connect(database, timeout, detect_types, isolation_level,
#                        check_same_thread, factory, cached_statements, uri)


def pytest_addoption(parser):
    parser.addoption("--dashboard", action="store_true", help="Publish live progress to tests/progress.html")
    parser.addoption("--dashboard-output", help="Write a dashboard snapshot to this path")


def pytest_configure(config):
    output = config.getoption("dashboard_output")
    if config.getoption("dashboard") or output:
        config.pluginmanager.register(_TestDashboard(Path(output) if output else None))


class _TestDashboard:
    """Publish one local snapshot per test, without a server or an extra worker thread."""

    def __init__(self, path=None):
        self.path = path or Path(__file__).with_name(".pytest_cache") / "test-progress.js"
        self.started = time.monotonic()
        self.total = None
        self.counts = {"passed": 0, "failed": 0, "skipped": 0}
        self.failures = []
        self.outcome = None
        self.current = None
        self.current_started = None
        self.duration = 0.0
        self.recent = []
        self.slowest = []
        self.files = {}

    def pytest_sessionstart(self, session):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            self._disable(error)
            return
        self._publish()
        terminal = session.config.pluginmanager.get_plugin("terminalreporter")
        if terminal and self.path is not None:
            page = Path(__file__).parent / "tests" / "progress.html"
            terminal.write_line(f"Test dashboard: {page.as_uri()}")

    def pytest_collectreport(self, report):
        if report.failed:
            self.failures.append({"test": report.nodeid, "phase": "collection", "number": None})

    def pytest_collection_finish(self, session):
        self.total = len(session.items)

    def pytest_runtest_logstart(self, nodeid):
        self.outcome = None
        self.current = nodeid
        self.current_started = time.time()
        self.duration = 0.0
        self._publish(current=nodeid)

    def pytest_runtest_logreport(self, report):
        self.duration += report.duration
        if report.failed:
            self.outcome = "failed"
            self.failures.append({
                "test": report.nodeid, "phase": report.when, "number": sum(self.counts.values()) + 1,
            })
        elif report.skipped and self.outcome != "failed":
            self.outcome = "skipped"
        elif report.when == "call" and report.passed:
            self.outcome = "passed"

    def pytest_runtest_logfinish(self):
        # A passing call can still fail in teardown. Count the test only once.
        if self.outcome is not None:
            self.counts[self.outcome] += 1
            record_timing(self.recent, self.slowest, self.current, self.duration, self.outcome)
        if self.current is not None:
            # Per-file totals let tests/run_parallel.py balance the groups it runs at once.
            test_file = self.current.split("::", 1)[0]
            self.files[test_file] = self.files.get(test_file, 0.0) + self.duration
        self.current = None
        self.current_started = None

    def pytest_sessionfinish(self, exitstatus):
        self._publish(exit_code=int(exitstatus))

    def _disable(self, error):
        self.path = None
        warnings.warn(pytest.PytestWarning(f"Test dashboard stopped updating: {error}"))

    def _publish(self, *, current=None, exit_code=None):
        if self.path is None:
            return
        snapshot = {
            "total": self.total, **self.counts, "current": current, "exitCode": exit_code,
            "elapsed": time.monotonic() - self.started, "updated": time.time(), "failures": self.failures,
            "currentStarted": self.current_started, "recent": self.recent, "slowest": self.slowest,
            "files": self.files,
        }
        # A local page can load a sibling script without a file:// fetch or an HTTP server.
        try:
            write_snapshot(self.path, snapshot)
        except OSError as error:
            self._disable(error)


def _uri_file_path(database):
    """File path of a read-write ``file:`` URI (Open ERP opens existing databases this way)."""
    text = os.fsdecode(database) if isinstance(database, bytes) else database
    if not isinstance(text, str) or not text.startswith("file:"):
        return None
    location, _, query = text[len("file:"):].partition("?")
    if parse_qs(query) != {"mode": ["rw"]}:
        return None
    return unquote(location)


def fast_sqlite_target(database, args, kwargs, basetemp):
    """Return why a connection may use the fast pragmas, or None to keep SQLite defaults."""
    uri = kwargs.get("uri", args[_URI_ARG_POSITION - 1] if len(args) >= _URI_ARG_POSITION else False)
    if uri:
        database = _uri_file_path(database)
        if database is None:
            return None
    if isinstance(database, bytes):
        database = os.fsdecode(database)
    if not isinstance(database, (str, os.PathLike)):
        return None
    if os.fspath(database) == ":memory:":
        return "memory"
    path = Path(database).resolve()
    if not path.is_relative_to(basetemp):
        return None
    if path.exists():
        if not path.is_file() or not os.access(path, os.W_OK):
            return None
        with path.open("rb") as handle:
            header = handle.read(len(_SQLITE_HEADER))
        if header and header != _SQLITE_HEADER:
            return None
    return "basetemp"


def make_fast_connect(original_connect, basetemp):
    basetemp = Path(basetemp).resolve()

    def connect(database, *args, **kwargs):
        target = fast_sqlite_target(database, args, kwargs, basetemp)
        connection = original_connect(database, *args, **kwargs)
        if target is None or connection.in_transaction:
            return connection
        try:
            for pragma in FAST_SQLITE_PRAGMAS:
                connection.execute(pragma).fetchall()
        except sqlite3.Error as error:
            connection.close()
            raise RuntimeError(
                f"Test-only fast SQLite pragmas failed for {database!r} ({error}). Set "
                f"{DURABLE_SQLITE_ENV}=1 to run with SQLite defaults."
            ) from error
        return connection

    connect.fast_sqlite_basetemp = basetemp
    return connect


@pytest.fixture(autouse=True, scope="session")
def _fast_disposable_sqlite(tmp_path_factory):
    if os.environ.get(DURABLE_SQLITE_ENV) == "1":
        yield None
        return
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sqlite3, "connect", make_fast_connect(sqlite3.connect, tmp_path_factory.getbasetemp()))
        yield sqlite3.connect


@pytest.fixture(autouse=True, scope="session")
def _no_real_database_or_settings(tmp_path_factory):
    basetemp = tmp_path_factory.getbasetemp()
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("OPEN_ERP_DATABASE_PATH", str(basetemp / "no-database-selected.sqlite3"))
        patch.setenv("APPDATA", str(basetemp / "appdata"))
        patch.setenv("OPEN_ERP_MODULES_HOME", str(basetemp / "modules-home"))
        patch.setenv("OPEN_ERP_QT_SETTINGS", str(basetemp / "qt-settings.ini"))
        yield


@pytest.fixture(autouse=True)
def _restore_metrology_database_selection(monkeypatch):
    try:
        from inspection_tools import db as metrology_db
    except ImportError:  # Metrology is not installed in this environment.
        return
    monkeypatch.setattr(metrology_db, "_database_path", metrology_db._database_path)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol():
    """Release destroyed Tk interpreters on the test thread after pytest drops fixture arguments."""
    import tkinter as tk

    destroyed = []
    destroy = tk.Tk.destroy

    def destroy_root(root):
        destroy(root)
        destroyed.append(root)

    def release_root(root):
        # A fixture's monkeypatch can restore a destroyed default root. Keep live module roots.
        if getattr(tk, "_default_root", None) is root:
            tk._default_root = None
        # Tk removes Python commands on destroy, but their Tcl timers can fire in the next test.
        for timer in root.tk.call("after", "info"):
            root.tk.call("after", "cancel", timer)

    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(tk.Tk, "destroy", destroy_root)
            return (yield)
    finally:
        if destroyed:
            while destroyed:
                release_root(destroyed.pop())
            # Don't leave Tk cycles for a later workbook or API worker to finalize.
            gc.collect()


_MODAL_DIALOGS = {
    "tkinter.messagebox": ("showinfo", "showwarning", "showerror", "askquestion", "askokcancel",
                           "askyesno", "askyesnocancel", "askretrycancel"),
    "tkinter.filedialog": ("askopenfilename", "askopenfilenames", "asksaveasfilename",
                           "askdirectory", "askopenfile", "askopenfiles", "asksaveasfile"),
}


@pytest.fixture(autouse=True)
def _no_blocking_tk_dialogs(monkeypatch):
    shown = []
    for module_name, names in _MODAL_DIALOGS.items():
        module = importlib.import_module(module_name)
        for name in names:
            def unexpected_dialog(*args, _dialog=f"{module_name}.{name}", **kwargs):
                shown.append((_dialog, args[:2] or kwargs.get("title")))
                return None

            monkeypatch.setattr(module, name, unexpected_dialog)
    yield
    if shown:
        pytest.fail(f"Unexpected modal dialog(s) would have blocked the test run: {shown}",
                    pytrace=False)
