"""Guards for the suite-wide test infrastructure in the repository-root conftest.py."""

import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from qms_common import database

REPO_ROOT = Path(__file__).resolve().parents[1]
DURABLE_ENV = "OPEN_ERP_TEST_DURABLE_SQLITE"
SQLITE_DEFAULTS = (2, "delete")  # synchronous=FULL, rollback journal deleted after commit
FAST = (0, "memory")


def _modes(connection):
    return (connection.execute("PRAGMA synchronous").fetchone()[0],
            connection.execute("PRAGMA journal_mode").fetchone()[0])


def _modes_of(*args, **kwargs):
    connection = sqlite3.connect(*args, **kwargs)
    try:
        return _modes(connection)
    finally:
        connection.close()


def _expected_tmp_modes():
    return SQLITE_DEFAULTS if os.environ.get(DURABLE_ENV) == "1" else FAST


@pytest.fixture
def outside_basetemp(tmp_path_factory):
    folder = tmp_path_factory.getbasetemp().parent / f"conftest-external-{uuid.uuid4().hex}"
    folder.mkdir()
    yield folder
    shutil.rmtree(folder, ignore_errors=True)


def test_tmp_database_mode_matches_opt_out_setting(tmp_path):
    assert _modes_of(tmp_path / "scratch.sqlite3") == _expected_tmp_modes()
    path = database.create_database_file(tmp_path / "suite.sqlite3")
    with database.open_connection(path) as connection:
        assert _modes(connection) == _expected_tmp_modes()


def test_explicit_memory_database_is_fast():
    expected = SQLITE_DEFAULTS[0] if os.environ.get(DURABLE_ENV) == "1" else 0
    assert _modes_of(":memory:") == (expected, "memory")


def test_database_outside_basetemp_keeps_sqlite_defaults(outside_basetemp, tmp_path, monkeypatch):
    external = database.create_database_file(outside_basetemp / "external.sqlite3")
    assert _modes_of(external) == SQLITE_DEFAULTS
    assert _modes_of(str(tmp_path / ".." / ".." / outside_basetemp.name / "external.sqlite3")) == SQLITE_DEFAULTS
    monkeypatch.setattr(database, "_database_path", external)
    with database.open_connection() as connection:
        assert _modes(connection) == SQLITE_DEFAULTS


def test_uri_and_read_only_opens_keep_defaults_and_original_errors(tmp_path):
    path = database.create_database_file(tmp_path / "ro.sqlite3")
    uri = path.as_uri()
    assert _modes_of(uri + "?mode=ro", uri=True) == SQLITE_DEFAULTS
    with sqlite3.connect(uri + "?mode=ro", uri=True) as connection:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("CREATE TABLE nope (id INTEGER)")
    with pytest.raises(sqlite3.OperationalError, match="unable to open"):
        sqlite3.connect((tmp_path / "missing.sqlite3").as_uri() + "?mode=ro", uri=True)

    os.chmod(path, stat.S_IREAD)
    try:
        assert _modes_of(path) == SQLITE_DEFAULTS
        with sqlite3.connect(path) as connection:
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                connection.execute("CREATE TABLE nope (id INTEGER)")
    finally:
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)


def test_invalid_files_and_directories_fail_like_plain_sqlite(tmp_path):
    bogus = tmp_path / "not-a-database.sqlite3"
    bogus.write_bytes(b"definitely not sqlite " * 20)
    connection = sqlite3.connect(bogus)
    try:
        with pytest.raises(sqlite3.DatabaseError, match="file is not a database"):
            connection.execute("SELECT * FROM sqlite_master").fetchall()
    finally:
        connection.close()
    with pytest.raises(database.DatabaseError, match="file is not a database"):
        with database.open_connection(bogus) as connection:
            connection.execute("SELECT * FROM sqlite_master").fetchall()
    with pytest.raises(sqlite3.OperationalError, match="unable to open"):
        sqlite3.connect(tmp_path)


def test_rollback_and_failed_transactions_are_preserved(tmp_path):
    path = database.create_database_file(tmp_path / "rollback.sqlite3")
    with database.open_connection(path) as connection:
        connection.execute("CREATE TABLE item (id INTEGER PRIMARY KEY, name TEXT NOT NULL)")
    connection = sqlite3.connect(path)
    try:
        connection.execute("INSERT INTO item (name) VALUES ('rolled back')")
        connection.rollback()
    finally:
        connection.close()
    with pytest.raises(database.DatabaseError):
        with database.open_connection(path) as connection:
            connection.execute("INSERT INTO item (name) VALUES ('also rolled back')")
            connection.execute("INSERT INTO item (name) VALUES (NULL)")
    with database.open_connection(path) as connection:
        connection.execute("INSERT INTO item (name) VALUES ('kept')")
    with database.open_connection(path) as connection:
        assert [row["name"] for row in connection.execute("SELECT name FROM item")] == ["kept"]
        assert _modes(connection) == _expected_tmp_modes()


def test_connection_opened_inside_transaction_is_left_alone(tmp_path):
    connection = sqlite3.connect(tmp_path / "manual.sqlite3", autocommit=False)
    try:
        assert connection.in_transaction
        assert _modes(connection) == SQLITE_DEFAULTS
    finally:
        connection.close()


def test_measurement_modules_never_use_the_modules_installed_on_this_computer(tmp_path_factory):
    from qms_common.measurement_modules.paths import modules_home

    assert modules_home().resolve().is_relative_to(tmp_path_factory.getbasetemp().resolve())


def test_metrology_database_selection_does_not_leak_into_the_next_test(tmp_path):
    result = _run_probe(tmp_path, """\
from inspection_tools import db

def test_first(tmp_path):
    db.configure_database(tmp_path / "metrology.sqlite3")

def test_next():
    assert db._database_path is None
""")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "2 passed" in result.stdout


def test_durable_opt_out_restores_defaults_for_tmp_databases(tmp_path):
    env = {**os.environ, DURABLE_ENV: "1"}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--basetemp={tmp_path / 'child'}",
         f"{Path(__file__).resolve()}::test_tmp_database_mode_matches_opt_out_setting",
         f"{Path(__file__).resolve()}::test_explicit_memory_database_is_fast"],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "2 passed" in result.stdout


def _run_probe(tmp_path, source, *options):
    probe = tmp_path / "test_probe.py"
    probe.write_text(source, encoding="utf-8")
    shutil.copy(REPO_ROOT / "conftest.py", tmp_path / "conftest.py")
    shutil.copy(REPO_ROOT / "dashboard_helper.py", tmp_path / "dashboard_helper.py")
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--basetemp={tmp_path / 'child'}",
         "--rootdir", str(tmp_path), *options, str(probe)],
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
    )


def _progress(path):
    script = path.read_text(encoding="utf-8")
    return json.loads(script.removeprefix("showProgress(").removesuffix(");"))


def test_dashboard_reports_live_progress_and_counts_teardown_failure_once(tmp_path):
    result = _run_probe(tmp_path, """\
import shutil
import pytest

def test_pass():
    pass

def test_skip():
    pytest.skip()

def test_failure():
    pytest.fail()

@pytest.fixture
def broken():
    yield
    pytest.fail()

def test_last(broken):
    shutil.copy(".pytest_cache/test-progress.js", "live.js")
""", "--dashboard")
    assert result.returncode == 1, result.stdout + result.stderr
    live = _progress(tmp_path / "live.js")
    assert live["current"].endswith("::test_last") and live["exitCode"] is None
    assert (live["total"], live["passed"], live["skipped"], live["failed"]) == (4, 1, 1, 1)
    final = _progress(tmp_path / ".pytest_cache" / "test-progress.js")
    assert final["exitCode"] == 1 and final["current"] is None
    assert (final["passed"], final["skipped"], final["failed"]) == (1, 1, 2)
    assert [(f["number"], f["phase"]) for f in final["failures"]] == [(3, "call"), (4, "teardown")]
    assert len(final["recent"]) == 4 and len(final["slowest"]) == 4
    assert final["recent"][-1]["outcome"] == "failed"
    assert all(item["seconds"] >= 0 for item in final["recent"])
    assert list(final["files"]) == ["test_probe.py"]
    assert final["files"]["test_probe.py"] == pytest.approx(sum(item["seconds"] for item in final["recent"]))


def test_dashboard_timing_history_is_bounded():
    from dashboard_helper import record_timing

    recent, slowest = [], []
    for number in range(15):
        record_timing(recent, slowest, str(number), float(number), "passed")
    assert [entry["test"] for entry in recent] == [str(number) for number in range(5, 15)]
    assert [entry["seconds"] for entry in slowest] == list(map(float, range(14, 4, -1)))


def test_dashboard_snapshot_read_retries_transient_sharing_errors(tmp_path, monkeypatch):
    import dashboard_helper

    snapshot = tmp_path / "progress.js"
    dashboard_helper.write_snapshot(snapshot, {"passed": 1})
    read_text = Path.read_text
    attempts = []

    def blocked_read(path, *args, **kwargs):
        attempts.append(path)
        if len(attempts) < 3:
            raise PermissionError("file is being replaced")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", blocked_read)
    monkeypatch.setattr(dashboard_helper.time, "sleep", lambda _seconds: None)
    assert dashboard_helper.read_snapshot(snapshot) == {"passed": 1}
    assert len(attempts) == 3

    def locked_read(*_args, **_kwargs):
        raise PermissionError("locked")

    monkeypatch.setattr(Path, "read_text", locked_read)
    with pytest.raises(PermissionError, match="locked"):
        dashboard_helper.read_snapshot(snapshot)


def test_parallel_runner_keeps_area_results_and_temporary_paths_separate(tmp_path, monkeypatch):
    import importlib.util
    from dashboard_helper import read_snapshot, write_snapshot

    spec = importlib.util.spec_from_file_location("parallel_runner", REPO_ROOT / "tests" / "run_parallel.py")
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    for folder in ("packages", "libs"):
        (tmp_path / folder).mkdir()
    paths = {}
    for name in ("alpha", "beta", "gamma"):
        paths[name] = tmp_path / "packages" / name
        paths[name].mkdir()
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.setattr(runner, "CACHE", tmp_path / ".pytest_cache")
    monkeypatch.setattr(runner, "DASHBOARD", tmp_path / ".pytest_cache" / "test-progress.js")
    monkeypatch.setattr(runner.time, "sleep", lambda _seconds: None)
    started, active, peak = [], [], []

    class Process:
        def __init__(self, command, **_kwargs):
            self.command = command
            self.finished = False
            started.append(command)
            active.append(self)
            peak.append(len(active))
            output = next(arg.split("=", 1)[1] for arg in command if arg.startswith("--dashboard-output="))
            name = Path(command[-1]).name
            write_snapshot(Path(output), {
                "total": 1, "passed": 1, "failed": 0, "skipped": 0, "current": None,
                "exitCode": 0, "elapsed": 1, "updated": 1, "failures": [],
                "recent": [{"test": name, "seconds": 1, "finished": 1, "outcome": "passed"}],
                "slowest": [{"test": name, "seconds": 1, "finished": 1, "outcome": "passed"}],
                "files": {f"packages/{name}/tests/test_{name}.py": 2.5},
            })

        def poll(self):
            if not self.finished:
                active.remove(self)
                self.finished = True
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", Process)
    assert runner.run(paths, 2) == 0
    assert max(peak) == 2 and len(started) == 3
    temp_paths = [next(arg for arg in command if arg.startswith("--basetemp=")) for command in started]
    assert len(set(temp_paths)) == 3
    temp_dirs = [Path(arg.split("=", 1)[1]) for arg in temp_paths]
    assert all(path.name.isdecimal() and len(path.parent.name) <= 10 for path in temp_dirs)
    final = read_snapshot(runner.DASHBOARD)
    assert (final["total"], final["passed"], final["exitCode"]) == (3, 3, 0)
    assert {area["name"] for area in final["areas"]} == set(paths)
    assert len(final["recent"]) == len(final["slowest"]) == 3
    assert runner.load_timings() == {f"packages/{name}/tests/test_{name}.py": 2.5 for name in paths}

    class MissingSnapshot:
        def __init__(self, _command, **_kwargs):
            pass

        def poll(self):
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", MissingSnapshot)
    assert runner.run({"alpha": paths["alpha"]}, 1) == 1
    final = read_snapshot(runner.DASHBOARD)
    assert final["exitCode"] == 1
    assert "did not publish" in final["areas"][0]["error"]


def test_parallel_runner_ignores_module_template(tmp_path, monkeypatch):
    import importlib.util

    spec = importlib.util.spec_from_file_location("parallel_runner", REPO_ROOT / "tests" / "run_parallel.py")
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    (tmp_path / "packages" / "_module_template" / "tests").mkdir(parents=True)
    (tmp_path / "packages" / "real-module" / "tests").mkdir(parents=True)
    (tmp_path / "libs").mkdir()
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    assert set(runner.areas()) == {"real-module", "test-infrastructure"}


def test_parallel_runner_splits_only_qt_and_api_tests_into_balanced_groups_longest_first(tmp_path, monkeypatch):
    import importlib.util

    spec = importlib.util.spec_from_file_location("parallel_runner", REPO_ROOT / "tests" / "run_parallel.py")
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.setattr(runner, "SHARD_SECONDS", 300)
    timings = {}
    for area, seconds in (("master-qt", {"a": 300, "b": 200, "c": 100, "d": 100, "e": 50}),
                          ("erp-api", {"h": 280, "i": 120, "j": 100}),
                          ("tk-screens", {"f": 200, "g": 60})):
        (tmp_path / "packages" / area / "tests").mkdir(parents=True)
        for name, value in seconds.items():
            (tmp_path / "packages" / area / "tests" / f"test_{name}.py").touch()
            timings[f"packages/{area}/tests/test_{name}.py"] = value
    (tmp_path / "libs").mkdir()
    (tmp_path / "tests").mkdir()

    planned = runner.plan(runner.areas(), timings)

    assert [(name, sorted(path.stem for path in targets)) for name, targets in planned.items()] == [
        ("master-qt-1", ["test_a"]),  # 300 s
        ("erp-api-1", ["test_h"]),  # 280 s
        ("tk-screens", ["tk-screens"]),  # 260 s, whole: Tk tests share windows and focus
        ("master-qt-2", ["test_b", "test_e"]),  # 250 s
        ("erp-api-2", ["test_i", "test_j"]),  # 220 s
        ("master-qt-3", ["test_c", "test_d"]),  # 200 s
        ("test-infrastructure", ["tests"]),
    ]


def test_dashboard_keeps_unrun_tests_after_early_stop(tmp_path):
    result = _run_probe(tmp_path, "def test_fail(): assert False\ndef test_next(): pass\n", "--dashboard", "-x")
    assert result.returncode == 1, result.stdout + result.stderr
    final = _progress(tmp_path / ".pytest_cache" / "test-progress.js")
    assert (final["total"], final["failed"], final["passed"], final["exitCode"]) == (2, 1, 0, 1)


def test_dashboard_keeps_updating_while_the_page_reads_a_snapshot(tmp_path):
    result = _run_probe(tmp_path, """\
import shutil
import threading

def test_page_reads_snapshot():
    reader = open(".pytest_cache/test-progress.js", "rb")
    threading.Timer(0.2, reader.close).start()

def test_next():
    shutil.copy(".pytest_cache/test-progress.js", "live.js")
""", "--dashboard")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Test dashboard stopped updating" not in result.stdout + result.stderr
    assert _progress(tmp_path / "live.js")["current"].endswith("::test_next")


def test_dashboard_warns_without_aborting_tests_if_cache_is_unavailable(tmp_path):
    (tmp_path / ".pytest_cache").touch()
    result = _run_probe(tmp_path, "def test_ok(): pass\n", "--dashboard")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Test dashboard stopped updating" in result.stdout + result.stderr
    assert "Test dashboard: file:" not in result.stdout


def test_tk_root_is_released_on_the_test_thread_before_the_next_test(tmp_path):
    result = _run_probe(tmp_path, """\
import gc
import threading
import tkinter as tk
import weakref

import pytest

released = []

def on_release(interpreter):
    released.append((threading.current_thread(), list(interpreter.call("after", "info"))))

@pytest.fixture
def window(monkeypatch):
    root = tk.Tk()
    root.withdraw()
    monkeypatch.setattr(tk, "_default_root", root)
    root.status = tk.StringVar(root)
    root.after_idle(lambda: None)
    weakref.finalize(root, on_release, root.tk)
    yield root
    root.destroy()

def test_first(window):
    gc.disable()  # Only explicit collection can release the window/variable cycle.

def test_next():
    try:
        assert tk._default_root is None
        assert released == [(threading.main_thread(), [])]
    finally:
        gc.enable()
""")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "2 passed" in result.stdout


def test_dialog_guard_reports_unexpected_dialogs(tmp_path):
    result = _run_probe(
        tmp_path,
        "from tkinter import messagebox\n"
        "def test_unexpected():\n"
        "    messagebox.showerror('Probe', 'boom')\n",
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Unexpected modal dialog(s)" in result.stdout
    assert "1 passed, 1 error" in result.stdout
