import os
from pathlib import Path
import subprocess
import sys


def test_cold_standalone_gather_imports_no_invoicing_or_inspection(tmp_path):
    script = """
import importlib.abc
import sys

class BlockDomains(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in {"invoicing", "inspection_front_end"}:
            raise AssertionError(f"Unexpected domain import: {fullname}")

sys.meta_path.insert(0, BlockDomains())
from job_traveler.app import build_content
from job_traveler.document_gathering import collect_documents
from qms_common.document_gathering import DocumentPart, GatheredDocuments
assert not any(name.split(".")[0] in {"invoicing", "inspection_front_end"} for name in sys.modules)
"""
    environment = os.environ.copy()
    environment["APPDATA"] = str(tmp_path / "settings")
    result = subprocess.run(
        [sys.executable, "-c", script], env=environment, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_common_collectors_import_no_domain_packages():
    import ast
    from qms_common import document_gathering, inspection_documents, workbook_reader

    domains = {
        "invoicing", "inspection_front_end", "job_traveler", "quote_builder",
        "part_builder", "po_builder", "customer_registry",
    }
    for module in (document_gathering, inspection_documents, workbook_reader):
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert not {name.name.split(".")[0] for name in node.names} & domains
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] not in domains
