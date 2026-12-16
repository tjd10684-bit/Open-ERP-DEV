"""Actual purchase costs, independent of estimated job and quote costs."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from uuid import uuid4

CENT = Decimal("0.01")
ZERO = Decimal("0.00")

DEFAULT_SUPPLIERS = ("McMaster-Carr", "Uline", "Amazon", "OTHER")
DEFAULT_CATEGORIES = (
    ("TAX", "Taxes paid"),
    ("SHIPPING", "Shipping costs"),
    ("MATERIALS", "Raw material line items"),
    ("TOOLING", "Shop tooling, cutters, fixtures and holders"),
    ("HARDWARE", "Consumable assembly items: screws, nuts and pins"),
    ("MAINTAIN", "Equipment and facility maintenance"),
    ("OUTSIDE", "Outsourced services: black oxide, anodizing, etc."),
    ("EQUIPMENT", "Equipment purchases under $5,000"),
    ("CAPITAL EQUIP", "Capital equipment purchases"),
    ("RENTS", "Building rent"),
    ("PAYROLL", "Employee payroll"),
    ("OFFICE", "General office supplies and subscriptions"),
    ("UTILITIES", "Utility bills"),
    ("CUSTOMER LUNCH", "Business meals with customers"),
    ("INSURANCE", "Insurance"),
    ("TRAVEL AUTO", "Travel and auto expenses"),
    ("DONATIONS", "Donations"),
    ("LEGAL", "Legal fees"),
    ("ADVERT", "Advertising, websites and marketing"),
)
CHARGE_CATEGORIES = ("TAX", "SHIPPING")
BUSINESS_FUNDS = "Business account"
OWNER_FUNDS = "Owner personal funds"
PAID_FROM = (BUSINESS_FUNDS, OWNER_FUNDS)


def number(value: str | Decimal, label: str, *, positive: bool = False) -> Decimal:
    try:
        result = Decimal(value.strip() if isinstance(value, str) else value)
    except (InvalidOperation, ValueError) as error:
        raise ValueError(f"{label} must be a valid number.") from error
    if not result.is_finite() or result < 0 or (positive and result == 0):
        qualifier = "greater than zero" if positive else "zero or greater"
        raise ValueError(f"{label} must be finite and {qualifier}.")
    if result > Decimal("1000000000000"):
        raise ValueError(f"{label} is too large (maximum 1 trillion).")
    return result


def money(value: str | Decimal, label: str = "Amount") -> Decimal:
    return number(value, label).quantize(CENT, rounding=ROUND_HALF_UP)


def iso_date(value: str, label: str = "Date") -> str:
    try:
        return date.fromisoformat(value.strip()).isoformat()
    except ValueError as error:
        raise ValueError(f"{label} must be a valid date (YYYY-MM-DD).") from error


@dataclass
class ExpenseLine:
    category_id: str = ""
    supplier_part: str = ""
    description: str = ""
    pricing_mode: str = "Per Unit"
    quantity: Decimal | None = Decimal("1")
    price: Decimal = ZERO
    entity_id: str = field(default_factory=lambda: str(uuid4()))

    def validate(self) -> None:
        if not self.category_id:
            raise ValueError("Choose a category for every item.")
        if not (self.supplier_part.strip() or self.description.strip()):
            raise ValueError("Each item needs a description or supplier part number.")
        if self.pricing_mode not in ("Per Unit", "Flat Amount"):
            raise ValueError("Choose Per Unit or Flat Amount pricing.")
        number(self.price, "Price")
        if self.pricing_mode == "Per Unit":
            if self.quantity is None:
                raise ValueError("Quantity is required for Per Unit pricing.")
            number(self.quantity, "Quantity", positive=True)
        elif self.quantity is not None:
            raise ValueError("Flat Amount items must not have a quantity.")
        number(self.price * self.quantity if self.quantity is not None else self.price, "Line total")

    @property
    def total(self) -> Decimal:
        self.validate()
        return (self.price * self.quantity if self.quantity is not None else self.price).quantize(
            CENT, rounding=ROUND_HALF_UP
        )


@dataclass
class CreditAllocation:
    purchase_id: str
    amount: Decimal
    purpose: str = "Related Purchase"
    applied_date: str = ""

    def validate(self) -> None:
        if not self.purchase_id or self.purpose not in ("Related Purchase", "Applied to Purchase"):
            raise ValueError("Choose a purchase and a supported credit allocation purpose.")
        if money(self.amount) != self.amount or self.amount <= ZERO:
            raise ValueError("Credit allocations must be positive amounts with at most two decimal places.")
        if self.purpose == "Applied to Purchase":
            iso_date(self.applied_date, "Credit applied date")
        elif self.applied_date:
            raise ValueError("Related purchase links do not have a settlement date.")


@dataclass
class Purchase:
    supplier_id: str = ""
    expense_date: str = field(default_factory=lambda: date.today().isoformat())
    reference: str = ""
    notes: str = ""
    lines: list[ExpenseLine] = field(default_factory=list)
    tax: Decimal | None = None
    shipping: Decimal | None = None
    entity_id: str = field(default_factory=lambda: str(uuid4()))
    # Document link: root-relative inside the document folder, absolute only outside it.
    receipt: str = ""
    kind: str = "Expense"
    credit_allocations: list[CreditAllocation] = field(default_factory=list)
    paid_from: str = BUSINESS_FUNDS
    is_bill: bool = False
    due_date: str = ""

    def validate(self) -> None:
        if self.kind not in ("Expense", "Supplier Credit"):
            raise ValueError("Choose Expense or Supplier Credit.")
        if self.paid_from not in PAID_FROM:
            raise ValueError("Choose Business account or Owner personal funds for Paid from.")
        if self.kind == "Supplier Credit" and self.paid_from != BUSINESS_FUNDS:
            raise ValueError("Only expenses can be paid from owner personal funds.")
        if not isinstance(self.is_bill, bool):
            raise ValueError("Track as bill must be true or false.")
        if self.is_bill and self.kind != "Expense":
            raise ValueError("Only expenses can be tracked as bills.")
        if self.due_date:
            if not self.is_bill:
                raise ValueError("Only bills can have a due date.")
            iso_date(self.due_date, "Bill due date")
        if self.kind != "Supplier Credit" and self.credit_allocations:
            raise ValueError("Only supplier credits can have credit allocations.")
        if not self.supplier_id:
            raise ValueError("Choose a supplier / payee.")
        iso_date(self.expense_date)
        if not self.lines:
            raise ValueError("Add at least one item before saving.")
        ids = [line.entity_id for line in self.lines]
        if len(ids) != len(set(ids)):
            raise ValueError("Item identities must be unique.")
        for line in self.lines:
            line.validate()
        for label, value in (("Tax", self.tax), ("Shipping", self.shipping)):
            if value is not None and money(value, label) != value:
                raise ValueError(f"{label} must have at most two decimal places.")
        if self.kind == "Supplier Credit" and self.total <= ZERO:
            raise ValueError("A supplier credit must have a positive total; enter positive credit amounts.")
        keys = set()
        for allocation in self.credit_allocations:
            allocation.validate()
            key = allocation.purchase_id, allocation.purpose
            if key in keys:
                raise ValueError("Each purchase can appear only once for each allocation purpose.")
            keys.add(key)
            if allocation.applied_date and allocation.applied_date < self.expense_date:
                raise ValueError("A credit cannot be applied before its issue date.")
        for purpose in ("Related Purchase", "Applied to Purchase"):
            if sum((a.amount for a in self.credit_allocations if a.purpose == purpose), ZERO) > self.total:
                raise ValueError("Credit allocations exceed the credit total.")

    @property
    def items_total(self) -> Decimal:
        return sum((line.total for line in self.lines), ZERO)

    @property
    def total(self) -> Decimal:
        return self.items_total + (self.tax or ZERO) + (self.shipping or ZERO)

    @property
    def signed_total(self) -> Decimal:
        return -self.total if self.kind == "Supplier Credit" else self.total

    def duplicate(self) -> Purchase:
        return replace(
            self, entity_id=str(uuid4()), expense_date=date.today().isoformat(), reference="", receipt="",
            credit_allocations=[], paid_from=BUSINESS_FUNDS, is_bill=False, due_date="",
            lines=[replace(line, entity_id=str(uuid4())) for line in self.lines],
        )


def purchase_to_dict(purchase: Purchase) -> dict:
    data = asdict(purchase)
    for name in ("tax", "shipping"):
        data[name] = str(data[name]) if data[name] is not None else None
    for line in data["lines"]:
        line["quantity"] = str(line["quantity"]) if line["quantity"] is not None else None
        line["price"] = str(line["price"])
    for allocation in data["credit_allocations"]:
        allocation["amount"] = str(allocation["amount"])
    return data


def purchase_from_dict(payload: dict) -> Purchase:
    """Rebuild a purchase from a draft or API payload without losing decimal precision."""
    data = dict(payload)
    lines = [
        ExpenseLine(**{
            **line,
            "quantity": Decimal(line["quantity"]) if line.get("quantity") is not None else None,
            "price": Decimal(line["price"]),
        })
        for line in data.pop("lines", [])
    ]
    for name in ("tax", "shipping"):
        data[name] = Decimal(data[name]) if data.get(name) is not None else None
    data["credit_allocations"] = [CreditAllocation(**{**a, "amount": Decimal(a["amount"])})
                                  for a in data.get("credit_allocations", [])]
    return Purchase(**data, lines=lines)
