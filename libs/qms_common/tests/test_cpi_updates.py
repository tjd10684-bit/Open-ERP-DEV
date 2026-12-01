"""Validated BLS annual data, the shared database table, administrator gating and quarterly/manual checks."""

from datetime import date, datetime, timezone
import json
import logging
from urllib.error import URLError

import pytest

from qms_common import cpi_updates, inflation
from qms_common.database import DatabaseError, configure_database, create_database_file, open_connection, reset_schema_cache


@pytest.fixture
def isolated_cpi(tmp_path):
    database = create_database_file(tmp_path / "cpi.sqlite3")
    configure_database(database)
    original = inflation.CPI_ANNUAL.copy()
    inflation._refresh_state = None
    inflation.refresh_cpi(force=True)
    yield database
    configure_database(None)
    inflation.CPI_ANNUAL.clear()
    inflation.CPI_ANNUAL.update(original)
    inflation._refresh_state = None


def stored(database):
    with open_connection(database) as connection:
        return [tuple(row) for row in connection.execute(
            "SELECT year, value, source, updated_by FROM cpi_annual ORDER BY year")]


def bls_payload():
    return {
        "status": "REQUEST_SUCCEEDED",
        "Results": {"series": [{"seriesID": "CUUR0000SA0", "data": [
            {"year": str(year), "period": "M13", "value": str(300 + year - 2020)}
            for year in range(2016, 2026)
        ] + [{"year": "2025", "period": "M12", "value": "999"}]}]},
    }


class Response:
    def __init__(self, content):
        self.content = content

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, count):
        return self.content[:count]


def test_bls_request_only_uses_annual_correct_series_and_no_business_data(monkeypatch):
    requests = []

    def open_url(request, timeout):
        requests.append((request, timeout))
        return Response(json.dumps(bls_payload()).encode())

    monkeypatch.setattr(inflation, "urlopen", open_url)
    result = inflation.fetch_annual_cpi(date(2026, 10, 17))
    assert result == {year: float(300 + year - 2020) for year in range(2016, 2026)}
    request, timeout = requests[0]
    assert request.full_url.endswith("CUUR0000SA0?startyear=2016&endyear=2025&annualaverage=true")
    assert request.data is None and timeout == 15
    assert request.full_url.startswith("https://api.bls.gov/")


@pytest.mark.parametrize("kind", ["failed", "wrong_series", "duplicate", "missing", "negative",
                                       "nan", "infinity", "current", "bad_data", "bad_year", "large"])
def test_rejects_invalid_or_partial_bls_responses(monkeypatch, kind):
    payload = bls_payload()
    series = payload["Results"]["series"][0]
    if kind == "failed":
        payload["status"] = "REQUEST_NOT_PROCESSED"
    elif kind == "wrong_series":
        series["seriesID"] = "OTHER"
    elif kind == "duplicate":
        series["data"].append(series["data"][0])
    elif kind == "missing":
        series["data"].pop(0)
    elif kind in ("negative", "nan", "infinity"):
        series["data"][0]["value"] = {"negative": "-1", "nan": "NaN", "infinity": "Infinity"}[kind]
    elif kind == "current":
        series["data"][0]["year"] = "2026"
    elif kind == "bad_data":
        series["data"] = None
    elif kind == "bad_year":
        series["data"][0]["year"] = "oops"
    content = b"x" * (inflation.MAX_RESPONSE_BYTES + 1) if kind == "large" else json.dumps(payload).encode()
    monkeypatch.setattr(inflation, "urlopen", lambda *_a, **_k: Response(content))
    with pytest.raises(ValueError):
        inflation.fetch_annual_cpi(date(2026, 10, 17))


def test_latest_completed_year_may_not_yet_be_published(monkeypatch):
    payload = bls_payload()
    payload["Results"]["series"][0]["data"] = [
        record for record in payload["Results"]["series"][0]["data"] if record["year"] != "2025"
    ]
    monkeypatch.setattr(inflation, "urlopen", lambda *_a, **_k: Response(json.dumps(payload).encode()))
    assert max(inflation.fetch_annual_cpi(date(2026, 1, 1))) == 2024


def test_update_is_stored_in_shared_database_and_preserves_export_identity(isolated_cpi):
    from crystal_ball.inflation import CPI_ANNUAL as crystal_values

    identity = id(inflation.CPI_ANNUAL)
    now = datetime(2026, 10, 17, tzinfo=timezone.utc)
    inflation.save_cpi_update({2025: 322.0}, now, updated_by="Pat Admin")
    assert crystal_values[2025] == 322
    assert id(inflation.CPI_ANNUAL) == identity
    assert inflation.CPI_ANNUAL[2000] == 172.2
    with open_connection(isolated_cpi) as connection:
        row = connection.execute(
            "SELECT value, source, updated_at, updated_by FROM cpi_annual WHERE year = 2025").fetchone()
    assert tuple(row) == (322.0, "BLS", now.isoformat(), "Pat Admin")
    inflation.CPI_ANNUAL[2025] = 1
    assert inflation.refresh_cpi(force=True)
    assert inflation.CPI_ANNUAL[2025] == 322
    assert inflation.inflation_factor(2025, 2025) == 1


def test_bundled_values_seed_an_empty_database_once(isolated_cpi):
    rows = stored(isolated_cpi)
    assert {year: value for year, value, *_ in rows} == inflation._BUNDLED_CPI
    assert {source for *_, source, _by in rows} == {"bundled"}
    with open_connection(isolated_cpi) as connection:
        connection.execute("UPDATE cpi_annual SET value = 999 WHERE year = 2024")
        connection.execute("DELETE FROM cpi_annual WHERE year = 2000")
    reset_schema_cache()
    assert inflation.refresh_cpi(force=True)
    assert inflation.CPI_ANNUAL[2024] == 999
    assert 2000 not in inflation.CPI_ANNUAL


def test_failed_or_invalid_update_leaves_data_unchanged(isolated_cpi, monkeypatch):
    now = datetime.now(timezone.utc)
    before, rows = inflation.CPI_ANNUAL.copy(), stored(isolated_cpi)
    with pytest.raises(ValueError):
        inflation.save_cpi_update({now.year: 999})
    with monkeypatch.context() as patch:
        patch.setattr(inflation, "begin_write", lambda _connection: (_ for _ in ()).throw(
            DatabaseError("database is locked")))
        with pytest.raises(DatabaseError, match="locked"):
            inflation.save_cpi_update({2025: 999})
    with monkeypatch.context() as patch:
        patch.setattr(inflation, "read_cpi", lambda _connection: (_ for _ in ()).throw(ValueError("bad")))
        with pytest.raises(ValueError, match="bad"):
            inflation.save_cpi_update({2025: 999})
    assert inflation.CPI_ANNUAL == before
    assert stored(isolated_cpi) == rows


def test_invalid_or_unreachable_shared_data_logs_and_retains_existing_values(isolated_cpi, tmp_path, caplog):
    before = inflation.CPI_ANNUAL.copy()
    with open_connection(isolated_cpi) as connection:
        connection.execute("UPDATE cpi_annual SET value = 'oops' WHERE year = 2020")
    assert inflation.refresh_cpi(force=True) is False
    assert inflation.CPI_ANNUAL == before
    assert "Could not load shared CPI data" in caplog.text
    caplog.clear()
    assert inflation.refresh_cpi(tmp_path / "missing.sqlite3", force=True) is False
    assert inflation.CPI_ANNUAL == before and "Could not load shared CPI data" in caplog.text


def test_calculations_pick_up_other_pcs_updates_without_restart(isolated_cpi):
    assert inflation.dollar_base_year(date(2026, 3, 1)) == 2025
    with open_connection(isolated_cpi) as connection:
        connection.execute("UPDATE cpi_annual SET value = 400 WHERE year = 2025")
    inflation.dollar_base_year(date(2026, 3, 1))
    assert inflation.CPI_ANNUAL[2025] == 321.943
    inflation._refresh_state = (inflation._refresh_state[0] - inflation.REFRESH_SECONDS - 1, True)
    inflation.dollar_base_year(date(2026, 3, 1))
    assert inflation.CPI_ANNUAL[2025] == 400


def test_claim_is_shared_and_invalid_state_does_not_block_checks(isolated_cpi, caplog):
    now = datetime(2026, 10, 17, tzinfo=timezone.utc)
    assert inflation.claim_cpi_check(now, manual=False, updated_by="Pat")
    assert not inflation.claim_cpi_check(now.replace(month=11), manual=False)
    assert inflation.claim_cpi_check(now.replace(month=11), manual=True)
    with open_connection(isolated_cpi) as connection:
        connection.execute("UPDATE cpi_update_state SET last_attempt = 'yesterday'")
    with caplog.at_level(logging.WARNING):
        assert inflation.claim_cpi_check(now, manual=False)
    assert "Could not read CPI check state" in caplog.text


@pytest.mark.parametrize("previous,now,due", [
    ("2026-01-31", "2026-04-29", False),
    ("2026-01-31", "2026-04-30", True),
    ("2026-11-30", "2027-02-28", True),
    ("2026-10-17", "2026-12-31", False),
    ("2026-10-17", "2027-01-17", True),
    ("2026-10-17", "2026-10-16", True),
])
def test_three_calendar_month_interval(previous, now, due):
    assert inflation.quarterly_due(
        datetime.fromisoformat(previous).replace(tzinfo=timezone.utc),
        datetime.fromisoformat(now).replace(tzinfo=timezone.utc),
    ) is due


class FakeRoot:
    def __init__(self):
        self.callbacks = {}
        self.sequence = 0
        self.modal = None
        self.events = []

    def after(self, delay, callback):
        self.sequence += 1
        self.callbacks[self.sequence] = (delay, callback)
        return self.sequence

    def after_cancel(self, identity):
        self.callbacks.pop(identity, None)

    def grab_current(self):
        return self.modal

    def event_generate(self, event, **_kwargs):
        self.events.append(event)

    def tick(self):
        identity = next(iter(self.callbacks))
        _, callback = self.callbacks.pop(identity)
        callback()


class ImmediateThread:
    def __init__(self, *, target, **_kwargs):
        self.target = target

    def start(self):
        self.target()


@pytest.fixture
def checker(isolated_cpi, monkeypatch):
    root = FakeRoot()
    checker = cpi_updates.CPIUpdater(root)
    monkeypatch.setattr(cpi_updates, "Thread", ImmediateThread)
    dialogs = []
    for name in ("showinfo", "showwarning"):
        monkeypatch.setattr(cpi_updates.messagebox, name,
                            lambda *a, _name=name, **_k: dialogs.append((_name, a)))
    return checker, root, dialogs, isolated_cpi


def test_startup_throttled_manual_override_and_shared_values(checker, monkeypatch):
    checker, root, dialogs, database = checker
    calls = []
    monkeypatch.setattr(cpi_updates, "fetch_annual_cpi", lambda: calls.append(True) or {2025: 322})
    checker.updated_by = "Pat Admin"
    checker.schedule_startup()
    root.tick()
    root.tick()
    assert len(calls) == 1 and not dialogs
    assert inflation.CPI_ANNUAL[2025] == 322
    assert (2025, 322.0, "BLS", "Pat Admin") in stored(database)
    checker.check()
    assert len(calls) == 1
    restarted = cpi_updates.CPIUpdater(root)
    restarted.check()
    assert len(calls) == 1
    checker.check(manual=True)
    root.tick()
    assert len(calls) == 2 and dialogs[-1][0] == "showinfo"
    with open_connection(database) as connection:
        connection.execute("UPDATE cpi_update_state SET last_attempt = '2020-01-01T00:00:00+00:00'")
    checker.check()
    root.tick()
    assert len(calls) == 3


def test_failure_keeps_data_automatic_logs_manual_reports(checker, monkeypatch, caplog):
    checker, root, dialogs, database = checker
    inflation.save_cpi_update({2025: 322})
    original = stored(database)
    monkeypatch.setattr(cpi_updates, "fetch_annual_cpi",
                        lambda: (_ for _ in ()).throw(URLError("offline")))
    checker.check()
    root.tick()
    assert not dialogs and "CPI update failed" in caplog.text
    checker.check(manual=True)
    root.tick()
    assert dialogs[-1][0] == "showwarning" and "offline" in dialogs[-1][1][1]
    assert stored(database) == original


def test_unreachable_database_reports_manual_and_logs_automatic(checker, monkeypatch, caplog):
    checker, root, dialogs, _database = checker
    calls = []
    monkeypatch.setattr(cpi_updates, "fetch_annual_cpi", lambda: calls.append(True) or {2025: 322})
    monkeypatch.setattr(cpi_updates, "claim_cpi_check", lambda *_a, **_k: (_ for _ in ()).throw(
        DatabaseError("database is locked")))
    checker.check()
    assert not dialogs and not calls and "Could not save CPI check state" in caplog.text
    checker.check(manual=True)
    assert dialogs[-1][0] == "showwarning" and "locked" in dialogs[-1][1][1]
    assert not calls and not root.callbacks


def test_only_administrators_update_the_shared_table(checker, monkeypatch):
    checker, root, dialogs, database = checker
    calls = []
    monkeypatch.setattr(cpi_updates, "fetch_annual_cpi", lambda: calls.append(True) or {2025: 322})
    checker.allowed = False
    checker.schedule_startup()
    root.tick()
    assert not calls and not dialogs
    checker.check(manual=True)
    assert dialogs[-1][0] == "showinfo" and "administrator" in dialogs[-1][1][1]
    assert not calls and not root.callbacks
    with open_connection(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM cpi_update_state").fetchone()[0] == 0
    assert inflation.CPI_ANNUAL[2025] == 321.943
    checker.allowed = True
    checker.check(manual=True)
    root.tick()
    assert calls and inflation.CPI_ANNUAL[2025] == 322


def test_inflight_manual_request_waits_for_modal_and_stop_cancels(checker, monkeypatch):
    checker, root, dialogs, _path = checker
    calls = []
    monkeypatch.setattr(cpi_updates, "fetch_annual_cpi", lambda: calls.append(True) or {2025: 322})
    checker.check()
    checker.check(manual=True)
    root.modal = object()
    root.tick()
    assert not dialogs and len(calls) == 1
    root.modal = None
    root.tick()
    assert dialogs[-1][0] == "showinfo"
    checker.schedule_startup()
    checker.stop()
    assert not root.callbacks
    checker.check(manual=True)
    assert len(calls) == 1


def test_menu_commands_share_one_controller_and_refresh_bindings_cleanup(isolated_cpi, monkeypatch):
    import tkinter as tk
    from quote_builder.app import add_menu as quote_menu
    from crystal_ball.app import add_menu as crystal_menu

    root = tk.Tk()
    root.withdraw()
    try:
        calls = []
        updater = cpi_updates.get_cpi_updater(root)
        monkeypatch.setattr(updater, "check", lambda **kwargs: calls.append(kwargs))
        menu = tk.Menu(root)
        quote_menu(menu, root)
        crystal_menu(menu, root)
        for index in range(2):
            submenu = root.nametowidget(menu.entrycget(index + 1, "menu"))
            last = submenu.index("end")
            assert submenu.entrycget(last, "label") == "Update CPI Data..."
            submenu.invoke(last)
        assert calls == [{"manual": True}, {"manual": True}]
        updater.allowed = False
        locked = tk.Menu(root)
        quote_menu(locked, root)
        crystal_menu(locked, root)
        for index in range(2):
            submenu = root.nametowidget(locked.entrycget(index + 1, "menu"))
            last = submenu.index("end")
            assert submenu.entrycget(last, "label") == "Update CPI Data..."
            assert str(submenu.entrycget(last, "state")) == "disabled"
        frame = tk.Frame(root)
        cpi_updates.on_cpi_updated(frame, lambda: calls.append("refresh"))
        root.update()
        root.event_generate("<<CPIDataUpdated>>", when="tail")
        root.update()
        assert calls[-1] == "refresh"
        frame.destroy()
        size = len(calls)
        root.event_generate("<<CPIDataUpdated>>", when="tail")
        root.update()
        assert len(calls) == size
    finally:
        root.destroy()
