from datetime import date
from decimal import Decimal
from urllib.request import Request, urlopen
from urllib.error import HTTPError

import pytest

from qms_common import database as suite_database
from qms_common.database import create_database_file
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore
from master_schedule.persistence import ScheduleStore

from erp_api.app import create_app
from erp_api.client import ApiClient, ApiError
from erp_api.local import LocalApiServer


@pytest.fixture(scope="module")
def server():
    with LocalApiServer() as running:
        yield running


@pytest.fixture
def sample_invoice(tmp_path, monkeypatch):
    monkeypatch.setattr(suite_database, "_database_path", create_database_file(tmp_path / "open_erp.sqlite3"))
    po = PurchaseOrder(po_number="12357", customer="Sampleton")
    line = po.add_line_item("SMT520760", "A", 8, "2026-10-15")
    PurchaseOrderStore.save(po)
    invoice = Invoice(invoice_number="SMT260901", date="2026-09-01", purchase_order_id=po.entity_id, customer="Sampleton")
    invoice.add_line_item(line.entity_id, "SMT520760", "A", quantity_invoiced=8, price_each=21.0)
    return InvoiceStore.save(invoice, as_new=True)


def test_client_reads_invoice_status_through_the_local_api(server, sample_invoice):
    client = ApiClient(server.base_url, server.token)

    assert client.health()["status"] == "ok"
    (status,) = client.invoice_statuses(date(2026, 10, 15), number="smt260901", open_only=True)

    assert status.id == sample_invoice
    assert status.total == Decimal("168.00")
    assert (status.due_date, status.aging, status.days_overdue) == ("2026-10-01", "1-30 Days", 14)


def test_client_schedule_rows_match_the_direct_store(server, sample_invoice):
    expected = ScheduleStore.load_rows(include_closed=True, include_components=True)

    actual = ApiClient(server.base_url, server.token).master_schedule_rows()

    assert actual == expected


def test_postgresql_schedule_api_skips_sqlite_schema_setup(server, monkeypatch):
    calls = []

    monkeypatch.setattr("erp_api.app.database_backend", lambda: "postgresql")
    monkeypatch.setattr(
        ScheduleStore,
        "load_rows",
        lambda **kwargs: calls.append(kwargs) or [],
    )

    assert ApiClient(server.base_url, server.token).master_schedule_rows() == []
    assert calls == [{
        "include_closed": True,
        "include_components": True,
        "prepare": False,
    }]


def test_wrong_token_is_rejected(server):
    with pytest.raises(ApiError, match="token"):
        ApiClient(server.base_url, "x" * 43).health()


def test_unexpected_host_header_is_rejected(server):
    request = Request(
        server.base_url + "/health",
        headers={"Authorization": f"Bearer {server.token}", "Host": "attacker.example"},
    )
    with pytest.raises(HTTPError) as error:
        urlopen(request, timeout=5)
    assert error.value.code == 400


def test_short_tokens_are_refused():
    with pytest.raises(ValueError):
        create_app("too-short")
