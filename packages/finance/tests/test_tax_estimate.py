import csv
from dataclasses import replace
from decimal import Decimal as D

import pytest

from finance.tax import TaxReport, UNMAPPED
from finance.tax_estimate import (
    INPUT_FIELDS, TaxInputs, amount, bracket_tax, calculate, export_estimate,
    planning_federal_percent, planning_tax,
)


@pytest.mark.parametrize("net,percent", [
    ("-1", "0"), ("0", "0"), (".01", "16.5"), ("25000", "16.5"),
    ("25000.01", "19.6"), ("50000", "19.6"), ("50000.01", "20.7"),
    ("75000", "20.7"), ("75000.01", "22.6"), ("100000", "22.6"),
    ("100000.01", "25.2"), ("150000", "25.2"), ("150000.01", "26.4"),
    ("200000", "26.4"), ("200000.01", "26.4"),
])
def test_simple_planning_bands(net, percent):
    assert planning_federal_percent(D(net)) == D(percent)


def test_planning_tax_uses_displayed_net_and_editable_rates():
    assert planning_tax(D(100000), "22.6", "3.07") == D("25670.00")
    assert planning_tax(D(100000), "25", "3.07") == D("28070.00")
    assert planning_tax(D(-100), "25", "3.07") == 0
    assert planning_tax(D("42"), "16.5", "3.07") == D("8.22")
    for federal, state in (("", "3"), ("NaN", "3"), ("25", "-1"), ("101", "3")):
        with pytest.raises(ValueError):
            planning_tax(D(100), federal, state)


@pytest.fixture
def report():
    return TaxReport(2025, "2025-12-31", [], {}, [])


def test_complete_100k_profit_example_and_balances(report):
    inputs = TaxInputs(
        receipts=D("100000"), pa_other_income=D(0), local_wages=D(0),
        eit_percent=D(1), lst=D(52), federal_paid=D(20000), pa_paid=D(3000),
        local_paid=D(1000), lst_paid=D(52),
    )
    result = calculate(report, inputs, {}, confirmed=True).components
    assert result["Schedule C net profit"] == D("100000")
    assert result["Schedule SE net earnings (92.35%)"] == D("92350.00")
    assert result["Self-employment tax"] == D("14129.55")
    assert result["Deductible half of SE tax"] == D("7064.78")
    assert result["Federal adjusted gross income"] == D("92935.22")
    assert result["QBI deduction"] == D("15437.04")
    assert result["Federal taxable income"] == D("61748.18")
    assert result["Federal income tax (bracket estimate, before credits)"] == D("8498.60")
    assert result["Federal liability before credits"] == D("22628.15")
    assert result["PA income tax before credits"] == D("3070.00")
    assert result["Local EIT"] == D("1000.00")
    assert result["Combined baseline liability"] == D("26750.15")
    assert result["Combined balance before credits"] == D("2698.15")
    assert result["PA balance before credits"] == D("70.00")


@pytest.mark.parametrize("taxable,tax", [
    ("0", "0"), ("11925", "1192.50"), ("11926", "1192.62"),
    ("48475", "5578.50"), ("48476", "5578.72"),
    ("103350", "17651"), ("103351", "17651.24"),
    ("197300", "40199"), ("197301", "40199.32"),
    ("250525", "57231"), ("250526", "57231.35"),
    ("626350", "188769.75"), ("626351", "188770.12"),
])
def test_official_single_bracket_thresholds(taxable, tax):
    assert bracket_tax(D(taxable)) == D(tax)


@pytest.mark.parametrize("receipts,se", [("433.12", "0"), ("433.14", "61.20")])
def test_se_400_net_earnings_threshold(report, receipts, se):
    result = calculate(report, TaxInputs(D(receipts), D(0)), {}, confirmed=True).components
    assert result["Self-employment tax"] == D(se)


@pytest.mark.parametrize("ss_wages,se", [
    ("0", "14129.55"), ("176000", "2690.55"), ("176100", "2678.15"),
    ("200000", "2678.15"),
])
def test_social_security_wage_cap_not_medicare_cap(report, ss_wages, se):
    result = calculate(report, TaxInputs(D(100000), D(0), ss_wages=D(ss_wages)),
                       {}, confirmed=True).components
    assert result["Self-employment tax"] == D(se)


@pytest.mark.parametrize("wages,extra", [("200000", "0"), ("200001", ".01"), ("210000", "90")])
def test_additional_medicare_threshold_without_extra_se_deduction(report, wages, extra):
    inputs = TaxInputs(D(0), D(0), wages=D(180000), ss_wages=D(176100), medicare_wages=D(wages))
    result = calculate(report, inputs, {}, confirmed=True).components
    assert result["Additional Medicare tax"] == D(extra)
    assert result["Deductible half of SE tax"] == 0


def test_business_adjustments_reduce_agi_and_qbi_not_pa_or_local(report):
    inputs = TaxInputs(D(100000), D(10000), business_adjustments=D(10000),
                       other_adjustments=D(1000), local_wages=D(2000),
                       eit_percent=D("1.5"), lst=D(0), pa_profit_adjustment=D(5000),
                       local_profit_adjustment=D(-1000))
    result = calculate(report, inputs, {}, confirmed=True).components
    assert result["Federal adjusted gross income"] == D("81935.22")
    assert result["QBI deduction"] == D("13237.04")
    assert result["PA taxable business profit"] == D(105000)
    assert result["PA income tax before credits"] == D("3530.50")
    assert result["Local EIT"] == D("1515.00")


def test_pa_and_local_loss_do_not_offset_wages(report):
    inputs = TaxInputs(D(1000), D(10000), pa_profit_adjustment=D(-2000),
                       local_profit_adjustment=D(-2000), local_wages=D(10000),
                       eit_percent=D(1), lst=D(0))
    result = calculate(report, inputs, {}, confirmed=True).components
    assert result["PA income tax before credits"] == D(307)
    assert result["Local EIT"] == D(100)


@pytest.mark.parametrize("local_wages,rate,lst", [
    (None, None, None), (D(0), D(1), None), (D(0), None, D(0)), (None, D(1), D(52)),
])
def test_unknown_local_inputs_never_become_a_zero_combined_total(report, local_wages, rate, lst):
    inputs = TaxInputs(D(10000), D(0), local_wages=local_wages, eit_percent=rate, lst=lst)
    result = calculate(report, inputs, {}, confirmed=True)
    assert result.components["Combined baseline liability"] is None
    assert result.components["Combined balance before credits"] is None
    assert any(note.startswith("INCOMPLETE") for note in result.notes)


def test_explicit_zero_local_and_potential_overpayment(report):
    inputs = TaxInputs(D(0), D(0), local_wages=D(0), eit_percent=D(0), lst=D(0),
                       federal_paid=D(100))
    result = calculate(report, inputs, {}, confirmed=True).components
    assert result["Combined baseline liability"] == 0
    assert result["Combined balance before credits"] == -100


def test_qbi_is_limited_by_taxable_income_and_standard_deduction(report):
    result = calculate(report, TaxInputs(D(10000), D(0)), {}, confirmed=True).components
    assert result["QBI deduction"] == 0
    assert result["Federal income tax (bracket estimate, before credits)"] == 0
    assert result["Self-employment tax"] > 0


class CostsReport(TaxReport):
    @property
    def totals(self):
        return {"Office expenses": D(100), UNMAPPED: D(500),
                "Business meals - review limits": D(200)}


def test_mapping_is_not_approval_and_only_explicit_reviewed_portions_count():
    report = CostsReport(2025, "2025-12-31", [], {}, [])
    inputs = TaxInputs(D(1000), D(0))
    assert calculate(report, inputs, {}, confirmed=True).components["Total Schedule C deductions"] == 0
    result = calculate(report, inputs, {"Office expenses": D(100),
                                      "Business meals - review limits": D(100)}, confirmed=True).components
    assert result["Total Schedule C deductions"] == 200
    assert result["Schedule C net profit"] == 800
    for approvals in ({UNMAPPED: D(10)}, {"Office expenses": D(101)},
                      {"Office expenses": D(-1)}, {"missing": D(0)}):
        with pytest.raises(ValueError):
            calculate(report, inputs, approvals, confirmed=True)


@pytest.mark.parametrize("key,value", [
    ("wages", D(-1)), ("receipts", D("NaN")), ("ss_wages", D("Infinity")),
    ("lst", D(-1)), ("eit_percent", D(101)), ("receipts", D(".001")),
    ("additional_deductions", D(100001)), ("other_adjustments", D(200000)),
    ("business_adjustments", D(100000)),
])
def test_invalid_inputs_are_reported(report, key, value):
    inputs = replace(TaxInputs(D(100000), D(0)), **{key: value})
    with pytest.raises(ValueError):
        calculate(report, inputs, {}, confirmed=True)


@pytest.mark.parametrize("text", ["", "NaN", "sNaN", "Infinity", "1,000", "$1", ".001", "1e50"])
def test_money_parser_rejects_invalid_values(text):
    with pytest.raises(ValueError):
        amount(text, "Example")


def test_scope_and_income_limits_are_enforced(report):
    inputs = TaxInputs(D(0), D(0))
    with pytest.raises(ValueError, match="Confirm"):
        calculate(report, inputs, {}, confirmed=False)
    with pytest.raises(ValueError, match="range"):
        calculate(report, replace(inputs, wages=D("200000.01")), {}, confirmed=True)
    # The taxable-income bound is independent of AGI; currently the AGI cap is tighter.
    assert calculate(report, replace(inputs, wages=D(200000)), {}, confirmed=True)


@pytest.mark.parametrize("year,through", [
    (1900, "1900-12-31"), (2024, "2024-12-31"), (2025, "2025-12-31"),
    (2026, "2026-10-26"), (2027, "2026-10-26"), (9998, "2026-10-26"),
])
def test_any_report_year_uses_2025_basis_with_explicit_source_cutoff(report, year, through, tmp_path):
    selected = replace(report, year=year, through=through)
    inputs = TaxInputs(D(100000), D(0))
    result = calculate(selected, inputs, {}, confirmed=True)
    assert result.components == calculate(report, inputs, {}, confirmed=True).components
    assert str(year) in result.notes[0] and through in result.notes[0]
    assert "2025 forms" in result.notes[0] and "ESTIMATE ONLY" in result.notes[0]
    assert ("PARTIAL-YEAR" in result.notes[0]) == (through != f"{year}-12-31")
    path = tmp_path / "estimate.csv"
    export_estimate(path, selected, inputs, {}, confirmed=True)
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    context = {row["Item"]: row["Amount / Value"] for row in rows if row["Record Type"] == "CONTEXT"}
    assert context["Tax year"] == str(year)
    assert context["Tax rules basis year"] == "2025"
    assert context["Source report through"] == through


def test_export_retains_all_inputs_approvals_results_and_sources(tmp_path):
    report = CostsReport(2025, "2025-12-31", [], {}, [])
    inputs = TaxInputs(D(10000), D(0))
    path = tmp_path / "estimate.csv"
    export_estimate(path, report, inputs, {"Office expenses": D(50)}, confirmed=True)
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    supplied = {r["Item"]: r["Amount / Value"] for r in rows if r["Record Type"] == "INPUT"}
    assert set(supplied) == {key for key, _, _ in INPUT_FIELDS}
    assert supplied["eit_percent"] == "UNCONFIRMED"
    approved = {r["Item"]: D(r["Amount / Value"]) for r in rows if r["Record Type"] == "APPROVED_DEDUCTION"}
    assert approved["Office expenses"] == 50
    assert approved[UNMAPPED] == 0
    results = {r["Item"]: r["Amount / Value"] for r in rows if r["Record Type"] == "RESULT"}
    assert results["Combined baseline liability"] == "INCOMPLETE"
    assert results["Total Schedule C deductions"] == "50.00"
    assert len([r for r in rows if r["Record Type"] == "SOURCE"]) == 6


def test_real_report_source_costs_reconcile_without_auto_approving(transactions, tmp_path):
    from datetime import date
    from expense_tracker.persistence import ExpenseStore
    from finance.tax import load_report, save_mapping

    purchase, _, _, categories = transactions
    purchase.expense_date = "2025-05-01"
    purchase.receipt = "receipts/synthetic.pdf"
    ExpenseStore.save(purchase)
    save_mapping(categories["OFFICE"], "Office expenses")
    report = load_report(2025, date(2026, 10, 26))
    path = tmp_path / "source-estimate.csv"
    export_estimate(path, report, TaxInputs(D(1000), D(0)), {"Office expenses": D(5)}, confirmed=True)
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    source = [row for row in rows if row["Record Type"] == "SOURCE_COST"]
    assert len(source) == 4
    assert sum(D(row["Amount / Value"]) for row in source) == 58
    assert all(purchase.entity_id in row["Notes"] and purchase.receipt in row["Notes"] for row in source)
    results = {row["Item"]: row["Amount / Value"] for row in rows if row["Record Type"] == "RESULT"}
    assert results["Schedule C net profit"] == "995.00"
    assert results["Approved category deductions"] == "5.00"
