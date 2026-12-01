"""Planning estimates using 2025 tax rules for any selected report year."""

from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

from .reporting import export_table
from .tax import DATE_WARNING, UNMAPPED, TaxReport

D = Decimal
ZERO = D("0")
CENT = D(".01")
STANDARD_DEDUCTION = D("15750")
FEDERAL_PLANNING_BANDS = (
    (D("25000"), D("16.5")), (D("50000"), D("19.6")),
    (D("75000"), D("20.7")), (D("100000"), D("22.6")),
    (D("150000"), D("25.2")), (D("200000"), D("26.4")),
)


def planning_federal_percent(net: Decimal) -> Decimal:
    if net <= ZERO:
        return ZERO
    for ceiling, percent in FEDERAL_PLANNING_BANDS:
        if net <= ceiling:
            return percent
    return FEDERAL_PLANNING_BANDS[-1][1]


def planning_tax(net: Decimal, federal: str, state: str) -> Decimal:
    rates = [amount(federal, "Federal percent"), amount(state, "State percent")]
    if any(not ZERO <= rate <= 100 for rate in rates):
        raise ValueError("Federal and state percentages must each be between 0 and 100.")
    return rounded(max(ZERO, net) * sum(rates, ZERO) / 100)


BASIS_WARNING = (
    "ESTIMATE ONLY: uses 2025 forms, brackets, deductions and thresholds as the calculation "
    "basis for any selected report year. These are not verified rules for the selected year; "
    "no inflation or law-change adjustments are made. Not for filing."
)
SOURCES = (
    ("2025 Single brackets (Rev. Proc. 2024-40, Table 3)",
     "https://www.irs.gov/pub/irs-drop/rp-24-40.pdf"),
    ("2025 Form 1040 instructions / updated standard deduction",
     "https://www.irs.gov/instructions/i1040gi"),
    ("2025 Schedule SE", "https://www.irs.gov/instructions/i1040sse"),
    ("2025 QBI / Form 8995", "https://www.irs.gov/instructions/i8995"),
    ("PA PIT / separate income classes and 3.07% rate",
     "https://www.pa.gov/agencies/revenue/resources/tax-types-and-information/personal-income-tax"),
    ("Confirm address-specific local rates for the selected year with DCED / collector",
     "https://dced.pa.gov/local-government/local-income-tax-information/"),
)
SCOPE = (
    "Single, under 65, not blind or a dependent, full-year PA resident; one active "
    "Schedule C business, standard deduction and ordinary income only. No other businesses, "
    "QBI loss carryforwards, capital gains, qualified dividends, special SE rules, AMT "
    "preferences or special deductions. Federal taxable income before QBI must not exceed "
    "$197,300 and AGI must not exceed $200,000. QBI assumes this business qualifies. "
    "Results are a baseline BEFORE tax credits, not filing figures: EIC, PA forgiveness, "
    "Marketplace reconciliation, other credits/taxes, penalties and business-specific local "
    "taxes require accountant review. Employee payroll taxes, sales/property taxes and "
    "employer payroll taxes are outside this personal income-tax estimate. "
    "Bracket arithmetic, not the IRS under-$100,000 tax "
    "table, is used; tax-table/return rounding can differ."
)
WORKSHEET_WARNING = (
    "Enter verified full-year cash receipts (net of returns, before COGS), not orders or "
    "invoice-date revenue. Mappings are NOT deduction approval. Approval amounts start at "
    "zero; enter only reviewed deductible portions, including business-use/meals limits. "
    "COGS requires an inventory/WIP reconciliation; assets require reviewed expensing/"
    "depreciation. Additional deductions must not duplicate approved category amounts. "
    "PA and local profit adjustments are independent of federal SE/QBI deductions. "
    "Enter PA other taxable income after reviewing its separate income classes; a business "
    "loss cannot offset wages/other classes. Local wages exclude unearned income. "
    "Chippewa Township / Blackhawk SD, home and work: local rates are NOT preverified. "
    "Enter the confirmed resident EIT percent and applicable annual LST liability after "
    "exemptions (zero only if confirmed). Missing local values mean an INCOMPLETE estimate. "
    "Payments are withholding/estimates already paid, not extra taxes. Negative balances "
    "mean potential overpayments before credits. This worksheet is not stored in the "
    "database; export CSV before closing to retain inputs, approvals and results."
)

# Blank defaults require a deliberate answer; optional local blanks stay unknown, not zero.
INPUT_FIELDS = (
    ("receipts", "Verified cash business receipts, net of returns", ""),
    ("additional_deductions", "Additional reviewed Schedule C deductions (signed; no duplicates)", "0"),
    ("wages", "Federal taxable W-2 wages", "0"),
    ("ss_wages", "W-2 Social Security wages (including tips)", "0"),
    ("medicare_wages", "W-2 Medicare wages/tips", "0"),
    ("other_income", "Other federal ordinary income (no capital gains/dividends)", "0"),
    ("business_adjustments", "Deductible SE health insurance/retirement (AGI AND QBI)", "0"),
    ("other_adjustments", "Other approved federal AGI adjustments (not business/QBI)", "0"),
    ("pa_other_income", "PA taxable income OTHER than this business", ""),
    ("pa_profit_adjustment", "PA business profit adjustment from federal profit (+/-)", "0"),
    ("local_wages", "Local EIT taxable wages (NOT other unearned income)", ""),
    ("local_profit_adjustment", "Local net-profit adjustment from federal profit (+/-)", "0"),
    ("eit_percent", "Confirmed selected-year resident EIT percent (blank = unknown)", ""),
    ("lst", "Confirmed applicable annual LST, dollars (blank = unknown)", ""),
    ("federal_paid", "Federal withholding / estimated payments already paid", "0"),
    ("pa_paid", "PA withholding / estimated payments already paid", "0"),
    ("local_paid", "EIT withholding / estimated payments already paid", "0"),
    ("lst_paid", "LST already paid / withheld", "0"),
)
OPTIONAL_FIELDS = frozenset(("eit_percent", "lst", "local_wages"))
SIGNED_FIELDS = frozenset(("additional_deductions", "pa_profit_adjustment", "local_profit_adjustment"))
EXCLUDED_CATEGORIES = frozenset((
    UNMAPPED, "Donations - accountant review",
    "Personal / owner draws / transfers - not operating expenses",
    "Nondeductible expenses - accountant review",
))


def amount(text: str, label: str) -> Decimal:
    try:
        value = D(text.strip())
    except InvalidOperation as error:
        raise ValueError(f"{label}: enter a number, without $ or commas.") from error
    if not value.is_finite() or abs(value) > D("999999999.99"):
        raise ValueError(f"{label}: enter a finite amount up to 999,999,999.99.")
    if value != value.quantize(CENT):
        raise ValueError(f"{label}: use at most two decimal places.")
    return value


@dataclass(frozen=True)
class TaxInputs:
    receipts: Decimal
    pa_other_income: Decimal
    wages: Decimal = ZERO
    ss_wages: Decimal = ZERO
    medicare_wages: Decimal = ZERO
    other_income: Decimal = ZERO
    additional_deductions: Decimal = ZERO
    business_adjustments: Decimal = ZERO
    other_adjustments: Decimal = ZERO
    pa_profit_adjustment: Decimal = ZERO
    local_profit_adjustment: Decimal = ZERO
    federal_paid: Decimal = ZERO
    pa_paid: Decimal = ZERO
    local_paid: Decimal = ZERO
    lst_paid: Decimal = ZERO
    local_wages: Decimal | None = None
    eit_percent: Decimal | None = None
    lst: Decimal | None = None


@dataclass(frozen=True)
class TaxEstimate:
    components: dict[str, Decimal | None]
    notes: tuple[str, ...]


def rounded(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def bracket_tax(taxable: Decimal) -> Decimal:
    if not taxable.is_finite() or taxable < ZERO:
        raise ValueError("Taxable income must be finite and nonnegative.")
    tax, lower = ZERO, ZERO
    for upper, rate in (
        ("11925", ".10"), ("48475", ".12"), ("103350", ".22"),
        ("197300", ".24"), ("250525", ".32"), ("626350", ".35"),
    ):
        ceiling = D(upper)
        tax += max(ZERO, min(taxable, ceiling) - lower) * D(rate)
        lower = ceiling
    return rounded(tax + max(ZERO, taxable - lower) * D(".37"))


def report_context(report: TaxReport) -> str:
    text = f"Estimate for report year {report.year} | Recorded costs through {report.through}. "
    if report.through != f"{report.year}-12-31":
        text += ("PARTIAL-YEAR source costs only; costs are NOT annualized. Include remaining-year "
                 "assumptions explicitly in full-year inputs/additional deductions without double counting. ")
    return text + BASIS_WARNING


def calculate(report: TaxReport, inputs: TaxInputs, approvals: dict[str, Decimal],
              *, confirmed: bool) -> TaxEstimate:
    if not confirmed:
        raise ValueError("Confirm the supported filing situation and review assumptions first.")
    for key, value in asdict(inputs).items():
        if value is None:
            if key not in OPTIONAL_FIELDS:
                raise ValueError(f"{key}: an explicit amount is required.")
            continue
        amount(str(value), key)
        if key not in SIGNED_FIELDS and value < ZERO:
            raise ValueError(f"{key}: cannot be negative.")
    if inputs.eit_percent is not None and inputs.eit_percent > 100:
        raise ValueError("EIT percent must be between 0 and 100.")
    totals = report.totals
    approved = ZERO
    for category, value in approvals.items():
        amount(str(value), category)
        if category not in totals or category in EXCLUDED_CATEGORIES:
            raise ValueError(f"{category}: map/review the source before approving a Schedule C deduction.")
        if not ZERO <= value <= max(ZERO, totals[category]):
            raise ValueError(f"{category}: approval must be between zero and the recorded gross cost.")
        approved += value
    deductions = approved + inputs.additional_deductions
    profit = inputs.receipts - deductions
    if deductions < ZERO or profit < ZERO:
        raise ValueError("Negative deductions or a business loss require accountant review; not supported.")
    earnings = rounded(profit * D(".9235"))
    se = ZERO
    if earnings >= 400:
        social_security = min(earnings, max(ZERO, D("176100") - inputs.ss_wages)) * D(".124")
        se = rounded(social_security + earnings * D(".029"))
    half_se = rounded(se / 2)
    agi = (profit + inputs.wages + inputs.other_income - half_se
           - inputs.business_adjustments - inputs.other_adjustments)
    taxable_before_qbi = max(ZERO, agi - STANDARD_DEDUCTION)
    if agi > 200000 or taxable_before_qbi > 197300:
        raise ValueError("Income exceeds this estimator's supported 2025 QBI/other-tax range; ask your accountant.")
    if inputs.business_adjustments > max(ZERO, profit - half_se):
        raise ValueError("Business AGI deductions exceed this business's income after the SE deduction.")
    if agi < ZERO:
        raise ValueError("Adjustments exceed income; accountant review is required.")
    qbi_base = max(ZERO, profit - half_se - inputs.business_adjustments)
    qbi = rounded(min(qbi_base, taxable_before_qbi) * D(".20"))
    taxable = taxable_before_qbi - qbi
    income_tax = bracket_tax(taxable)
    # Additional Medicare tax is not part of the deductible half of SE tax.
    medicare = rounded(max(ZERO, inputs.medicare_wages + (earnings if earnings >= 400 else ZERO)
                           - D("200000")) * D(".009"))
    federal = income_tax + se + medicare
    pa_profit = max(ZERO, profit + inputs.pa_profit_adjustment)
    pa = rounded((pa_profit + inputs.pa_other_income) * D(".0307"))
    local_profit = max(ZERO, profit + inputs.local_profit_adjustment)
    eit = None
    if inputs.eit_percent is not None and inputs.local_wages is not None:
        eit = rounded((local_profit + inputs.local_wages) * inputs.eit_percent / 100)
    lst = inputs.lst
    combined = federal + pa + eit + lst if eit is not None and lst is not None else None
    components = {
        "Approved category deductions": approved,
        "Total Schedule C deductions": deductions,
        "Schedule C net profit": profit,
        "Schedule SE net earnings (92.35%)": earnings,
        "Self-employment tax": se,
        "Deductible half of SE tax": half_se,
        "Federal adjusted gross income": agi,
        "Federal standard deduction": STANDARD_DEDUCTION,
        "QBI deduction": qbi,
        "Federal taxable income": taxable,
        "Federal income tax (bracket estimate, before credits)": income_tax,
        "Additional Medicare tax": medicare,
        "Federal liability before credits": federal,
        "PA taxable business profit": pa_profit,
        "PA income tax before credits": pa,
        "Local taxable business profit": local_profit,
        "Local EIT": eit,
        "Local Services Tax": lst,
        "Known tax subtotal (NOT a complete total if local inputs missing)": federal + pa + (eit or ZERO) + (lst or ZERO),
        "Combined baseline liability": combined,
        "Federal balance before credits": federal - inputs.federal_paid,
        "PA balance before credits": pa - inputs.pa_paid,
        "EIT balance": eit - inputs.local_paid if eit is not None else None,
        "LST balance": lst - inputs.lst_paid if lst is not None else None,
        "Combined balance before credits": (
            combined - inputs.federal_paid - inputs.pa_paid - inputs.local_paid - inputs.lst_paid
            if combined is not None else None
        ),
    }
    notes = [report_context(report), SCOPE, DATE_WARNING, WORKSHEET_WARNING]
    if combined is None:
        notes.append("INCOMPLETE: local EIT wages/rate and/or applicable LST are unconfirmed; no combined total.")
    notes.append(f"Gross recorded costs {sum(totals.values(), ZERO):.2f}; "
                 f"explicit category approvals {approved:.2f}. All other recorded costs remain excluded.")
    return TaxEstimate(components, tuple(notes))


def export_estimate(path: Path, report: TaxReport, inputs: TaxInputs,
                    approvals: dict[str, Decimal], *, confirmed: bool) -> None:
    estimate = calculate(report, inputs, approvals, confirmed=confirmed)
    rows = [["NOTICE", "Scope", "", note] for note in estimate.notes]
    rows.append(["NOTICE", "Reading this export", "",
                 "GROSS_COST and SOURCE_COST repeat the same costs; do not add them together. "
                 "RESULT includes intermediate calculations, liabilities and balances; "
                 "do not sum every result row. Use the labeled combined liability/balance."])
    rows.extend((
        ["CONTEXT", "Tax year", str(report.year), "Single / cash assumption"],
        ["CONTEXT", "Tax rules basis year", "2025", BASIS_WARNING],
        ["CONTEXT", "Source report through", report.through, "Fixed worksheet snapshot; reopen to refresh source"],
        ["CONTEXT", "Location", "Chippewa Township / Blackhawk SD", "Home and work; full-year assumption"],
    ))
    for key, value in asdict(inputs).items():
        rows.append(["INPUT", key, str(value) if value is not None else "UNCONFIRMED", ""])
    for category, gross in sorted(report.totals.items()):
        rows.append(["GROSS_COST", category, f"{gross:.2f}", "Not a deduction"])
        rows.append(["APPROVED_DEDUCTION", category, f"{approvals.get(category, ZERO):.2f}",
                     "Explicit worksheet approval only"])
    for row in report.rows:
        rows.append(["SOURCE_COST", row.tax_category, f"{row.expense.amount:.2f}",
                     f"Purchase {row.expense.purchase_id}; line {row.expense.line_id}; "
                     f"date {row.expense.expense_date}; category {row.expense.category}; "
                     f"receipt {row.receipt}"])
    for key, value in estimate.components.items():
        rows.append(["RESULT", key, f"{value:.2f}" if value is not None else "INCOMPLETE", ""])
    rows.extend(["SOURCE", title, url, "Verify tax year before filing"] for title, url in SOURCES)
    export_table(path, ["Record Type", "Item", "Amount / Value", "Notes"], rows)
