"""Starts the assistant program chosen on this computer and hands it the Agent API pairing details.

Open ERP knows nothing about the assistant beyond the program path, so any assistant that reads
``OPEN_ERP_AGENT_ENDPOINT`` and ``OPEN_ERP_AGENT_PAIRING_CODE`` at startup can pair itself.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from qms_common.database import get_config_dir

ENDPOINT_VARIABLE = "OPEN_ERP_AGENT_ENDPOINT"
PAIRING_CODE_VARIABLE = "OPEN_ERP_AGENT_PAIRING_CODE"
PROGRAM_SUFFIXES = (".exe", ".cmd", ".bat")
_PREFERENCES_FILE = "preferences.json"
_PROGRAM_KEY = "assistant_program"


def load_assistant_program() -> Path | None:
    """The assistant program saved on this computer, or None when none is set or it no longer exists."""
    try:
        data = json.loads((get_config_dir() / _PREFERENCES_FILE).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    value = data.get(_PROGRAM_KEY) if isinstance(data, dict) else None
    if not isinstance(value, str) or not value:
        return None
    program = Path(value)
    return program if program.is_file() and program.suffix.lower() in PROGRAM_SUFFIXES else None


def save_assistant_program(program: Path) -> None:
    if program.suffix.lower() not in PROGRAM_SUFFIXES:
        raise ValueError("Choose a program (.exe) or a launcher script (.cmd or .bat).")
    path = get_config_dir() / _PREFERENCES_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    data[_PROGRAM_KEY] = str(program)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def launch_assistant(program: Path, endpoint: str, pairing_code: str) -> subprocess.Popen:
    """Start ``program`` with the pairing details in its environment, never on its command line."""
    if not program.is_file():
        raise FileNotFoundError(f"The assistant program was not found:\n{program}")
    if program.suffix.lower() not in PROGRAM_SUFFIXES:
        raise ValueError("The assistant program must be an .exe, .cmd or .bat file.")
    environment = {**os.environ, ENDPOINT_VARIABLE: endpoint, PAIRING_CODE_VARIABLE: pairing_code}
    flags = 0
    if os.name == "nt" and program.suffix.lower() in (".cmd", ".bat"):
        # Launcher scripts may show first-run setup progress, so give them their own console.
        flags = subprocess.CREATE_NEW_CONSOLE  # type: ignore[attr-defined]
    return subprocess.Popen(  # noqa: S603 - a program the user chose on this computer, run without a shell.
        [str(program)],
        cwd=str(program.parent),
        env=environment,
        creationflags=flags,
    )
