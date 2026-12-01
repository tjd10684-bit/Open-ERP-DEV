"""Builds a Job + Job Traveler snapshot from a Part Build's current operation list."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from part_builder.operation_rates import OperationRates
from part_builder.part_model import PartBuild, component_quantity

from .job_model import Job, JobTree, JobTraveler, PurchasedComponentRequirement, TravelerOperationStep


def validate_due_date(text: str) -> str:
    due_date = text.strip()
    if not due_date:
        raise ValueError("Enter or choose a Due Date.")
    try:
        datetime.strptime(due_date, "%Y-%m-%d")
    except ValueError as error:
        raise ValueError("Due Date must use YYYY-MM-DD format.") from error
    return due_date


def build_job_and_traveler(
    part_build: PartBuild,
    quantity: int,
    due_date: str,
    customer: str,
    po_number: str = "",
    purchase_order_id: str = "",
    purchase_order_line_item_id: str = "",
) -> tuple[Job, JobTraveler]:
    """Freeze a Job + Job Traveler from ``part_build``'s current operation list.

    Charge-only lines are pricing detail (no shop-floor relevance) and are skipped; costed
    operations and note-only production instructions are both carried onto the traveler.
    """
    _shop_rate, operations = OperationRates().load()
    value_add_by_name = {operation.name: operation.value_add for operation in operations}
    job = Job(
        purchase_order_id=purchase_order_id,
        purchase_order_line_item_id=purchase_order_line_item_id,
        part_build_id=part_build.entity_id,
        part_number=part_build.part_number,
        revision=part_build.revision,
        quantity=quantity,
        due_date=due_date,
        customer=customer,
        po_number=po_number,
    )
    traveler = JobTraveler(
        job_id=job.entity_id,
        part_number=part_build.part_number,
        revision=part_build.revision,
        quantity=quantity,
        due_date=due_date,
        customer=customer,
        po_number=po_number,
    )
    for line in part_build.operation_lines:
        if line.step_kind == "charge" or line.is_sub_component:
            continue
        traveler.operation_steps.append(
            TravelerOperationStep(
                op_type=line.op_type,
                description=line.description,
                value_add=bool(line.op_type.strip()) and value_add_by_name.get(line.op_type, False),
                step_kind=line.step_kind,
            )
        )
    return job, traveler


def build_job_tree(
    part_build: PartBuild,
    quantity: int,
    due_date: str,
    customer: str,
    po_number: str = "",
    purchase_order_id: str = "",
    purchase_order_line_item_id: str = "",
    *,
    due_date_overrides: dict[tuple[str, ...], str] | None = None,
    received_overrides: dict[tuple[str, ...], bool] | None = None,
    days_before_parent: int = 5,
) -> JobTree:
    """Build a manufacturing-job tree, with purchased needs owned by their consuming job."""
    overrides = due_date_overrides or {}
    receipts = received_overrides or {}

    def visit(
        build: PartBuild, job_quantity: int, job_due_date: str, parent_job_id: str,
        quantity_per_parent: int, path: tuple[str, ...], ancestors: tuple[str, ...],
        po_line_id: str = "",
    ) -> JobTree:
        if build.entity_id in ancestors:
            raise ValueError("Circular Sub Component link while building production jobs.")
        job, traveler = build_job_and_traveler(
            build, job_quantity, validate_due_date(job_due_date), customer, po_number,
            purchase_order_id, po_line_id,
        )
        job.parent_job_id = parent_job_id
        job.quantity_per_parent = quantity_per_parent
        job.due_date_override = path in overrides
        node = JobTree(job, traveler, component_path=path)

        children_by_build: dict[str, tuple[PartBuild, int]] = {}
        for expense in build.expense_lines:
            if not expense.is_sub_component:
                continue
            component = expense.load_component()
            units = component_quantity(expense.component_quantity)
            existing = children_by_build.get(component.entity_id)
            children_by_build[component.entity_id] = (
                component, units + (existing[1] if existing else 0),
            )
        for component_id, (component, units_per_parent) in children_by_build.items():
            child_path = (*path, component_id)
            default_date = (
                date.fromisoformat(node.job.due_date) - timedelta(days=days_before_parent)
            ).isoformat()
            child_due_date = validate_due_date(overrides.get(child_path, default_date))
            node.children.append(visit(
                component, job_quantity * units_per_parent, child_due_date, node.job.entity_id,
                units_per_parent, child_path, (*ancestors, build.entity_id),
            ))
        for expense in build.expense_lines:
            if not expense.is_purchased_component or expense.assembly_quantity <= 0:
                continue
            node.purchased_requirements.append(PurchasedComponentRequirement(
                parent_job_id=node.job.entity_id,
                source_expense_id=expense.entity_id,
                name=expense.name,
                quantity_per_parent=expense.assembly_quantity,
                required_quantity=job_quantity * expense.assembly_quantity,
                received=receipts.get((*path, expense.entity_id), False),
            ))
        return node

    return visit(
        part_build, quantity, due_date, "", 1, (), (), purchase_order_line_item_id,
    )
