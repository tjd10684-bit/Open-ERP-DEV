import os
import time
from dataclasses import replace
from datetime import date, datetime
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from employee_registry.persistence import Employee, EmployeeStore
from erp_api.client import ApiClient
from erp_api.local import LocalApiServer
from master_front_end.access import Access
from master_qt import time_tracker
from master_qt.time_tracker import TimeTrackerPage
from master_qt.time_widgets import TimePicker, week_text
from qms_common import database
from time_tracker.persistence import WorkSession

DEC = date(2026, 12, 10)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "time.sqlite3"))
    own = Employee(name="Jordan Own", employee_number="EMP-21")
    other = Employee(name="Other Employee", employee_number="EMP-22")
    EmployeeStore.save(own)
    EmployeeStore.save(other)
    with LocalApiServer() as server:
        yield ApiClient(server.base_url, server.token), own, other


@pytest.fixture
def dialogs(monkeypatch):
    log = SimpleNamespace(warnings=[], questions=[], answer=QMessageBox.StandardButton.No)

    def warning(_parent, title, message, *_args):
        log.warnings.append((title, message))
        return QMessageBox.StandardButton.Ok

    def question(_parent, title, message, *_args):
        log.questions.append((title, message))
        return log.answer

    monkeypatch.setattr(QMessageBox, "warning", warning)
    monkeypatch.setattr(QMessageBox, "question", question)
    return log


def wait_for(app, page):
    deadline = time.monotonic() + 10
    while page.busy:
        app.processEvents()
        if time.monotonic() > deadline:
            pytest.fail("Time Tracker API request did not finish")
        time.sleep(0.01)
    app.processEvents()


def open_page(app, client, access=None, *, day=None):
    page = TimeTrackerPage(client, access)
    wait_for(app, page)
    if day is not None:
        page._select_day(day)
        wait_for(app, page)
    return page


def seed(client, employee, start, end, notes=""):
    session = WorkSession(employee_id=employee.entity_id, start=start, end=end, notes=notes)
    client.save_time_session(session)
    return session


def fill(page, start_date, start_time, end_date, end_time):
    page.start_date.setText(start_date)
    page.end_date.setText(end_date)
    for picker, (hour, minute, period) in ((page.start_picker, start_time), (page.end_picker, end_time)):
        picker.hour.setText(hour)
        picker.minute.setText(minute)
        picker.period.setCurrentText(period)


def test_time_tracker_uses_signed_in_employee_and_saves_minutes(app, workspace):
    client, own, other = workspace
    page = TimeTrackerPage(client, Access("Jordan Own", frozenset({"time_tracker"}), own.entity_id))
    try:
        wait_for(app, page)
        assert page.employee_box.isEnabled() is False
        assert page.employee_box.count() == 1
        assert page.employee_box.currentData() == own.entity_id
        assert all(button.isEnabled() for button in (
            page.refresh_button, page.new_button, page.open_button, page.delete_button,
            page.save_session_button, page.cancel_button,
        ))

        day = date.today().isoformat()
        fill(page, day, ("09", "10", "AM"), day, ("10", "45", "AM"))
        page.notes.setPlainText("Qt API work session")
        page.save_session()
        wait_for(app, page)

        listed = client.time_sessions(own.entity_id, date.today(), date.today())
        assert len(listed) == 1
        assert listed[0].start == f"{day}T09:10"
        assert listed[0].end == f"{day}T10:45"
        assert listed[0].notes == "Qt API work session"
        assert client.time_sessions(other.entity_id, date.today(), date.today()) == []
        assert page.save_session_button.isEnabled()
        assert page.tabs.currentIndex() == 0
        assert page.day_total.text().endswith("1h 35m")
    finally:
        page.close()


def test_time_tracker_rejects_another_employees_restored_draft(app, workspace):
    client, own, other = workspace
    page = TimeTrackerPage(client, Access("Jordan Own", frozenset({"time_tracker"}), own.entity_id))
    try:
        wait_for(app, page)
        draft = page.session_draft()
        draft["fields"]["employee_id"] = other.entity_id
        with pytest.raises(ValueError, match="another employee"):
            page.session_restore(draft)
    finally:
        page.close()


def test_restored_draft_round_trips_picker_values(app, workspace):
    client, own, _other = workspace
    page = open_page(app, client, Access("Jordan Own", frozenset({"time_tracker"}), own.entity_id))
    try:
        fill(page, "2026-12-10", ("07", "05", "PM"), "2026-12-11", ("01", "30", "AM"))
        draft = page.session_draft()
        fill(page, "2026-01-01", ("09", "00", "AM"), "2026-01-01", ("05", "00", "PM"))
        page.session_restore(draft)
        assert page.has_unsaved_changes()
        assert page.start_picker.snapshot() == {"hour": "07", "minute": "05", "period": "PM"}
        assert page.end_picker.snapshot() == {"hour": "01", "minute": "30", "period": "AM"}
        assert page.start_date.text() == "2026-12-10"
    finally:
        page.close()


def test_recovered_time_draft_rejects_later_edits_and_keeps_work(app, workspace, dialogs):
    client, own, _other = workspace
    original = seed(client, own, "2026-12-10T09:00", "2026-12-10T10:00", "Original")
    page = open_page(app, client, day=DEC)
    try:
        page.sessions_view.setCurrentItem(page.sessions_view.topLevelItem(0))
        page.open_session()
        wait_for(app, page)
        page.notes.setPlainText("Unfinished edit")
        draft = page.session_draft()
        client.save_time_session(replace(original, notes="Changed elsewhere"))
        page.session_restore(draft)
        wait_for(app, page)
        page.save_session()
        wait_for(app, page)
        assert "changed or was deleted" in dialogs.warnings[-1][1]
        assert client.time_session(original.entity_id).notes == "Changed elsewhere"
        assert page.notes.toPlainText() == "Unfinished edit" and page.has_unsaved_changes()
    finally:
        page.close()


def test_time_draft_without_baseline_is_not_restored(app, workspace):
    client, own, _other = workspace
    page = open_page(app, client, Access("Jordan Own", frozenset({"time_tracker"}), own.entity_id))
    try:
        draft = page.session_draft()
        del draft["baseline"]
        with pytest.raises(ValueError, match="lacks the original"):
            page.session_restore(draft)
    finally:
        page.close()


def test_calendar_shows_hours_week_totals_and_edits_a_session(app, workspace, dialogs):
    client, own, _other = workspace
    seed(client, own, "2026-12-10T09:00", "2026-12-10T12:30", "Morning")
    seed(client, own, "2026-12-10T13:00", "2026-12-10T17:15", "Afternoon")
    seed(client, own, "2026-12-14T08:00", "2026-12-14T09:00")
    page = open_page(app, client, day=DEC)
    try:
        assert page.month_label.text() == "December 2026"
        assert page.grid.totals[DEC] == 7 * 60 + 45
        assert page.grid.week_totals() == ["0h 00m", "7h 45m", "1h 00m", "0h 00m", "0h 00m"]
        assert page.month_total.text() == "Month: 8h 45m"
        assert page.day_total.text() == "Thursday, December 10, 2026 - Week 50 - 7h 45m"
        assert page.sessions_view.topLevelItemCount() == 2

        page.grid.grab()
        page.sessions_view.setCurrentItem(page.sessions_view.topLevelItem(1))
        page.open_session()
        wait_for(app, page)
        assert page.tabs.currentIndex() == 1
        assert page.start_picker.snapshot() == {"hour": "01", "minute": "00", "period": "PM"}
        assert not page.has_unsaved_changes()

        page.end_picker.minute.setText("30")
        assert page.has_unsaved_changes()
        page.save_session()
        wait_for(app, page)
        assert page.tabs.currentIndex() == 0
        assert not page.has_unsaved_changes()
        assert page.grid.totals[DEC] == 7 * 60 + 60
        stored = client.time_sessions(own.entity_id, DEC, DEC)
        assert sorted(item.end for item in stored) == ["2026-12-10T12:30", "2026-12-10T17:30"]
    finally:
        page.close()


def test_overnight_session_splits_days_and_delete_asks_first(app, workspace, dialogs):
    client, own, _other = workspace
    seed(client, own, "2026-12-31T22:00", "2027-01-01T02:00")
    page = open_page(app, client, day=date(2026, 12, 31))
    try:
        assert page.grid.totals[date(2026, 12, 31)] == 120
        assert page.grid.week_labels()[-1] == "Week 1 (2027)"
        assert page.grid.week_totals()[-1] == "4h 00m"
        assert page.month_total.text() == "Month: 2h 00m"

        page.sessions_view.setCurrentItem(page.sessions_view.topLevelItem(0))
        page.delete_session()
        wait_for(app, page)
        assert dialogs.questions[-1][1].startswith("Permanently delete this entire session?")
        assert len(client.time_sessions(own.entity_id, date(2026, 12, 1), date(2027, 1, 31))) == 1

        dialogs.answer = QMessageBox.StandardButton.Yes
        page.delete_session()
        wait_for(app, page)
        assert client.time_sessions(own.entity_id, date(2026, 12, 1), date(2027, 1, 31)) == []
        assert page.month_total.text() == "Month: 0h 00m"
        assert page.delete_button.isEnabled()
    finally:
        page.close()


def test_month_navigation_selects_first_day_and_respects_year_bounds(app, workspace, dialogs):
    client, own, _other = workspace
    seed(client, own, "2027-01-04T09:00", "2027-01-04T10:00")
    page = open_page(app, client, day=date(2026, 12, 31))
    try:
        page.next_button.click()
        wait_for(app, page)
        assert page.selected_day == date(2027, 1, 1)
        assert page.month_label.text() == "January 2027"
        assert page.grid.totals[date(2027, 1, 4)] == 60
        page.previous_button.click()
        wait_for(app, page)
        assert page.selected_day == date(2026, 12, 1)

        page._select_day(date(9998, 12, 31))
        wait_for(app, page)
        page.next_button.click()
        assert page.status.text() == time_tracker.YEAR_LIMIT
        assert page.selected_day.year == 9998
    finally:
        page.close()


def test_month_change_during_a_request_is_queued_not_dropped(app, workspace):
    client, own, _other = workspace
    seed(client, own, "2027-02-02T09:00", "2027-02-02T11:00")
    page = open_page(app, client, day=date(2027, 1, 15))
    try:
        page.refresh_button.click()
        assert page.busy
        page._select_day(date(2027, 2, 2))
        wait_for(app, page)
        assert page.month_label.text() == "February 2027"
        assert page.grid.totals[date(2027, 2, 2)] == 120
    finally:
        page.close()


def test_grid_click_and_keys_select_days(app, workspace):
    client, _own, _other = workspace
    page = open_page(app, client, day=DEC)
    try:
        page.resize(1000, 600)
        page.show()
        app.processEvents()
        target = date(2026, 12, 16)
        QTest.mouseClick(page.grid, Qt.MouseButton.LeftButton, pos=page.grid.day_rect(target).center().toPoint())
        wait_for(app, page)
        assert page.selected_day == target
        assert page.grid.selected == target

        QTest.keyClick(page.grid, Qt.Key.Key_Left)
        assert page.selected_day == date(2026, 12, 15)
        QTest.keyClick(page.grid, Qt.Key.Key_Down)
        assert page.selected_day == date(2026, 12, 22)
        QTest.keyClick(page.grid, Qt.Key.Key_PageDown)
        wait_for(app, page)
        assert page.selected_day == date(2027, 1, 22)
        QTest.mouseClick(page.grid, Qt.MouseButton.LeftButton, pos=QPoint(5, 5))
        assert page.selected_day == date(2027, 1, 22)
    finally:
        page.close()


def test_week_text_marks_the_adjacent_year():
    assert week_text(date(2026, 12, 6), 2026) == "Week 50"
    assert week_text(date(2026, 12, 27), 2026) == "Week 1 (2027)"
    assert week_text(date(2027, 1, 3), 2027) == "Week 2"


@pytest.mark.parametrize(("stamp", "expected"), [
    ("2026-12-10T00:00", ("12", "00", "AM", "00:00")),
    ("2026-12-10T00:05", ("12", "05", "AM", "00:05")),
    ("2026-12-10T12:00", ("12", "00", "PM", "12:00")),
    ("2026-12-10T13:45", ("01", "45", "PM", "13:45")),
    ("2026-12-10T23:59", ("11", "59", "PM", "23:59")),
])
def test_time_picker_round_trips_twelve_hour_times(app, stamp, expected):
    picker = TimePicker()
    picker.set_time(stamp)
    assert (picker.hour.text(), picker.minute.text(), picker.period.currentText(), picker.time_text()) == expected


def test_time_picker_steps_each_part_independently(app):
    picker = TimePicker("12", "59", "AM")
    picker.step("minute", 1)
    assert picker.snapshot() == {"hour": "12", "minute": "00", "period": "AM"}
    picker.step("hour", 1)
    assert picker.hour.text() == "01"
    picker.step("hour", -1)
    picker.step("hour", -1)
    assert picker.hour.text() == "11"
    picker.step("period", 1)
    assert picker.period.currentText() == "PM"
    picker.up_buttons["minute"].click()
    picker.down_buttons["minute"].click()
    picker.down_buttons["minute"].click()
    assert picker.minute.text() == "59"
    changes = []
    picker.changed.connect(lambda: changes.append(1))
    picker.step("hour", 1)
    assert changes


def test_time_picker_rejects_invalid_text_and_pads_valid_text(app, monkeypatch):
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _parent, title, message: warnings.append(message))
    picker = TimePicker()
    picker.hour.setText("7")
    picker.minute.setText("5")
    picker.hour.editingFinished.emit()
    picker.minute.editingFinished.emit()
    assert (picker.hour.text(), picker.minute.text()) == ("07", "05")
    for hour, minute in (("13", "00"), ("0", "30"), ("09", "60"), ("", "00"), ("9", "x1")):
        picker.hour.setText(hour)
        picker.minute.setText(minute)
        with pytest.raises(ValueError, match="Enter hour 1-12, minute 00-59, and AM or PM."):
            picker.time_text()
    picker.hour.setText("13")
    picker.step("minute", 1)
    assert warnings == ["Enter hour 1-12, minute 00-59, and AM or PM."]
    assert picker.minute.text() == "x1"


def test_set_current_time_fills_only_its_own_side(app, workspace, monkeypatch):
    client, _own, _other = workspace
    page = open_page(app, client, day=DEC)
    monkeypatch.setattr(time_tracker, "datetime", SimpleNamespace(
        now=lambda: datetime(2026, 12, 10, 15, 7, 42, 123), fromisoformat=datetime.fromisoformat,
    ))
    try:
        fill(page, "2026-12-01", ("09", "00", "AM"), "2026-12-02", ("05", "00", "PM"))
        page.end_now.click()
        assert page.end_date.text() == "2026-12-10"
        assert page.end_picker.snapshot() == {"hour": "03", "minute": "07", "period": "PM"}
        assert page.start_date.text() == "2026-12-01"
        assert page.start_picker.snapshot() == {"hour": "09", "minute": "00", "period": "AM"}
        page.start_now.click()
        assert page.start_picker.time_text() == "15:07"
    finally:
        page.close()


def test_dirty_editor_guards_navigation_and_employee_changes(app, workspace, dialogs):
    client, own, other = workspace
    page = open_page(app, client, day=DEC)
    try:
        assert page.employee_box.count() == 2
        first = page.employee_id
        second = other.entity_id if first == own.entity_id else own.entity_id
        page.notes.setPlainText("Unsaved")
        assert page.has_unsaved_changes()

        page._select_day(DEC)
        assert page.selected_day == DEC
        assert page.notes.toPlainText() == "Unsaved"
        assert not dialogs.questions

        page._select_day(date(2026, 12, 12))
        assert page.selected_day == DEC
        page.employee_box.setCurrentIndex(page.employee_box.findData(second))
        assert page.employee_id == first
        assert page.employee_box.currentData() == first
        assert len(dialogs.questions) == 2
        assert all(title == "Time Tracker" for title, _text in dialogs.questions)

        dialogs.answer = QMessageBox.StandardButton.Yes
        page.employee_box.setCurrentIndex(page.employee_box.findData(second))
        wait_for(app, page)
        assert page.employee_id == second
        assert page.notes.toPlainText() == ""
        assert not page.has_unsaved_changes()
    finally:
        page.close()


def test_overlap_warns_and_keeps_the_draft(app, workspace, dialogs):
    client, own, _other = workspace
    seed(client, own, "2026-12-10T09:00", "2026-12-10T12:00")
    page = open_page(app, client, Access("Jordan Own", frozenset({"time_tracker"}), own.entity_id), day=DEC)
    try:
        page.new_session()
        fill(page, "2026-12-10", ("11", "00", "AM"), "2026-12-10", ("01", "00", "PM"))
        page.save_session()
        wait_for(app, page)
        assert dialogs.warnings and dialogs.warnings[-1][0] == "Save Session"
        assert page.status.text() == dialogs.warnings[-1][1]
        assert page.tabs.currentIndex() == 1
        assert page.save_session_button.isEnabled()
        assert page.has_unsaved_changes()
        page.refresh_button.click()
        wait_for(app, page)
        assert page.start_picker.snapshot()["hour"] == "11"

        fill(page, "2026-12-10", ("12", "00", "PM"), "2026-12-10", ("11", "00", "AM"))
        page.save_session()
        assert dialogs.warnings[-1][1].startswith("End must be after start")
        assert len(client.time_sessions(own.entity_id, DEC, DEC)) == 1
    finally:
        page.close()


def test_empty_registry_explains_what_to_do_then_refresh_finds_an_employee(app, tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "empty.sqlite3"))
    with LocalApiServer() as server:
        client = ApiClient(server.base_url, server.token)
        page = open_page(app, client)
        try:
            assert page.employee_box.count() == 0
            page.new_session()
            assert page.status.text() == "Add an employee in Employee Registry, then Refresh."
            assert page.tabs.currentIndex() == 0
            EmployeeStore.save(Employee(name="Late Hire", employee_number="EMP-30"))
            page.refresh_button.click()
            wait_for(app, page)
            assert page.employee_box.count() == 1
            assert page.employee_id == page.employee_box.currentData()
            assert page.new_button.isEnabled()
        finally:
            page.close()


def test_page_without_a_connection_still_paints_its_month(app):
    page = TimeTrackerPage(None)
    try:
        assert page.month_label.text() == f"{date.today():%B %Y}"
        assert page.status.text() == "Connect to a workspace to view time sessions."
        assert not page.new_button.isEnabled()
        page.grid.grab()
    finally:
        page.close()


def test_layout_stays_usable_in_a_small_window(app, workspace):
    client, _own, _other = workspace
    page = open_page(app, client, day=DEC)
    try:
        page.resize(1000, 600)
        page.show()
        app.processEvents()
        assert page.grid.height() > 100
        assert page.sessions_view.height() >= 70
        assert not page.grid.grab().isNull()
        page.tabs.setCurrentIndex(1)
        app.processEvents()
        assert page.save_session_button.isVisible()
        assert page.start_picker.width() > 100 and page.end_picker.width() > 100
    finally:
        page.close()
