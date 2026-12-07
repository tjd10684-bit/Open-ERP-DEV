import os
import time

import pytest

from master_front_end import assistant_launcher
from qms_common import database


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "erp.sqlite3"))


@pytest.mark.skipif(os.name != "nt", reason="Assistant launchers are Windows programs.")
def test_launcher_script_gets_pairing_details_in_its_environment_not_its_command_line(tmp_path):
    folder = tmp_path / "My Assistant - Test"
    folder.mkdir()
    output = folder / "seen.txt"
    script = folder / "Start Assistant.cmd"
    script.write_text(
        "@echo off\r\n"
        f'> "{output}" echo %OPEN_ERP_AGENT_ENDPOINT%^|%OPEN_ERP_AGENT_PAIRING_CODE%^|%*^|%CD%\r\n',
        encoding="ascii",
    )
    assistant_launcher.save_assistant_program(script)
    assert assistant_launcher.load_assistant_program() == script

    assistant_launcher.launch_assistant(script, "http://127.0.0.1:5123", "one-time-code").wait(timeout=10)

    deadline = time.monotonic() + 5
    while not output.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert output.read_text(encoding="ascii").strip() == f"http://127.0.0.1:5123|one-time-code||{folder}"


def test_only_programs_and_launcher_scripts_can_be_chosen(tmp_path):
    document = tmp_path / "notes.txt"
    document.write_text("hello", encoding="utf-8")
    with pytest.raises(ValueError):
        assistant_launcher.save_assistant_program(document)
    with pytest.raises(ValueError):
        assistant_launcher.launch_assistant(document, "http://127.0.0.1:5123", "code")
    assert assistant_launcher.load_assistant_program() is None
