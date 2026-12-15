"""Part retirement, new-work warnings and conservative permanent-deletion checks."""

from __future__ import annotations

import tkinter as tk
from tkinter import messagebox

from .deletion import deletion_check, delete_unused, document_folder, references
from .part_model import PartBuild
from .persistence import PartBuildStore


def confirm_part_use(parent: tk.Misc, build: PartBuild, store=PartBuildStore) -> bool:
    """Recheck status even if a part was staged before another user retired it."""
    current = store.load(build.entity_id)
    if current is None:
        raise ValueError("The selected part build no longer exists. Choose another part.")
    approvals = getattr(parent, "_obsolete_part_approvals", set())
    for current, _quantity in current.component_requirements(store.load):
        key = (current.entity_id, current.status_changed_at)
        if not current.is_obsolete or key in approvals:
            continue
        if not messagebox.askyesno(
            "Obsolete Part",
            f"{current.part_number} Rev {current.revision or '-'} is OBSOLETE.\n\n"
            f"{current.status_reason or 'No reason recorded.'}\n\n"
            "Use this obsolete part for new work anyway? It will remain obsolete.",
            parent=parent,
        ):
            return False
        approvals.add(key)
    parent._obsolete_part_approvals = approvals
    return True

def confirm_part_id(parent: tk.Misc, entity_id: str, store=PartBuildStore) -> bool:
    build = store.load(entity_id)
    if build is None:
        raise ValueError("The linked part build no longer exists. Choose another part.")
    return confirm_part_use(parent, build, store)


def confirm_part_identity(
    parent: tk.Misc, customer: str, part_number: str, revision: str, store=PartBuildStore,
) -> bool:
    identity = tuple(value.strip().casefold() for value in (customer, part_number, revision))
    for record in store.list_summaries():
        if (
            tuple(record[key].strip().casefold() for key in ("customer", "part_number", "revision")) == identity
            and record["status"] == "Obsolete"
            and not confirm_part_id(parent, record["id"], store)
        ):
            return False
    return True
