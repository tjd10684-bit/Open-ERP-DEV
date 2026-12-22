"""Every name the source code uses must be defined, imported or built in.

A missing import only fails when its line runs: Qt's Mark Paid dialog crashed for a week because
``QDialogButtonBox`` was never imported, and no test opened that dialog. This static check finds
such names in every package without running them. Type labels are skipped: with postponed
annotations Python never evaluates them, so they cannot crash.
"""

import ast
import builtins
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_NAMES = {"__file__", "__name__", "__doc__", "__spec__", "__path__", "__package__", "__loader__"}


def source_files():
    for folder in ("packages", "libs"):
        yield from sorted((REPO_ROOT / folder).glob("*/src/**/*.py"))


def annotation_names(tree):
    labels = [node.returns for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
    labels += [node.annotation for node in ast.walk(tree) if isinstance(node, (ast.arg, ast.AnnAssign))]
    return {id(name) for label in labels if label is not None for name in ast.walk(label)}


def undefined_names(path, root=REPO_ROOT):
    tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    bound = set(dir(builtins)) | MODULE_NAMES
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names):
            return []  # A star import can define anything.
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            bound |= {(alias.asname or alias.name).split(".")[0] for alias in node.names}
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bound.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            bound |= set(node.names)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            bound.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            bound.add(node.rest)
    labels = annotation_names(tree)
    return list(dict.fromkeys(
        f"{path.relative_to(root).as_posix()}:{node.lineno}: {node.id}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
        and node.id not in bound and id(node) not in labels
    ))


def test_every_name_used_by_the_source_is_defined():
    files = list(source_files())
    assert len(files) > 300
    problems = [problem for path in files for problem in undefined_names(path)]
    assert not problems, "Names used but never imported or defined:\n" + "\n".join(problems)


def test_a_missing_import_is_reported_but_type_labels_are_not(tmp_path):
    module = tmp_path / "dialog.py"
    module.write_text(
        "from __future__ import annotations\n"
        "from PySide6.QtWidgets import QDialog\n\n"
        "def ask(parent: QWidget) -> Iterable[str]:\n"
        "    return QDialogButtonBox(QDialog(parent))\n",
        encoding="utf-8",
    )
    assert undefined_names(module, tmp_path) == ["dialog.py:5: QDialogButtonBox"]
