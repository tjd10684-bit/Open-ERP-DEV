"""The generator behind THIRD-PARTY-NOTICES.txt (packaging/generate_notices.py)."""

import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def generator():
    spec = importlib.util.spec_from_file_location("generate_notices", REPO / "packaging" / "generate_notices.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_bundled_component_has_a_notice_with_its_licence_text(generator):
    text, problems = generator.build_notices()
    assert problems == []
    for component in ("Python ", "Tcl/Tk", "PyInstaller", "Microsoft Visual C++ Runtime", "PyMuPDF", "pillow",
                      "reportlab", "openpyxl", "python-docx", "lxml", "tkinterdnd2", "et_xmlfile",
                      "typing_extensions", "charset-normalizer", "psycopg", "psycopg-binary", "keyring"):
        assert component in text
    # PyMuPDF ships no licence text of its own; its entry points at Open ERP's AGPL LICENSE file.
    assert "The full text of the AGPL-3.0 is the LICENSE file in this folder" in text
    assert "which is why Open ERP is itself licensed" in text
    assert "Copyright (C) 2026 TD Manufacturing" in text
    assert "\r" not in text and text.endswith("\n")


def test_a_component_with_only_a_one_line_licence_statement_is_rejected(generator, monkeypatch):
    real = generator.license_files
    monkeypatch.setattr(generator, "license_files", lambda d: [("COPYING", "MIT")] if d.metadata["Name"] == "openpyxl"
                        else real(d))
    problems = generator.build_notices()[1]
    assert any(problem.startswith("openpyxl") and "short statement" in problem for problem in problems)
    assert not any(problem.startswith("PyMuPDF") for problem in problems)  # allowed: the AGPL is LICENSE


def test_only_third_party_software_is_listed_not_the_suites_own_packages(generator):
    suite = generator.suite_projects()
    assert {"qms-common", "master-front-end", "open-erp-api", "open-erp-qt"} <= set(suite)
    bundled = generator.bundled_distributions()
    assert not set(bundled) & set(suite)
    assert not {"pytest", "pyinstaller", "zxing-cpp"} & set(bundled)  # test and build tools are not shipped


def test_notices_are_the_same_every_time(generator):
    assert generator.build_notices()[0] == generator.build_notices()[0]


def test_transitive_extras_are_included_even_after_a_plain_dependency_was_visited(generator, monkeypatch, tmp_path):
    from types import SimpleNamespace

    manifest = tmp_path / "pyproject.toml"
    manifest.write_text('[project]\nname="suite"\ndependencies=["app", "driver", "internal[feature]"]\n',
                        encoding="utf-8")
    internal = tmp_path / "internal.toml"
    internal.write_text('[project]\nname="internal"\ndependencies=["core"]\n'
                        '[project.optional-dependencies]\nfeature=["addon"]\n', encoding="utf-8")
    dependencies = {
        "app": ["driver[binary]"],
        "driver": ["core", 'driver-binary; extra == "binary"', 'docs-only; extra == "docs"'],
        "core": [],
        "driver-binary": ["core", 'unsupported; python_version < "3"'],
        "addon": [],
    }
    unused = tmp_path / "unused.toml"
    unused.write_text('[project]\nname="unused"\ndependencies=["not-bundled"]\n', encoding="utf-8")
    monkeypatch.setattr(generator, "suite_projects",
                        lambda repo: {"suite": manifest, "internal": internal, "unused": unused})
    monkeypatch.setattr(generator.metadata, "distribution",
                        lambda name: SimpleNamespace(requires=dependencies[name]))
    assert set(generator.bundled_distributions(tmp_path, root_projects=("suite",))) == {
        "app", "driver", "core", "driver-binary", "addon",
    }


def test_a_component_without_licence_text_is_reported_so_the_build_fails(generator, monkeypatch, tmp_path):
    monkeypatch.setattr(generator, "license_files", lambda distribution: [])
    text, problems = generator.build_notices()
    assert any("no licence text" in problem for problem in problems)
    assert any(problem.startswith("PyMuPDF") for problem in problems)
    output = tmp_path / "notices.txt"
    assert generator.main([str(output)]) == 1
    assert output.is_file()  # still written, so the problems can be read in context
    assert generator.main([]) == 2
