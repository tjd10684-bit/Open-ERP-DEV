"""Build a records-only example shop with fictional business data.

``build_example_database`` writes records only: no document root, attachments, logo, or
user settings are created or imported. Inspection plans/results are file-backed
workbooks, so ``build_example_inspection`` separately gives a configured example
database a document folder with an example plan, drawings and PO inspection.
The owner-approved collet/drill/reamer reference catalog is bundled as a snapshot;
building an example never reads the live database.
Run with ``python -m master_front_end.example_data <path>``.
"""

from __future__ import annotations

import argparse
import csv
from dataclasses import replace
import json
import tempfile
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from qms_common import database
from qms_common.machines import MachineStore
from qms_common.company_profile import CompanyProfile, save_company_profile
from customer_registry.customer_model import Contact, Customer
from customer_registry.persistence import CustomerStore
from part_builder.operation_rates import DEFAULT_OPERATIONS, OperationRate, OperationRates, default_work_center
from part_builder.part_model import ExpenseLine as PartExpense, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from quote_builder.quote_model import QuantityTier, Quote
from quote_builder.persistence import QuoteStore
from quote_builder.followup import FollowUpStore
from po_builder.po_model import PurchaseOrder
from po_builder.persistence import PurchaseOrderStore
from job_traveler.persistence import save_job_tree
from job_traveler.traveler_factory import build_job_tree
from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore
from material_certificates.persistence import Certificate, ensure_schema as certificate_schema
from material_planner.model import MaterialPlan
from material_planner.persistence import MaterialPlanStore, lines_from_purchase_order
from master_schedule.persistence import ScheduleStore
from master_schedule.board_model import BoardCard
from master_schedule.board_store import BoardStore
from master_schedule.capacity import CapacityStore, Machine
from crystal_ball.persistence import CrystalBallStore
from tooling_library.model import Component, SupplierPrice, ToolAssembly, ToolItem
from tooling_library.persistence import ToolingStore, write_item
from tooling_library.churn import ChurnProfile, WearLine
from tooling_library.churn_store import ChurnProfileStore
from inspection_tools import asset_tags, db as metrology_db
from inspection_tools.reference_data import DEFAULT_CATEGORIES, DEFAULT_MANUFACTURERS, seed_lists
from expense_tracker.expense_model import CreditAllocation, ExpenseLine, OWNER_FUNDS, Purchase
from expense_tracker.persistence import ExpenseStore
from employee_registry.persistence import Employee, EmployeeStore
from time_tracker.persistence import SessionStore, WorkSession
from finance.finance_model import Adjustment
from finance.persistence import ScenarioStore
from finance.reconciliation import ReconciliationStore, parse_interim_statement, parse_statement
from .example_dates import EXAMPLE_ANCHOR, EXAMPLE_MARKER, TIMELINE_VERSION
TOOLING_CATALOG_PATH = Path(__file__).resolve().parent / "assets" / "example-tooling-catalog.json"


def _reference_tooling() -> None:
    catalog = json.loads(TOOLING_CATALOG_PATH.read_text(encoding="utf-8"))
    if catalog["format_version"] != 1:
        raise ValueError("Unsupported bundled example tooling catalog version.")
    allowed = {"Collet", "Drill", "Reamer"}
    with database.open_connection() as connection:
        for row in catalog["items"]:
            if row["item_type"] not in allowed:
                raise ValueError("The example reference catalog contains an unexpected tooling category.")
            values = {key: value for key, value in row.items() if key != "suppliers"}
            item = ToolItem(**values, suppliers=[SupplierPrice(**s) for s in row["suppliers"]])
            write_item(connection, item)
        for row in catalog["series"]:
            if row["item_type"] not in allowed:
                raise ValueError("The example reference catalog contains an unexpected tooling series.")
            connection.execute("INSERT INTO tooling_series(item_type,name) VALUES (?,?) ON CONFLICT DO NOTHING",
                               (row["item_type"], row["name"]))


def _company() -> None:
    save_company_profile(CompanyProfile(
        name="Example Precision Machining", address="100 Example Works Lane\nSampleton, EX 00000",
        phone="202-555-0100", email="office@example.com",
    ))


def _contacts() -> list[Customer]:
    rows = (
        ("Acme Industrial", "ACI", True, "Avery Sample"),
        ("Northwind Robotics", "NWR", True, "Morgan Example"),
        ("Globex Aerospace", "GLX", True, "Riley Fiction"),
        ("Contoso Supply", "CTS", False, "Jordan Sample"),
        ("Fabrikam Metals", "FBM", False, "Taylor Example"),
        ("Initech Tooling", "INT", False, "Casey Fiction"),
    )
    records = []
    for i, (name, code, customer, contact) in enumerate(rows, 1):
        record = Customer(
            name=name, customer_code=code, is_customer=customer, is_supplier=not customer,
            street_address=f"{100 + i} Fictional Commerce Way", city="Sampleton", state="EX",
            zip_code="00000", phone=f"202-555-01{i:02d}", email=f"{code.lower()}@example.com",
            default_terms=("NET45", "NET30", "NET60")[min(i - 1, 2)], contacts=[Contact(
                name=contact, title="Buyer" if customer else "Sales Coordinator",
                role="Purchasing" if customer else "Sales", is_primary=True,
                invoice_attn=customer, email=f"contact.{code.lower()}@example.com",
                phone=f"202-555-04{i:02d}",
            )],
        )
        if customer:
            record.contacts.append(Contact(
                name=f"{contact.split()[0]} Engineering", title="Design Engineer", role="Engineering",
                email=f"engineering.{code.lower()}@example.com", phone=f"202-555-05{i:02d}",
            ))
        CustomerStore.save(record)
        records.append(record)
    return records


def _parts(customers: list[Customer], rates: OperationRates) -> list[PartBuild]:
    rows = (
        (0, "EX-100", "A", "Actuator spacer - previous revision", "6061 aluminum round", 1.0, 8),
        (0, "EX-100", "B", "Actuator spacer", "6061 aluminum round", 1.25, 9),
        (1, "EX-200", "A", "Robot mounting boss", "303 stainless round", 2.0, 16),
        (2, "EX-300", "C", "Instrument adapter", "7075 aluminum round", 1.5, 12),
    )
    builds = []
    for customer, number, revision, description, material, cut, minutes in rows:
        build = PartBuild(
            customer=customers[customer].name, part_number=number, revision=revision,
            description=description, operation_lines=[
                OperationLine(op_type="Purchase Stock", description=material),
                OperationLine(description="Fabrikam Metals - 6 foot bar"),
                OperationLine(op_type="Saw Cut", description=f"Cut blanks to {cut} inches", total_minutes=1.5),
                OperationLine(op_type="Turn", description="Face, bore and finish diameter", total_minutes=minutes),
                OperationLine(op_type="Mill", description="Drill mounting pattern and deburr", total_minutes=4),
                OperationLine(description="Inspect critical bores and protect finished surfaces"),
            ], expense_lines=[
                PartExpense(name=material, stock_kind="bar", bar_length_ft=6, cut_length_in=cut,
                            parts_per_container=int(72 / cut), cost_per_container=144),
                PartExpense(name="Protective packaging", cost=0.75),
            ],
        )
        build.expense_lines[0].linked_operation_id = build.operation_lines[0].entity_id
        if number == "EX-200":
            build.operation_lines.insert(5, OperationLine(
                op_type="Turn", description="Return to lathe: finish bore after milling",
                total_minutes=3, work_center="Lathe",
            ))
            component = OperationLine(op_type="Purchase Component", description="Protective bore plugs")
            build.operation_lines.append(component)
            build.expense_lines.append(PartExpense(
                name="Bore plugs", package_quantity=100, assembly_quantity=2,
                cost_per_package=25, linked_operation_id=component.entity_id,
            ))
        if number == "EX-300":
            build.operation_lines.extend([
                OperationLine(description="Special protective handling charge", line_charge=1.25),
                OperationLine(op_type="Finish - Anodize", description="Clear anodize; mask threaded holes"),
            ])
        build.operation_lines.append(OperationLine(
            op_type="Inspect", description="Final dimensional inspection and record review", total_minutes=2,
        ))
        build.sync_non_value_add_expenses(rates)
        PartBuildStore.save(build)
        builds.append(build)
    plate = PartBuild(
        customer=customers[2].name, part_number="EX-400", revision="A",
        description="Fixture plate - plate yield and purchased hardware",
        operation_lines=[
            OperationLine(op_type="Purchase Stock", description="6061 aluminum plate"),
            OperationLine(description="Fabrikam Metals - 24 x 36 x 0.5 inch plate"),
            OperationLine(op_type="Mill", description="Profile 4 x 6 blank, drill and countersink",
                          total_minutes=18, work_center="Mill"),
            OperationLine(op_type="Purchase Component", description="Install four threaded inserts"),
            OperationLine(op_type="Inspect", description="Inspect hole locations and flatness", total_minutes=3),
        ],
        expense_lines=[
            PartExpense(stock_kind="plate", part_dimension_x=4, part_dimension_y=6,
                        plate_dimension_x=24, plate_dimension_y=36, parts_per_container=36,
                        cost_per_container=432),
            PartExpense(package_quantity=100, assembly_quantity=4, cost_per_package=50),
            PartExpense(name="Protective packaging", cost=1.5),
        ],
    )
    plate.expense_lines[0].linked_operation_id = plate.operation_lines[0].entity_id
    plate.expense_lines[1].linked_operation_id = plate.operation_lines[3].entity_id
    plate.sync_non_value_add_expenses(rates)
    PartBuildStore.save(plate)
    builds.append(plate)
    PartBuildStore.set_status(builds[0].entity_id, "Obsolete", "Superseded by EX-100 revision B")
    return builds


def _quotes(builds: list[PartBuild], customers: list[Customer], rates: OperationRates,
            today: date, salesperson: Employee) -> list[Quote]:
    quotes = []
    quote_builds = [*builds[1:], builds[2], builds[3]]
    for i, build in enumerate(quote_builds, 1):
        customer = next(c for c in customers if c.name == build.customer)
        quote = Quote(
            customer=customer.name, customer_code=customer.customer_code,
            quote_number=f"EX-Q-{i:03d}", date_requested=(today - timedelta(days=80 - i)).isoformat(),
            requested_by=customer.contacts[0].name,
            salesperson_id=salesperson.entity_id, lead_time_weeks=3 + i,
            quantity_tiers=[QuantityTier(quantity=q, markup_percent=m) for q, m in ((25, 35), (50, 25), (100, 18))],
        )
        quote.stage_part_build(build, rates)
        for quantity in (25, 50, 100):
            quote.add_line_item(quantity)
        if build.part_number == "EX-300":
            quote.line_items[1].override_price(f"{quote.line_items[1].price_each + 2:.2f}")
        if i == 4:
            quote.line_items[0].override_price("0.00", "Minimum order quantity is 50 pieces.")
        QuoteStore.save(quote)
        quotes.append(quote)
    return quotes


def _follow_ups(quotes: list[Quote], today: date) -> None:
    """Sent quotes in different states, so Master Schedule's Quotes tab has something to show."""
    plan = ((0, 79, None, "Won"), (1, 20, -6, "Open"), (2, 12, 2, "Open"),
            (4, 55, None, "Lost"), (5, 40, None, "No response"))
    for index, sent_ago, reminder, status in plan:
        FollowUpStore.save(
            quotes[index].entity_id, sent_date=(today - timedelta(days=sent_ago)).isoformat(),
            follow_up_date="" if reminder is None else (today + timedelta(days=reminder)).isoformat(),
            status=status,
        )


def _orders(builds: list[PartBuild], quotes: list[Quote], today: date) -> list[PurchaseOrder]:
    orders = []
    for i, (build, due) in enumerate(zip(builds[1:], (-45, -35, 10)), 1):
        order = PurchaseOrder(
            po_number=f"EX-PO-{i:03d}", customer=build.customer,
            date_received=(today - timedelta(days=90)).isoformat(),
        )
        order.add_line_item(build.part_number, build.revision, 50,
                            (today + timedelta(days=due)).isoformat(), build.entity_id,
                            unit_price=quotes[i - 1].line_items[1].price_each)
        if i == 1:
            order.add_line_item(build.part_number, build.revision, 100,
                                (today + timedelta(days=21)).isoformat(), build.entity_id,
                                unit_price=quotes[0].line_items[2].price_each)
        PurchaseOrderStore.save(order)
        orders.append(order)
    build = builds[1]
    blanket = PurchaseOrder(
        po_number="EX-BL-001", customer=build.customer, order_type="Blanket",
        date_received=today.isoformat(),
    )
    blanket.add_line_item(build.part_number, build.revision, 300, (today + timedelta(days=64)).isoformat(),
                          build.entity_id, unit_price=quotes[0].line_items[2].price_each)
    PurchaseOrderStore.save(blanket)
    orders.append(blanket)
    for quantity, days in ((60, 7), (40, 28)):
        release = PurchaseOrder(
            po_number=blanket.po_number, customer=blanket.customer, order_type="Release",
            blanket_order_id=blanket.entity_id, date_received=today.isoformat(),
        )
        release.add_line_item(build.part_number, build.revision, quantity,
                             (today + timedelta(days=days)).isoformat(), build.entity_id,
                             unit_price=blanket.line_items[0].unit_price)
        PurchaseOrderStore.save(release)
        orders.append(release)
    plate = builds[-1]
    unpriced = PurchaseOrder(po_number="EX-PO-004", customer=plate.customer, date_received=today.isoformat())
    unpriced.add_line_item(plate.part_number, plate.revision, 37,
                          (today + timedelta(days=35)).isoformat(), plate.entity_id)
    PurchaseOrderStore.save(unpriced)
    orders.append(unpriced)
    return orders


def _travelers(orders: list[PurchaseOrder]) -> None:
    for order in orders:
        if order.order_type == "Blanket" or order.po_number == "EX-PO-004":
            continue
        for line in order.line_items:
            build = PartBuildStore.load(line.part_build_id)
            tree = build_job_tree(
                build, line.quantity, line.due_date, order.customer, order.po_number,
                order.entity_id, line.entity_id,
            )
            save_job_tree(tree)


def _invoices(orders: list[PurchaseOrder], quotes: list[Quote], today: date) -> None:
    for i, (order, quote, age, quantity) in enumerate(zip(orders, quotes, (60, 65, 5), (50, 50, 25)), 1):
        line = order.line_items[0]
        invoice = Invoice(
            invoice_number=f"EX-INV-{i:03d}", date=(today - timedelta(days=age)).isoformat(),
            purchase_order_id=order.entity_id, customer=order.customer,
            customer_po_number=order.po_number, terms="NET30",
        )
        price = next(item.price_each for item in quote.line_items if item.quantity == quantity)
        invoice.add_line_item(line.entity_id, line.part_number, line.revision, quantity, price,
                              quantity_shipped=quantity)
        InvoiceStore.save(invoice)
        if i == 1:
            InvoiceStore.record_payment([invoice.entity_id], (today - timedelta(days=35)).isoformat(),
                                        payment_method="Check")


def _certificates(today: date) -> Certificate:
    record = Certificate(cert_number="EX-CERT-001", supplier="Fabrikam Metals",
                         material="6061 aluminum round", heat_number="EX-HEAT-410",
                         notes="Fictional metadata only; no certificate document attached.")
    stamp = datetime.combine(today, time(), timezone.utc).isoformat()
    # register() requires a PDF; save_metadata() only updates existing rows. There is
    # no records-only creation API. Empty document fields are unique, so seed one.
    with database.open_connection() as connection:
        certificate_schema(connection)
        connection.execute(
            """INSERT INTO material_certificates
            (id, cert_number, supplier, material, heat_number, notes, file_path, sha256, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, '', '', ?, ?)""",
            (record.entity_id, record.cert_number, record.supplier, record.material,
             record.heat_number, record.notes, stamp, stamp),
        )
    return record


def _materials(orders: list[PurchaseOrder], certificate: Certificate) -> None:
    plan = MaterialPlan(name="Example production stock", notes="Fictional upcoming bar-stock requirements")
    for order in orders:
        if order.order_type != "Blanket" and order.po_number != "EX-PO-004":
            plan.lines.extend(lines_from_purchase_order(order.entity_id))
    for line in plan.lines:
        if line.part_number == "EX-100":
            line.material = certificate.material
            line.certificate_id = certificate.entity_id
        else:
            line.material = line.stock_description
    plan.bar_overrides = {certificate.material.casefold(): 144}
    MaterialPlanStore.save(plan)


def _board_progress(line_id: str, completed: int | None = 0, delivered: bool = False) -> None:
    def card() -> BoardCard:
        return next(c for c in BoardStore.load(ScheduleStore.load_rows())[1] if c.row.line_id == line_id)

    current = card()
    source, steps, warning = BoardStore.proposal(current)
    if warning:
        raise ValueError(f"Example route cannot be reviewed: {warning}")
    steps = [replace(step, minutes_each=0) if step.station == "Material" else step for step in steps]
    BoardStore.review(current, source, steps)
    BoardStore.advance(card())
    if completed is None:
        current = card()
        BoardStore.advance(current, through=len(current.steps) - 1)
    elif completed:
        BoardStore.advance(card(), through=completed - 1)
    if delivered:
        BoardStore.relocate(card(), "Delivered")


def _schedule(orders: list[PurchaseOrder]) -> None:
    line = orders[0].line_items[1]
    ScheduleStore.set_comment(line.entity_id, "Fictional stock delivery expected next week")
    ScheduleStore.set_comment(orders[2].line_items[0].entity_id, "First 25 shipped; remaining pieces in machining")
    ScheduleStore.set_comment(orders[-1].line_items[0].entity_id,
                             "Price not agreed yet; no traveler. Build route is ready; review estimates if needed.")
    for machine in (
        Machine("Example saw", "Saw", 6),
        Machine("Example lathe 1", "Lathe", 8),
        Machine("Example lathe 2", "Lathe", 4, (0, 1, 2, 3)),
        Machine("Example VMC 1", "Mill", 8),
        Machine("Example inspection bench", "Inspection", 4),
        Machine("Example spare VMC (unavailable)", "Mill", 0),
    ):
        existing = MachineStore.find(machine.name)
        CapacityStore.save(replace(machine, entity_id=existing.entity_id) if existing else machine)

    # Keep the plate provisional; finished releases can wait for invoicing in Complete.
    for line_id, completed, delivered in (
        (orders[0].line_items[0].entity_id, None, True),
        (line.entity_id, 0, False),
        (orders[1].line_items[0].entity_id, None, True),
        (orders[2].line_items[0].entity_id, 2, False),
        (orders[4].line_items[0].entity_id, 1, False),
        (orders[5].line_items[0].entity_id, None, False),
    ):
        _board_progress(line_id, completed, delivered)
    PurchaseOrderStore.set_line_closed(orders[0].line_items[0].entity_id, True)


def _assemblies(
    spacer: PartBuild, customer: Customer, rates: OperationRates, today: date, salesperson: Employee,
) -> list[PartBuild]:
    sub_step = OperationLine(op_type="Sub Component", description="Fit two actuator spacers")
    hardware = OperationLine(op_type="Purchase Component", description="Retaining clips")
    carrier = PartBuild(
        customer=customer.name, part_number="EX-510", revision="A", description="Spacer carrier subassembly",
        operation_lines=[
            sub_step, hardware,
            OperationLine(op_type="Assemble", description="Fit spacers and retaining clips", total_minutes=6),
            OperationLine(op_type="Inspect", description="Check spacer alignment", total_minutes=2),
        ],
        expense_lines=[
            PartExpense(component_build_id=spacer.entity_id, component_quantity=2,
                        linked_operation_id=sub_step.entity_id),
            PartExpense(package_quantity=100, assembly_quantity=2, cost_per_package=18,
                        linked_operation_id=hardware.entity_id),
        ],
    )
    carrier.sync_non_value_add_expenses(rates)
    PartBuildStore.save(carrier)
    builds = [carrier]
    order = PurchaseOrder(po_number="EX-PO-005", customer=customer.name, date_received=today.isoformat())
    for index, policy in enumerate(("component_quantities", "assembly_quantity", "commodity")):
        carrier_step = OperationLine(op_type="Sub Component", description="Install spacer carrier")
        spacer_step = OperationLine(op_type="Sub Component", description="Fit two additional spacers")
        screws = OperationLine(op_type="Purchase Component", description="Mounting screws")
        build = PartBuild(
            customer=customer.name, part_number=f"EX-{500 + index}", revision="A",
            description=f"Actuator mounting assembly - {policy.replace('_', ' ')} pricing",
            assembly_pricing_policy=policy,
            operation_lines=[
                carrier_step, spacer_step, screws,
                OperationLine(op_type="Assemble", description="Assemble and torque mounting unit", total_minutes=10),
                OperationLine(op_type="Inspect", description="Final assembly fit check", total_minutes=3),
            ],
            expense_lines=[
                PartExpense(component_build_id=carrier.entity_id, component_quantity=1,
                            linked_operation_id=carrier_step.entity_id),
                PartExpense(component_build_id=spacer.entity_id, component_quantity=2,
                            linked_operation_id=spacer_step.entity_id),
                PartExpense(package_quantity=100, assembly_quantity=4, cost_per_package=25,
                            linked_operation_id=screws.entity_id),
            ],
        )
        build.sync_non_value_add_expenses(rates)
        PartBuildStore.save(build)
        builds.append(build)
        quote = Quote(
            customer=customer.name, customer_code=customer.customer_code, quote_number=f"EX-Q-{7 + index:03d}",
            date_requested=(today - timedelta(days=7)).isoformat(), requested_by=customer.contacts[0].name,
            salesperson_id=salesperson.entity_id, lead_time_weeks=6,
            quantity_tiers=[QuantityTier(quantity=q, markup_percent=m) for q, m in ((25, 35), (50, 25), (100, 18))],
        )
        quote.stage_part_build(build, rates)
        for quantity in (25, 50, 100):
            quote.add_line_item(quantity)
        QuoteStore.save(quote)
        order.add_line_item(
            build.part_number, build.revision, 25, (today + timedelta(days=45 + index * 7)).isoformat(),
            build.entity_id, unit_price=quote.line_items[0].price_each,
        )
    PurchaseOrderStore.save(order)
    for index, (build, line) in enumerate(zip(builds[1:], order.line_items)):
        tree = build_job_tree(
            build, line.quantity, line.due_date, order.customer, order.po_number, order.entity_id, line.entity_id,
            due_date_overrides={(spacer.entity_id,): (today + timedelta(days=30)).isoformat()} if index == 0 else {},
        )
        tree.purchased_requirements[0].received = index != 1
        tree.children[0].purchased_requirements[0].received = index != 0
        save_job_tree(tree)
        _board_progress(line.entity_id)
        _board_progress(tree.children[0].job.entity_id, 0 if index == 0 else None)
        _board_progress(tree.children[0].children[0].job.entity_id, 2 if index == 0 else None)
        _board_progress(tree.children[1].job.entity_id, None)
        ScheduleStore.set_comment(
            line.entity_id, "Nested assembly: expand By PO to see internal component jobs and readiness.",
        )
        ScheduleStore.set_comment(
            tree.children[1].job.entity_id,
            "Made separately from the same spacer used inside the carrier; internal, not billed.",
        )
    return builds


def _projections(builds: list[PartBuild], today: date) -> None:
    for i, build in enumerate(builds, 1):
        key = (build.customer, build.part_number, build.revision)
        CrystalBallStore.save_part_info(*key, treatment="Deburr and clean", notes="Fictional repeat-order forecast")
        CrystalBallStore.set_stock(*key, stock=i * 5, checked=today - timedelta(days=3))
        for years_ago, quantity in ((1, 180 + i * 20), (2, 120 + i * 20), (3, 100 + i * 15)):
            CrystalBallStore.set_history(*key, year=today.year - years_ago, quantity=quantity,
                                        revenue=quantity * 32.0)


def _tooling(today: date) -> ChurnProfile:
    rows = (
        ("Holder", "ER32 holders", "40 taper ER32 holder", None, "ER32", 98),
        ("Holder", "ER16 holders", "40 taper ER16 holder", None, "ER16", 85),
        ("Collet", "ER32 collets", "ER32 1/4 inch collet", 0.25, "ER32", 18),
        ("Collet", "ER16 collets", "ER16 1/8 inch collet", 0.125, "ER16", 16),
        ("Drill", "HSS jobber", "1/8 inch HSS drill", 0.125, "", 5),
        ("Drill", "HSS jobber", "1/4 inch HSS drill", 0.25, "", 9),
        ("End Mill", "Carbide three flute", "1/4 inch carbide end mill", 0.25, "", 28),
        ("End Mill", "Carbide three flute", "3/8 inch carbide end mill", 0.375, "", 38),
    )
    for kind, series in sorted({(row[0], row[1]) for row in rows}):
        ToolingStore.add_series(kind, series)
    items = []
    for i, (kind, series, description, diameter, system, price) in enumerate(rows, 1):
        item = ToolItem(
            item_type=kind, series=series, description=description, manufacturer="Initech Tooling",
            manufacturer_part=f"EX-T-{i:03d}", diameter_in=diameter, shank_in=diameter,
            collet_system=system, taper="40" if kind == "Holder" else "",
            flutes=3 if kind == "End Mill" else None,
            flute_length_in=0.75 if kind in ("Drill", "End Mill") else None,
            overall_length_in=2.5 if kind in ("Drill", "End Mill") else None,
            corner_radius_in=0.015 if kind == "End Mill" else None,
            grade="Carbide" if kind == "End Mill" else "HSS" if kind == "Drill" else "",
            gauge_length_in=2.5 if kind == "Holder" else None,
            notes="Fictional catalog entry; dimensions and supplier pricing are demonstration values.",
            suppliers=[SupplierPrice(supplier="Initech Tooling", supplier_part=f"EX-S-{i:03d}",
                                     price=price, price_date=today.isoformat(), is_preferred=True)],
        )
        if kind == "End Mill":
            item.suppliers.append(SupplierPrice(
                supplier="Contoso Supply", supplier_part=f"EX-PACK-{i:03d}", price=price * 9,
                pack_qty=10, price_date=today.isoformat(),
            ))
        ToolingStore.save_item(item)
        items.append(item)
    ToolingStore.save_assembly(ToolAssembly(
        name="Example quarter-inch milling tool", machine="Example VMC 1", tool_number=7,
        stick_out_in=1.1, components=[Component(item_id=items[index].entity_id, role=role)
                                    for index, role in ((0, "Holder"), (2, "Collet"), (6, "Cutter"))],
    ))
    # Usage % = each tool's Fusion minutes / the 16-minute program, as Calculate % would set it.
    profile = ChurnProfile(
        name="Example standard milling", op_type="Mill", fusion_total_minutes=16,
        notes="Fictional wear profile for the example mounting-pattern operation", lines=[
            WearLine(item_id=items[index].entity_id, description=items[index].description,
                     supplier="Initech Tooling", supplier_part=f"EX-S-{index + 1:03d}",
                     unit_cost=float(rows[index][5]), life_minutes=life, fusion_minutes=minutes,
                     usage_percent=minutes / 16 * 100)
            for index, life, minutes in ((6, 240, 9), (4, 90, 3))
        ],
    )
    ChurnProfileStore.save(profile)
    return profile


def _metrology(today: date) -> None:
    rows = (("Digital caliper", "Caliper", 6.0, 180),
            ("Outside micrometer", "OD Micrometer", 2.0, 90),
            ("Pin gauge set", "Pin Gauge / Gauge Pin Set", 0.5, -15),
            ("Thread plug gauge 1/4-20 UNC-2B", "Thread Gauge", 0.25, 200))
    with database.open_connection() as connection:
        metrology_db.initialize_schema(connection)
        asset_tags.ensure_schema(connection)
        asset_tags.set_prefix(connection, "EX")
        seed_lists(connection, dict(categories=list(DEFAULT_CATEGORIES), manufacturers=list(DEFAULT_MANUFACTURERS)))
        for i, (name, category, maximum, due) in enumerate(rows, 1):
            asset_tags.add_tool_with_new_tag(connection, {
                "name": name, "category": category, "manufacturer": "Contoso Supply",
                "model": f"EX-M-{i:03d}", "serial_number": f"EX-SN-{i:03d}",
                "asset_tag": None, "description": "Fictional inspection equipment",
                "calibration_interval_days": 365,
                "last_calibrated_on": today + timedelta(days=due - 365),
                "next_calibration_due_on": today + timedelta(days=due), "status": "serviceable",
                "range_min": 0.0, "range_max": maximum, "range_unit": "in",
            })


def _expenses(today: date) -> None:
    # Rename unused built-in supplier references through the public API rather than
    # Keep business purchases fictional; reference catalog suppliers are separate.
    names = ("Contoso Supply", "Fabrikam Metals", "Initech Tooling", "Example Utility Services")
    for row, name in zip(ExpenseStore.references("suppliers"), names):
        ExpenseStore.save_reference("suppliers", name, entity_id=row["id"])
    suppliers = {row["name"]: row["id"] for row in ExpenseStore.references("suppliers")}
    categories = {row["name"]: row["id"] for row in ExpenseStore.references("categories")}
    rows = (
        ("Fabrikam Metals", 20, "MATERIALS", "6061 round bars", 4, "144", "MATERIALS", "303 round bars", "210"),
        ("Initech Tooling", 12, "TOOLING", "Carbide end mills", 3, "28", "TOOLING", "ER32 collets", "36"),
        ("Contoso Supply", 8, "OFFICE", "Shipping labels", 2, "18", "OFFICE", "Shop stationery", "24"),
        ("Example Utility Services", 3, "RENTS", "Workshop rent", 1, "1800", "OFFICE", "Planning subscription", "75"),
    )
    for i, (supplier, age, cat, description, quantity, price, cat2, description2, price2) in enumerate(rows, 1):
        ExpenseStore.save(Purchase(
            supplier_id=suppliers[supplier], expense_date=(today - timedelta(days=age)).isoformat(),
            reference=f"EX-BILL-{i:03d}", notes="Fictional purchase; no receipt attached",
            lines=[ExpenseLine(category_id=categories[cat], description=description,
                               quantity=Decimal(quantity), price=Decimal(price)),
                   ExpenseLine(category_id=categories[cat2], description=description2,
                               pricing_mode="Flat Amount", quantity=None, price=Decimal(price2))],
            tax=Decimal("12.00") if i < 3 else None, shipping=Decimal("8.00") if i < 3 else None,
        ))
    # One-line bills the bank example pairs with payments in different ways. The last one
    # predates the example bank statement, to show a link to an expense outside its period.
    for number, (supplier, age, cat, description, price) in enumerate((
        ("Initech Tooling", 5, "TOOLING", "Replacement drill bits", "64.50"),
        ("Contoso Supply", 4, "OFFICE", "Safety glasses", "41.25"),
        ("Fabrikam Metals", 50, "MATERIALS", "Aluminum plate offcuts", "310.00"),
    ), 5):
        ExpenseStore.save(Purchase(
            supplier_id=suppliers[supplier], expense_date=(today - timedelta(days=age)).isoformat(),
            reference=f"EX-BILL-{number:03d}", notes="Fictional purchase; no receipt attached",
            lines=[ExpenseLine(category_id=categories[cat], description=description,
                               pricing_mode="Flat Amount", quantity=None, price=Decimal(price))],
        ))
    owner_paid = Purchase(
        supplier_id=suppliers["Contoso Supply"], expense_date=(today - timedelta(days=2)).isoformat(),
        reference="EX-BILL-008", paid_from=OWNER_FUNDS, notes="Fictional shop supplies paid personally by the owner",
        lines=[ExpenseLine(category_id=categories["OFFICE"], description="Shop first-aid supplies",
                           quantity=Decimal(1), price=Decimal("45"))],
    )
    ExpenseStore.save(owner_paid)
    purchase = Purchase(
        supplier_id=suppliers["Initech Tooling"], expense_date=(today - timedelta(days=6)).isoformat(),
        reference="EX-BILL-009", lines=[ExpenseLine(
            category_id=categories["TOOLING"], description="Replacement cutters", quantity=Decimal(2), price=Decimal("50"),
        )],
    )
    ExpenseStore.save(purchase)
    ExpenseStore.save(Purchase(
        supplier_id=purchase.supplier_id, expense_date=(today - timedelta(days=3)).isoformat(),
        reference="EX-CREDIT-001", kind="Supplier Credit", notes="Fictional returned cutter; partly applied",
        lines=[ExpenseLine(category_id=categories["TOOLING"], description="Returned cutter",
                           quantity=Decimal(1), price=Decimal("50"))],
        credit_allocations=[CreditAllocation(
            purchase.entity_id, Decimal("30"), "Applied to Purchase", (today - timedelta(days=1)).isoformat(),
        )],
    ))


def _bank(today: date) -> None:
    """A fictional checking account showing every state a bank entry can be in."""
    invoices = {row["invoice_number"]: InvoiceStore.load(row["id"]) for row in InvoiceStore.list_summaries()}
    bills = {purchase.reference: purchase for purchase in ExpenseStore.all_purchases()}

    def cents(value) -> Decimal:
        return Decimal(str(value)).quantize(Decimal("0.01"))

    def due(reference: str) -> Decimal:
        return bills[reference].total

    # (days ago, description, amount) in posting order; the pending row is added separately.
    activity = [
        (120, "DEPOSIT", Decimal("250.00")),
        (80, "OWNER CAPITAL TRANSFER", Decimal("3000.00")),
        (62, "LOAN PAYMENT", Decimal("-250.00")),
        (35, "CHECK DEPOSIT", cents(invoices["EX-INV-001"].total)),
        (30, "FABRIKAM METALS", -due("EX-BILL-007")),
        (20, "FABRIKAM METALS", -due("EX-BILL-001")),
        (10, "TRANSFER TO SAVINGS", Decimal("-1000.00")),
        (9, "ATM WITHDRAWAL", Decimal("-300.00")),
        (8, "INITECH AND CONTOSO BILLS", -(due("EX-BILL-002") + due("EX-BILL-003"))),
        (7, "ACCOUNT VERIFICATION", Decimal("0.12")),
        (6, "INTEREST PAID", Decimal("3.41")),
        (5, "SUPPLIER REFUND", Decimal("22.40")),
        (5, "INITECH TOOLING", -due("EX-BILL-005")),
        (4, "MONTHLY SERVICE FEE", Decimal("-15.00")),
        (4, "CONTOSO SUPPLY", -due("EX-BILL-006")),
        (3, "WORKSHOP RENT", -due("EX-BILL-004")),
        (1, "CHECK DEPOSIT", cents(invoices["EX-INV-002"].total)),
    ]
    opening = Decimal("3000.00")
    balance, rows, balances = opening, [], {}
    for index, (age, description, value) in enumerate(activity):
        balance += value
        balances[index] = balance
        rows.append([(today - timedelta(days=age)).isoformat(), description, f"{value:.2f}", f"{balance:.2f}"])
    prior_opening = opening + activity[0][2]
    prior_closing = balances[2]
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "Example Checking activity.csv"
        with path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow(["Transaction Date", "Transaction Description", "Amount", "Balance"])
            writer.writerow([f"PENDING - {today:%m/%d/%Y}", "EXAMPLE UTILITY SERVICES", "-62.10", "PENDING"])
            writer.writerows(reversed(rows))
        account = ReconciliationStore.add_account("Example Checking", "Checking")
        prior = ReconciliationStore.save_period(
            account, (today - timedelta(days=100)).isoformat(), (today - timedelta(days=46)).isoformat(),
            prior_opening, prior_closing, "Example earlier statement")
        current = ReconciliationStore.save_period(
            account, (today - timedelta(days=45)).isoformat(), today.isoformat(),
            prior_closing, balance, "Example current statement")
        ReconciliationStore.import_csv(account, parse_statement(path), path.name)

    def entry(period: str, description: str, age: int):
        day = (today - timedelta(days=age)).isoformat()
        return next(item for item in ReconciliationStore.report(period)["entries"]
                    if item["description"] == description and item["date"] == day)

    def link(description: str, age: int, *sources) -> None:
        item = entry(current, description, age)
        candidates = {found["id"]: found for found in ReconciliationStore.candidates(item["id"])}
        ReconciliationStore.match(item["id"], [
            (kind, identity, str(value), candidates[identity]["hash"]) for kind, identity, value in sources
        ], item["token"])

    def classify(period: str, description: str, age: int, classification: str, notes: str) -> None:
        item = entry(period, description, age)
        ReconciliationStore.classify(item["id"], classification, notes, "", item["token"])

    link("CHECK DEPOSIT", 35, ("Invoice", invoices["EX-INV-001"].entity_id, cents(invoices["EX-INV-001"].total)))
    link("FABRIKAM METALS", 30, ("Expense", bills["EX-BILL-007"].entity_id, due("EX-BILL-007")))
    link("FABRIKAM METALS", 20, ("Expense", bills["EX-BILL-001"].entity_id, due("EX-BILL-001")))
    link("INITECH AND CONTOSO BILLS", 8,
         ("Expense", bills["EX-BILL-002"].entity_id, due("EX-BILL-002")),
         ("Expense", bills["EX-BILL-003"].entity_id, due("EX-BILL-003")))
    link("CONTOSO SUPPLY", 4, ("Expense", bills["EX-BILL-006"].entity_id, due("EX-BILL-006")))
    # Only the rent line is matched; the planning subscription is left for the user to resolve.
    link("WORKSHOP RENT", 3, ("Expense", bills["EX-BILL-004"].entity_id, Decimal("1800.00")))
    # Editing a matched bill afterwards leaves its match flagged as changed.
    edited = bills["EX-BILL-006"]
    edited.notes = "Fictional purchase; corrected after it was matched to the bank"
    ExpenseStore.save(edited)

    classify(current, "TRANSFER TO SAVINGS", 10, "Transfer", "Moved to the example savings account")
    classify(current, "ATM WITHDRAWAL", 9, "Owner Draw", "Owner cash withdrawal")
    classify(current, "ACCOUNT VERIFICATION", 7, "Account Verification", "Bank test deposit when the account opened")
    classify(current, "INTEREST PAID", 6, "Other Income", "Monthly bank interest")
    classify(current, "SUPPLIER REFUND", 5, "Refund Pending Allocation", "Refund; credit memo not yet entered")
    classify(prior, "OWNER CAPITAL TRANSFER", 80, "Owner Contribution", "Owner invested money in the business")
    classify(prior, "LOAN PAYMENT", 62, "Loan Principal", "Principal on the example equipment loan")
    ReconciliationStore.review(prior, ReconciliationStore.report(prior)["hash"])
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "Example current activity.csv"
        with path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow(["Date", "Description", "Withdrawals", "Deposits", "Category"])
            writer.writerow([today.strftime("%m/%d/%Y"), "SHOP SUPPLIES", "-18.00", "", ""])
        interim_account = ReconciliationStore.add_account("Example CSV-only Checking", "Checking")
        interim = ReconciliationStore.save_period(
            interim_account, (today - timedelta(days=7)).isoformat(), today.isoformat(),
            "", "", "In-progress activity; statement balances not yet available", interim=True,
        )
        ReconciliationStore.import_csv(interim_account, parse_interim_statement(path), path.name, period_id=interim)


def _people(today: date) -> Employee:
    rows = (
        ("Alex Example", "EX-E-001", "Machinist", "Production", "Full-time", "28.50"),
        ("Jamie Sample", "EX-E-002", "Inspector", "Quality", "Part-time", "24.00"),
        ("Sam Demo", "EX-E-003", "Sales Engineer", "Sales / Engineering", "Full-time", "72000"),
        ("Terry Fiction", "EX-E-004", "Shop Assistant", "Production", "Temporary", "20.00"),
    )
    employees = []
    for i, (name, number, title, department, kind, pay) in enumerate(rows, 1):
        employee = Employee(
            name=name, employee_number=number, job_title=title, department=department,
            employment_type=kind, hire_date=(today - timedelta(days=400 * i)).isoformat(),
            cell_phone=f"202-555-02{i:02d}", email=f"{number.lower()}@example.com",
            mailing_address=f"{20 + i} Sample Street\nSampleton, EX 00000",
            emergency_contact_name="Pat Fiction", emergency_contact_relationship="Spouse",
            emergency_contact_phone=f"202-555-03{i:02d}", pay_rate=pay,
            work_phone="202-555-0100", work_cell_phone=f"202-555-06{i:02d}",
            work_email=f"work.{number.lower()}@example.com",
            pay_basis="Annual salary" if number == "EX-E-003" else "Hourly",
            active=number != "EX-E-004",
            end_date=(today - timedelta(days=30)).isoformat() if number == "EX-E-004" else "",
            notes="Fictional employee for the example database",
        )
        EmployeeStore.save(employee)
        employees.append(employee)
    for days_ago in range(10, -1, -1):
        day = today - timedelta(days=days_ago)
        # Always include today: the Time Tracker opens on today's date.
        if day.weekday() >= 5 and day != today:
            continue
        for start, end in (("07:00", "11:30"), ("12:00", "15:30")):
            SessionStore.save(WorkSession(employee_id=employees[0].entity_id, start=f"{day}T{start}",
                                          end=f"{day}T{end}", notes="Fictional shift"))
    last_month_end = today.replace(day=1) - timedelta(days=1)
    SessionStore.save(WorkSession(
        employee_id=employees[1].entity_id, start=f"{last_month_end}T22:00",
        end=f"{last_month_end + timedelta(days=1)}T02:00",
        notes="Fictional overnight inspection; splits across month boundary",
    ))
    return employees[2]


def _finance(today: date) -> None:
    scenario = ScenarioStore.load(ScenarioStore.list_summaries()[0]["id"])
    scenario.year, scenario.start_month = today.year, today.month
    amounts = {"Website": "25", "Email": "30", "Software": "150", "Rent": "1800",
               "Salary": "4500", "Employee": "24"}
    for budget in scenario.budgets:
        budget.amount = Decimal(amounts[budget.name])
        if budget.name == "Website":
            budget.basis, budget.amount = "Annual", Decimal("300")
        if budget.basis == "Hourly":
            budget.hours_per_week = Decimal("20")
    scenario.monthly_revenue = Decimal("12000")
    scenario.monthly_purchases = Decimal("900")
    scenario.adjustments = [Adjustment("Example fixture maintenance", today.month, "Expense", Decimal("350"))]
    ScenarioStore.save(scenario)


def build_example_database(path: str | Path, today: date | None = None) -> Path:
    """Create a new example database, restoring the previous selection even on failure.

    Existing paths are never overwritten. Apart from creating parent directories,
    only the new database is written. No real configuration is read.
    """
    today = today if today is not None else date.today()
    previous = database._database_path
    target = database.create_database_file(path)
    try:
        database.configure_database(target)
        _company()
        contacts = _contacts()
        salesperson = _people(today)
        rates = OperationRates()
        operations = [OperationRate(**row, work_center=default_work_center(str(row["name"])))
                      for row in DEFAULT_OPERATIONS]
        operations.append(OperationRate("Inspect", shop_rate_ratio=0.8, work_center="Inspection", routing_minutes=1))
        operations.append(OperationRate("Assemble", shop_rate_ratio=1.0, work_center="Inspection", routing_minutes=1))
        operations = [
            replace(op, is_service=True, min_charge=150, min_cost=1.5)
            if op.name == "Finish - Anodize" else op for op in operations
        ]
        rates.save(95.0, operations)
        builds = _parts(contacts, rates)
        wear_profile = _tooling(today)
        _reference_tooling()
        builds[2].tooling_churn = [ChurnProfile.from_dict(wear_profile.to_dict())]
        PartBuildStore.save(builds[2])
        quotes = _quotes(builds, contacts, rates, today, salesperson)
        _follow_ups(quotes, today)
        orders = _orders(builds, quotes, today)
        _travelers(orders)
        _invoices(orders, quotes, today)
        certificate = _certificates(today)
        _schedule(orders)
        _materials(orders, certificate)
        builds.extend(_assemblies(builds[1], contacts[0], rates, today, salesperson))
        _projections(builds, today)
        _metrology(today)
        _expenses(today)
        _bank(today)
        _finance(today)
        with database.open_connection() as connection:
            connection.executemany(
                "INSERT INTO suite_metadata(key,value) VALUES (?,?)",
                [(EXAMPLE_MARKER, TIMELINE_VERSION), (EXAMPLE_ANCHOR, today.isoformat())],
            )
    except Exception:
        target.unlink(missing_ok=True)
        raise
    finally:
        database.configure_database(previous)
    return target


# EX-200 rev A example inspection plan:
# (balloon, feature, type, nominal, +tol, -tol, units, inspection method, asset tag)
_PLAN = (
    (1, "Overall length", "direct", 2.0, 0.005, 0.005, "in", "Caliper", "EX-CAL-0001"),
    (2, "Finish diameter", "direct", 1.25, 0.0005, 0.0005, "in", "OD Micrometer", "EX-ODM-0002"),
    (3, "Through bore", "direct", 0.75, 0.002, 0.0, "in", "Caliper", "EX-CAL-0001"),
    (4, "Flange thickness (A = overall length, B = body length)", "indirect", 0.5, 0.005, 0.005, "in",
     "OD Micrometer", "EX-ODM-0002"),
    (5, "1/4-20 UNC-2B tapped holes (4x)", "gonogo", 0.0, 0.0, 0.0, "", "Thread Gauge", "EX-THD-0004"),
    (6, "Flange diameter", "direct", 50.0, 0.1, 0.1, "mm", "Caliper", "EX-CAL-0001"),
)
# One row per inspected part; (A, B) for the indirect balloon, True for a Go gauge.
_READINGS = (
    (2.001, 1.2502, 0.7508, (2.001, 1.503), True, 50.02),
    (1.999, 1.2498, 0.7505, (1.999, 1.497), True, 49.98),
    (2.002, 1.2501, 0.7512, (2.002, 1.500), True, 50.05),
    (2.000, 1.2507),  # Over the finish-diameter limit: the part fails and the rest are skipped.
    (2.001, 1.2499, 0.7509, (2.001, 1.502), True, 49.95),
)


def _drawing(path: Path, ballooned: bool) -> dict[int, tuple[float, float, float, float]]:
    """Draw a simple fictional EX-200 print; return each balloon's PDF box (top-left origin)."""
    from reportlab.lib.pagesizes import landscape, letter
    from reportlab.pdfgen import canvas

    width, height = landscape(letter)
    pdf = canvas.Canvas(str(path), pagesize=(width, height))
    pdf.setTitle("EX-200 rev A - fictional example drawing")
    scale, axis, left, flange, right = 140.0, 340.0, 210.0, 280.0, 490.0
    body, outer, bore = 1.25 / 2 * scale, 50 / 25.4 / 2 * scale, 0.75 / 2 * scale
    pdf.setLineWidth(1.6)
    pdf.rect(left, axis - outer, flange - left, 2 * outer)
    pdf.rect(flange, axis - body, right - flange, 2 * body)
    pdf.setLineWidth(0.6)
    pdf.setDash(6, 3)
    for y in (axis - bore, axis + bore):
        pdf.line(left, y, right, y)
    pdf.setDash([12, 3, 2, 3])
    pdf.line(left - 20, axis, right + 20, axis)
    pdf.setDash()

    def dimension(x1, y1, x2, y2, text, tx, ty):
        pdf.line(x1, y1, x2, y2)
        for x, y in ((x1, y1), (x2, y2)):
            pdf.circle(x, y, 1.5, fill=1)
        pdf.setFont("Helvetica", 10)
        pdf.drawString(tx, ty, text)
        return tx, ty, pdf.stringWidth(text, "Helvetica", 10)

    texts = {
        1: dimension(left, axis - outer - 35, right, axis - outer - 35, "2.000 \u00b1.005",
                     (left + right) / 2 - 30, axis - outer - 50),
        2: dimension(right + 45, axis - body, right + 45, axis + body, "\u00d81.2500 \u00b1.0005",
                     right + 52, axis - 4),
        3: dimension(right - 40, axis + bore, right + 25, axis + body + 55, "\u00d8.750 +.002/-.000 THRU",
                     right + 28, axis + body + 52),
        4: dimension(left, axis + outer + 25, flange, axis + outer + 25, ".500 \u00b1.005",
                     left + 5, axis + outer + 32),
        5: dimension(left + 30, axis + outer - 20, left - 30, axis + outer + 60, "1/4-20 UNC-2B (4X)",
                     left - 150, axis + outer + 58),
        6: dimension(left - 45, axis - outer, left - 45, axis + outer, "\u00d850.00 \u00b10.10 mm",
                     left - 150, axis - 4),
    }
    boxes = {}
    for number, (x, y, text_width) in texts.items():
        boxes[number] = (x - 2, height - y - 12, text_width + 4, 16)
        if ballooned:
            cx, cy = x + text_width + 16, y + 4
            pdf.setStrokeColorRGB(0.85, 0.1, 0.1)
            pdf.setFillColorRGB(0.85, 0.1, 0.1)
            pdf.circle(cx, cy, 10)
            pdf.setFont("Helvetica-Bold", 10)
            pdf.drawCentredString(cx, cy - 3.5, str(number))
            pdf.setStrokeColorRGB(0, 0, 0)
            pdf.setFillColorRGB(0, 0, 0)
    pdf.setLineWidth(1)
    pdf.rect(width - 300, 30, 270, 70)
    pdf.setFont("Helvetica-Bold", 12)
    pdf.drawString(width - 290, 80, "EX-200 REV A  ROBOT MOUNTING BOSS")
    pdf.setFont("Helvetica", 9)
    pdf.drawString(width - 290, 64, "Northwind Robotics  |  303 stainless  |  inches unless noted")
    pdf.drawString(width - 290, 48, "Fictional example drawing for the Open ERP guided tour")
    pdf.save()
    return boxes


def _within(nominal: float, plus: float, minus: float, value: float) -> bool:
    return round(nominal - minus, 6) <= round(value, 6) <= round(nominal + plus, 6)


def _mill_cert(path: Path, today: date) -> None:
    """A one-page fictional mill certificate for EX-CERT-001."""
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas

    pdf = canvas.Canvas(str(path), pagesize=letter)
    pdf.setTitle("EX-CERT-001 - fictional mill certificate")
    pdf.setFont("Helvetica-Bold", 16)
    pdf.drawString(72, 720, "Fabrikam Metals - Certificate of Conformance")
    pdf.setFont("Helvetica", 11)
    rows = (("Certificate", "EX-CERT-001"), ("Material", "6061-T6511 aluminum round bar, 1.5 in"),
            ("Heat / Lot", "EX-HEAT-410"), ("Specification", "ASTM B221 (example only)"),
            ("Chemistry", "Mg 1.0  Si 0.6  Cu 0.28  Cr 0.2  Fe 0.4  Al bal."),
            ("Tensile / Yield", "45 ksi / 40 ksi"), ("Date", (today - timedelta(days=45)).isoformat()))
    for row, (label, value) in enumerate(rows):
        pdf.drawString(72, 680 - row * 22, f"{label}:")
        pdf.drawString(200, 680 - row * 22, value)
    pdf.setFont("Helvetica-Oblique", 10)
    pdf.drawString(72, 480, "FICTIONAL EXAMPLE DOCUMENT - not a real certification.")
    pdf.save()


def build_example_inspection(folder: str | Path, today: date | None = None, *, registry=None) -> Path:
    """Give the configured example database a document folder holding the EX-200 rev A
    inspection plan (with a clean and a ballooned drawing), a part-way PO inspection and
    the PDF for example certificate EX-CERT-001.

    Run this after ``build_example_database`` with that database configured. ``registry``
    is the document-root registry to record the folder in. Pass an isolated one, or real
    settings are updated. Returns the PO inspection workbook.
    """
    from qms_common.document_store import (
        DRAWINGS_FOLDER, ensure_folder, file_sha256, material_certs_folder, setup_document_root, to_relative,
    )
    from part_builder.folders import ensure_part_build_folder
    from inspection_front_end.modules.excel_storage import (
        Batch, Characteristic, InspectionPlan, InspectionWorkbook, Measurement, Part,
        create_plan_workbook, create_workbook,
    )
    from inspection_front_end.modules.general_inspection import get_inspection_filename
    from inspection_front_end.modules.asset_traceability import asset_evidence
    from inspection_front_end.modules.characteristic_images import seed_stock_images

    today = today if today is not None else date.today()
    root = setup_document_root(folder, registry=registry)
    stock_images = seed_stock_images(root)
    image_names = {
        1: "Outside Measurement (OD-Length).png",
        3: "Inside Measurement (ID).png",
        6: "Outside Measurement (OD-Length).png",
    }
    certificate = ensure_folder(root, material_certs_folder(today)) / "EX-CERT-001 Fabrikam Metals.pdf"
    _mill_cert(certificate, today)
    with database.open_connection() as connection:
        connection.execute(
            "UPDATE material_certificates SET file_path=?, sha256=?, notes=? WHERE cert_number='EX-CERT-001'",
            (to_relative(root, certificate), file_sha256(certificate), "Fictional example certificate."),
        )
    build = PartBuildStore.load(PartBuildStore.find_id("Northwind Robotics", "EX-200", "A"))
    revision = ensure_part_build_folder(root, build)
    _drawing(revision / DRAWINGS_FOLDER / "EX-200 rev A drawing.pdf", ballooned=False)
    ballooned = revision / "EX-200 REV A BALLOONED.pdf"
    boxes = _drawing(ballooned, ballooned=True)
    plan = InspectionPlan(
        part_number=build.part_number, revision=build.revision, customer=build.customer,
        inspection_pdf=str(ballooned), units="in", plan_created=(today - timedelta(days=30)).isoformat(),
        plan_notes="Fictional example plan. Balloon 6 is called out in millimetres on the print.",
        characteristics=[
            Characteristic(
                balloon=number, description=feature, measurement_type=kind, nominal=nominal,
                plus_tolerance=plus, minus_tolerance=minus, units=units, inspection_method=method,
                pdf_page=1, pdf_x=boxes[number][0], pdf_y=boxes[number][1],
                pdf_width=boxes[number][2], pdf_height=boxes[number][3], asset_tag=tag,
                image=str(stock_images / "Caliper" / image_names[number]) if number in image_names else "",
            )
            for number, feature, kind, nominal, plus, minus, units, method, tag in _PLAN
        ],
    )
    create_plan_workbook(revision / get_inspection_filename(build.revision), plan)

    po, quantity, inspector = "EX-PO-002", 50, "Jamie Sample"
    batch = Batch(batch_id=f"PO-{po}", part_number=build.part_number, revision=build.revision, po_number=po,
                  expected_quantity=quantity, inspection_date=(today - timedelta(days=1)).isoformat(),
                  inspector=inspector, status="In Progress",
                  notes="Fictional first-article run; 5 of 50 parts inspected so far.")
    parts, measurements = [], []
    start = datetime.combine(today - timedelta(days=1), time(8, 0))

    def stamp(minutes: int) -> str:
        return (start + timedelta(minutes=minutes)).isoformat(timespec="seconds")

    for sequence, readings in enumerate(_READINGS, 1):
        part_id = f"{batch.batch_id}-{sequence:03d}"
        failed = False
        for offset, characteristic in enumerate(plan.characteristics):
            reading = readings[offset] if offset < len(readings) else None
            input_a = input_b = None
            calculation = ""
            if failed or reading is None:
                value, result = None, "SKIP"
            elif characteristic.measurement_type == "gonogo":
                value, result = (1.0, "PASS") if reading else (0.0, "FAIL")
            else:
                if characteristic.measurement_type == "indirect":
                    input_a, input_b = reading
                    reading, calculation = round(abs(input_a - input_b), 6), "ABS(A - B)"
                value = reading
                result = "PASS" if _within(characteristic.nominal, characteristic.plus_tolerance,
                                           characteristic.minus_tolerance, value) else "FAIL"
            failed = failed or result == "FAIL"
            measured_at = stamp(sequence * 8 + offset)
            used = asset_evidence(
                characteristic.asset_tag, measured_at, characteristic.inspection_method,
            ) if result != "SKIP" else None
            measurements.append(Measurement(
                measurement_id=f"M-{len(measurements) + 1:04d}", batch_id=batch.batch_id, part_id=part_id,
                balloon=characteristic.balloon, measurement_type=characteristic.measurement_type,
                input_a=input_a, input_b=input_b, calculation=calculation, raw_measurement=value,
                final_measurement=value, nominal=characteristic.nominal,
                plus_tolerance=characteristic.plus_tolerance, minus_tolerance=characteristic.minus_tolerance,
                result=result, inspector=inspector, measured_at=measured_at,
                gauge_equipment=characteristic.asset_tag if used else "",
                equipment_name=used.name if used else "", calibration_event_id=used.event_id if used else "",
                calibration_certificate_number=used.certificate_number if used else "",
                calibration_certificate_path=used.certificate_path if used else "",
            ))
        parts.append(Part(
            part_id=part_id, batch_id=batch.batch_id, part_sequence=sequence,
            status="FAIL" if failed else "PASS", inspector=inspector, started_at=stamp(sequence * 8),
            completed_at=stamp(sequence * 8 + len(plan.characteristics) - 1),
            notes="Finish diameter oversize; quarantined for review" if failed else "",
        ))
    job = revision / f"{build.part_number} INSPECTION PO {po}.xlsx"
    create_workbook(job, InspectionWorkbook(plan=plan, batch=batch, parts=parts, measurements=measurements))
    return job


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Create an Open ERP example database")
    parser.add_argument("path", type=Path)
    print(build_example_database(parser.parse_args().path))
