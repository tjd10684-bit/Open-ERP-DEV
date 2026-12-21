"""Write THIRD-PARTY-NOTICES.txt from the packages installed in the build environment.

Open ERP's installer bundles other people's software (Python, Tcl/Tk, PyMuPDF, ReportLab, Pillow and
more). Their licences ask that the notices travel with the program, so the build writes them into the
install folder next to LICENSE. The list is not typed by hand: it is every third-party distribution
in the Qt client's runtime dependency graph, with the licence text each one ships in its metadata.
A component with no licence text
is reported and the build fails, so a new dependency cannot be shipped without its notice.

Usage:  python packaging/generate_notices.py <output file>
"""

from __future__ import annotations

import importlib.metadata as metadata
import platform
import re
import sys
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

REPO = Path(__file__).resolve().parents[1]
RULE = "=" * 78
LICENSE_FILE = re.compile(r"(?i)^(licen[cs]e|copying|notice)")
# A real licence text is longer than a one-line statement like PyMuPDF's COPYING file.
MIN_LICENSE_CHARS = 200
# Components whose own metadata carries no full text, but whose licence (the AGPL-3.0) is Open ERP's own
# LICENSE file in the same folder.
FULL_TEXT_IN_LICENSE = {"pymupdf"}

# Words that go with a component's licence text. PyMuPDF is why Open ERP is AGPL.
NOTES = {
    "pymupdf": (
        "PyMuPDF is offered under the GNU Affero General Public License v3.0 or a commercial licence from\n"
        "Artifex. Open ERP uses it under the AGPL-3.0, which is why Open ERP is itself licensed\n"
        "AGPL-3.0-or-later. The full text of the AGPL-3.0 is the LICENSE file in this folder. The source\n"
        "code for Open ERP is offered with every release."
    ),
    "qtawesome": (
        "QtAwesome bundles icon fonts that keep their own licences: Material Design Icons and Remix Icon\n"
        "(Apache-2.0), Font Awesome and Elusive Icons (SIL Open Font License 1.1), Phosphor Icons (MIT) and\n"
        "Codicons (CC-BY-4.0). Open ERP's Qt client draws its navigation icons from Material Design Icons."
    ),
}


def suite_projects(repo: Path = REPO) -> dict[str, Path]:
    """The suite's own distributions (canonical name -> pyproject.toml); they are not third-party."""
    projects = {}
    for pattern in ("libs/*/pyproject.toml", "packages/*/pyproject.toml"):
        for path in sorted(repo.glob(pattern)):
            projects[canonicalize_name(tomllib.loads(path.read_text(encoding="utf-8"))["project"]["name"])] = path
    return projects


def bundled_distributions(
    repo: Path = REPO, *, root_projects: tuple[str, ...] = ("open-erp-qt",),
) -> dict[str, metadata.Distribution]:
    """Every runtime distribution, including dependencies of explicitly requested extras."""
    suite = suite_projects(repo)
    queue = [(project, {""}) for project in root_projects]
    found: dict[str, metadata.Distribution] = {}
    expanded: dict[str, set[str]] = {}
    while queue:
        dependency, contexts = queue.pop()
        requirement = Requirement(dependency)
        name = canonicalize_name(requirement.name)
        if requirement.marker is not None and not any(
            requirement.marker.evaluate({"extra": extra}) for extra in contexts
        ):
            continue
        new_contexts = ({""} | requirement.extras) - expanded.get(name, set())
        if not new_contexts:
            continue
        expanded.setdefault(name, set()).update(new_contexts)
        if name in suite:
            project = tomllib.loads(suite[name].read_text(encoding="utf-8"))["project"]
            if "" in new_contexts:
                queue += [(child, {""}) for child in project.get("dependencies", [])]
            for extra in new_contexts - {""}:
                queue += [(child, {""}) for child in project.get("optional-dependencies", {}).get(extra, [])]
            continue
        if name not in found:
            found[name] = metadata.distribution(name)
        queue += [(child, new_contexts) for child in found[name].requires or []]
    return found


def license_files(distribution: metadata.Distribution) -> list[tuple[str, str]]:
    """(file name, text) for every licence file in the distribution's .dist-info folder."""
    texts = []
    for file in sorted(distribution.files or [], key=str):
        if file.parts and file.parts[0].endswith(".dist-info") and LICENSE_FILE.match(file.name):
            text = Path(distribution.locate_file(file)).read_text(encoding="utf-8", errors="replace")
            texts.append((file.name, text.replace("\r\n", "\n").strip("\n")))
    return texts


def license_summary(meta) -> str:
    expression = meta.get("License-Expression")
    if expression:
        return expression
    text = (meta.get("License") or "").strip()
    first = text.splitlines()[0] if text else ""
    if first and len(first) <= 120:
        return first
    classifiers = [c.split("::")[-1].strip() for c in meta.get_all("Classifier") or [] if c.startswith("License ::")]
    return "; ".join(classifiers) or first[:120] or "(not stated)"


def home_page(meta) -> str:
    url = meta.get("Home-page")
    if url:
        return url
    for entry in meta.get_all("Project-URL") or []:
        return entry.split(",", 1)[-1].strip()
    return ""


def section(title: str, license_name: str, url: str, note: str, texts: list[tuple[str, str]]) -> str:
    lines = [RULE, title, f"License: {license_name}"]
    if url:
        lines.append(f"Home page: {url}")
    if note:
        lines += ["", note]
    for name, text in texts:
        lines += ["", f"--- {name} ---", "", text]
    return "\n".join(lines)


def python_sections(problems: list[str]) -> list[str]:
    """Python itself, Tcl/Tk, the PyInstaller bootloader and the Microsoft C++ runtime."""
    sections = []
    base = Path(sys.base_prefix)
    python_license = base / "LICENSE.txt"
    if python_license.is_file():
        text = python_license.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n").strip("\n")
        sections.append(section(f"Python {platform.python_version()}", "Python Software Foundation License",
                                "https://www.python.org/", "", [("LICENSE.txt", text)]))
    else:
        problems.append("Python: LICENSE.txt was not found in the Python installation.")
    tk_license = next(iter(sorted(base.rglob("license.terms"))), None)
    if tk_license is not None:
        text = tk_license.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n").strip("\n")
        sections.append(section("Tcl/Tk (used by legacy Open ERP components)",
                                "Tcl/Tk License (BSD-style)", "https://www.tcl-lang.org/", "",
                                [("license.terms", text)]))
    else:
        problems.append("Tcl/Tk: license.terms was not found in the Python installation.")
    try:
        pyinstaller = metadata.distribution("pyinstaller")
    except metadata.PackageNotFoundError:
        problems.append("PyInstaller: not installed, so its bootloader licence could not be included.")
    else:
        texts = license_files(pyinstaller)
        if texts:
            sections.append(section(
                f"PyInstaller {pyinstaller.version} (the bootloader inside OpenERP.exe)",
                "GPL-2.0-or-later with a special exception for programs built with PyInstaller",
                "https://pyinstaller.org/",
                "The bootloader is GPL-2.0-or-later with a special exception that lets it be used in any "
                "program,\nwhatever that program's licence. See the text below.", texts))
        else:
            problems.append("PyInstaller: no licence text was found.")
    sections.append(section(
        "Microsoft Visual C++ Runtime (VCRUNTIME140.dll, VCRUNTIME140_1.dll, MSVCP140.dll)",
        "Microsoft redistribution terms", "https://visualstudio.microsoft.com/",
        "These runtime libraries are redistributed unmodified under the redistribution terms Microsoft "
        "publishes for\nthe Visual C++ Redistributable.", []))
    return sections


def build_notices(repo: Path = REPO) -> tuple[str, list[str]]:
    """The full notices text and a list of problems (empty when every component has its licence text)."""
    problems: list[str] = []
    sections = python_sections(problems)
    for name, distribution in sorted(bundled_distributions(repo).items()):
        meta = distribution.metadata
        texts = license_files(distribution)
        if not texts:
            problems.append(f"{meta['Name']} {distribution.version}: no licence text was found in its metadata.")
        elif sum(len(text) for _, text in texts) < MIN_LICENSE_CHARS and name not in FULL_TEXT_IN_LICENSE:
            problems.append(f"{meta['Name']} {distribution.version}: its licence text is only a short statement, "
                            "not the licence. Add the text.")
        sections.append(section(f"{meta['Name']} {distribution.version}", license_summary(meta), home_page(meta),
                                NOTES.get(name, ""), texts))
    header = "\n".join([
        "THIRD-PARTY NOTICES FOR OPEN ERP",
        "",
        "Open ERP is Copyright (C) 2026 TD Manufacturing and is licensed under the GNU Affero General Public",
        "License, version 3 or (at your option) any later version. See the LICENSE file in this folder.",
        "",
        "Open ERP includes the following software written by others. Each component remains under its own",
        "licence, reproduced below. This file was generated from the build environment by",
        "packaging/generate_notices.py.",
        "",
    ])
    return header + "\n" + "\n\n".join(sections) + "\n", problems


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 1:
        print(__doc__)
        return 2
    text, problems = build_notices()
    output = Path(arguments[0])
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(text, encoding="utf-8", newline="\n")
    print(f"Wrote {output} ({len(text):,} characters).")
    for problem in problems:
        print(f"PROBLEM: {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
