"""Check that this PC has the pinned Python and libraries.

A release bundles the Python and libraries of the PC that builds it. .python-version (in the repo
root) names the exact Python and constraints.txt the exact version of every library installed from
PyPI, so every PC installs the same software and a release ships what the tests checked.
packaging/build.ps1 runs this before building, and tests/test_build_pins.py runs it with the suite.

Run with the suite's Python:  .venv\\Scripts\\python.exe packaging\\check_build_pins.py
It prints each difference and exits 1, or exits 0 when everything matches.
"""

from __future__ import annotations

import importlib.metadata as metadata
import platform
import sys
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

REPO = Path(__file__).resolve().parents[1]
# Comes with each new environment, in the version that matches its Python.
UNPINNED = {"pip"}


def suite_names(repo: Path = REPO) -> set[str]:
    """The suite's own packages, installed from this folder rather than PyPI."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        from generate_notices import suite_projects
    finally:
        sys.path.pop(0)
    return set(suite_projects(repo))


def read_pins(path: Path) -> dict[str, str]:
    pins = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        requirement = Requirement(line)
        specifiers = list(requirement.specifier)
        if (
            len(specifiers) != 1 or specifiers[0].operator != "=="
            or requirement.marker or requirement.extras or requirement.url
        ):
            raise ValueError(f"{path.name}: pin one exact version per line, like name==1.2.3 ({line!r}).")
        pins[canonicalize_name(requirement.name)] = specifiers[0].version
    return pins


def installed_libraries(suite: set[str]) -> dict[str, str]:
    found = {}
    for distribution in metadata.distributions():
        name = distribution.metadata["Name"]
        if name and canonicalize_name(name) not in suite | UNPINNED:
            found.setdefault(canonicalize_name(name), distribution.version)
    return found


def compare(
    wanted_python: str, python: str, pins: dict[str, str], installed: dict[str, str], suite: set[str],
) -> list[str]:
    problems = []
    if python != wanted_python:
        problems.append(f"This PC runs Python {python}; .python-version pins {wanted_python}.")
    for name in sorted(pins.keys() & suite):
        problems.append(f"{name} is part of the suite; remove its pin from constraints.txt.")
    for name in sorted(pins.keys() - suite):
        if name not in installed:
            problems.append(f"{name} {pins[name]} is pinned but not installed.")
        elif installed[name] != pins[name]:
            problems.append(f"{name} {installed[name]} is installed; constraints.txt pins {pins[name]}.")
    for name in sorted(installed.keys() - pins.keys()):
        problems.append(f"{name} {installed[name]} is installed but not pinned in constraints.txt.")
    return problems


def problems(repo: Path = REPO) -> list[str]:
    suite = suite_names(repo)
    wanted_python = (repo / ".python-version").read_text(encoding="utf-8").strip()
    return compare(
        wanted_python, platform.python_version(), read_pins(repo / "constraints.txt"),
        installed_libraries(suite), suite,
    )


def main() -> int:
    found = problems()
    if not found:
        print(f"Python {platform.python_version()} and every library match the pins.")
        return 0
    print("This PC does not match the pinned Python and libraries:")
    for problem in found:
        print(f"  - {problem}")
    print(
        "To match them: install the Python in .python-version from python.org and rebuild .venv as in the\n"
        "root README's Getting started, or for libraries only run\n"
        "  .\\.venv\\Scripts\\python.exe -m pip install -r constraints.txt\n"
        "and uninstall anything not pinned. If you upgraded on purpose, update constraints.txt instead."
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
