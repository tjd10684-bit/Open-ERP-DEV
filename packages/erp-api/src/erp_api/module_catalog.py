"""Open ERP's modules as plain data: permission key, sidebar label and sidebar group.

No screen code lives here, so the server, the permission rules and every client share one list.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ModuleInfo:
    module_id: str
    label: str
    # Sidebar section this module belongs to; one of ``GROUPS``.
    group: str


# Sidebar section headers, in display order.
GROUPS: list[str] = [
    "Job Pipeline",
    "Planning & Reports",
    "Business Operations",
    "Quality & Tooling",
]

# Grouped and ordered for sidebar display: within a group, modules appear in this order.
MODULES: list[ModuleInfo] = [
    # --- Job Pipeline: the steps that touch every job, in process order ---
    ModuleInfo("part_builder", "Part Builder", "Job Pipeline"),
    ModuleInfo("quote_builder", "Quote Builder", "Job Pipeline"),
    ModuleInfo("po_builder", "PO Builder", "Job Pipeline"),
    ModuleInfo("job_traveler", "Job Builder", "Job Pipeline"),
    ModuleInfo("inspection_front_end", "Quality Builder", "Job Pipeline"),
    ModuleInfo("invoicing", "Invoice Builder", "Job Pipeline"),
    # --- Planning & Reports: interactive views over jobs already in the pipeline ---
    ModuleInfo("master_schedule", "Master Schedule", "Planning & Reports"),
    ModuleInfo("crystal_ball", "Crystal Ball", "Planning & Reports"),
    ModuleInfo("material_planner", "Material Planner", "Planning & Reports"),
    # --- Business Operations: shared reference data and money, cutting across every job ---
    ModuleInfo("employee_registry", "Employee Registry", "Business Operations"),
    ModuleInfo("time_tracker", "Time Tracker", "Business Operations"),
    ModuleInfo("customer_registry", "Contact Registry", "Business Operations"),
    ModuleInfo("sales", "Sales", "Business Operations"),
    ModuleInfo("expense_tracker", "Expense Tracker", "Business Operations"),
    ModuleInfo("finance", "Finance", "Business Operations"),
    # --- Quality & Tooling: standalone compliance/reference systems ---
    ModuleInfo("metrology_library", "Metrology Library", "Quality & Tooling"),
    ModuleInfo("material_certificates", "Material Library", "Quality & Tooling"),
    ModuleInfo("tooling_library", "Tooling Library", "Quality & Tooling"),
]
