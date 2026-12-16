from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from crystal_ball.persistence import CrystalBallStore
from erp_api.blankets import RemoteBlanketActions
from erp_api.client import ApiClient, ApiError, RemoteProductionLookups, RemotePurchaseOrderStore
from erp_api.local import LocalApiServer
from invoicing.persistence import InvoiceStore
from job_traveler.persistence import JobStore, JobTravelerStore
from master_schedule import gui
from master_schedule.schedule_model import ScheduleRow
from part_builder.part_model import OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database


@pytest.fixture(scope="module")
def client():
    with LocalApiServer() as server:
        yield ApiClient(server.base_url, server.token)


@pytest.fixture
def order(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "blanket.sqlite3"))
    build = PartBuild(customer="Acme", part_number="BRKT", revision="B", operation_lines=[
        OperationLine(op_type="Inspect", description="Check dimensions"),
        OperationLine(description="Setup charge", line_charge=40),
    ])
    PartBuildStore.save(build)
    blanket = PurchaseOrder(customer="Acme", po_number="BL-9", order_type="Blanket")
    blanket.add_line_item("BRKT", "B", 100, "2027-06-30", build.entity_id, unit_price=2.5)
    PurchaseOrderStore.save(blanket)
    return blanket


def _release(order, qty):
    release = PurchaseOrder(customer="Acme", po_number="REL-9", order_type="Release", blanket_order_id=order.entity_id)
    release.add_line_item("BRKT", "B", qty, "2027-05-01")
    PurchaseOrderStore.save(release)
    return release


def test_temporary_traveler_reads_fresh_stock_and_steps_without_creating_jobs(client, order):
    actions = RemoteBlanketActions(client)
    key = "\x1f".join((order.entity_id, "brkt", "b"))
    _release(order, 30)
    CrystalBallStore.set_stock("Acme", "BRKT", "B", 25, date(2026, 9, 15))
    plan = actions.temporary_traveler(key)
    assert (plan.snapshot.remaining, plan.snapshot.stock, plan.snapshot.to_make) == (70, 25, 75)
    assert [step.description for step in plan.steps] == ["Check dimensions"]
    assert not JobStore.list_for_purchase_order(order.entity_id)
    with pytest.raises(ValueError, match="no longer exists"):
        actions.temporary_traveler("missing")


def test_closeout_rejects_changed_sources_and_saves_server_plan_only(client, order):
    actions = RemoteBlanketActions(client)
    preview = actions.preview_closeout(order.entity_id)
    assert preview.total == 250 and preview.jobs[0].source_version == ()
    _release(order, 30)
    with pytest.raises(database.StaleRecordError, match="changed"):
        actions.save_closeout(preview)
    preview = actions.preview_closeout(order.entity_id)
    build = PartBuildStore.load(order.line_items[0].part_build_id)
    build.operation_lines[0].description = "Revised dimensions"
    PartBuildStore.save(build)
    with pytest.raises(database.StaleRecordError, match="changed"):
        actions.save_closeout(preview)
    assert actions.existing_closeout(order.entity_id) is None
    assert not JobStore.list_for_purchase_order(order.entity_id)

    preview = actions.preview_closeout(order.entity_id)
    preview.invoice.line_items[0].set_price_each(1)
    preview.jobs.clear()
    invoice_id = actions.save_closeout(preview)
    assert actions.existing_closeout(order.entity_id) == (invoice_id, preview.invoice.invoice_number)
    assert InvoiceStore.load(invoice_id).total == 175
    assert preview.jobs[0].tree.traveler.operation_steps[0].description == "Revised dimensions"
    with pytest.raises(database.StaleRecordError, match="already closed out"):
        actions.save_closeout(preview)


def test_schedule_inspects_committed_ids_and_resolves_linked_build(client, order, monkeypatch):
    opened, inspected = [], []

    def inspect(job, traveler):
        inspected.append((job, traveler))
        return Path("report"), ""

    frame = SimpleNamespace(
        _selected_blanket=lambda: SimpleNamespace(purchase_order_id=order.entity_id),
        _blanket_actions=RemoteBlanketActions(client), _on_open_invoice=opened.append,
        refresh=lambda: None, on_traveler_saved=inspect,
        _order_loader=RemotePurchaseOrderStore(client).load, _job_loader=RemoteProductionLookups(client).job,
    )
    row, = client.master_schedule_rows()
    assert gui.MasterScheduleFrame._selected_part_build_id(frame, row) == order.line_items[0].part_build_id
    monkeypatch.setattr(gui, "_BlanketCloseoutDialog", lambda *_: SimpleNamespace(confirmed=True))
    gui.MasterScheduleFrame._close_out_blanket(frame)
    assert opened == [InvoiceStore.closeout_invoices()[order.entity_id][0]]
    (job, traveler), = inspected
    assert JobStore.load(job.entity_id) == job
    assert JobTravelerStore.list_for_job(job.entity_id) == [traveler]
    component = ScheduleRow("line", order.entity_id, "BL-9", "Acme", "PIN", "A", 3, "",
                            is_component_job=True, job_id=job.entity_id)
    with pytest.raises(ValueError, match="component job changed"):
        gui.MasterScheduleFrame._selected_part_build_id(frame, component)


def test_zero_balance_preview_is_stale_if_release_changes(client, order):
    actions = RemoteBlanketActions(client)
    release = _release(order, 100)
    preview = actions.preview_closeout(order.entity_id)
    assert preview.total == 0 and preview.jobs == []
    release.line_items[0].quantity = 90
    PurchaseOrderStore.save(release)
    with pytest.raises(database.StaleRecordError):
        actions.save_closeout(preview)
    assert not InvoiceStore.closeout_invoices()


@pytest.mark.parametrize("change", ["zero-release", "unbilled-price", "release-price", "balance-quantity"])
def test_closeout_revalidates_all_lines_after_taking_write_lock(client, order, monkeypatch, change):
    from invoicing import persistence

    release = _release(order, 100)
    if change != "zero-release":
        pin = PartBuild(customer="Acme", part_number="PIN", revision="A",
                        operation_lines=[OperationLine(op_type="Inspect", description="Check pin")])
        PartBuildStore.save(pin)
        order.add_line_item("PIN", "A", 15, "2027-07-31", pin.entity_id, unit_price=3)
        PurchaseOrderStore.save(order)
    actions = RemoteBlanketActions(client)
    plan = actions.preview_closeout(order.entity_id)
    assert bool(plan.jobs) == (change != "zero-release")
    begin_write = persistence.begin_write

    def concurrent_edit(connection):
        # Another writer commits after the API has rebuilt and checked the preview, before its lock.
        with database.open_connection() as other:
            line = release.line_items[0] if "release" in change else order.line_items[0]
            if "price" in change:
                other.execute("UPDATE purchase_order_line_items SET unit_price=7 WHERE id=?", (line.entity_id,))
            else:
                quantity = 99 if change == "zero-release" else 101
                other.execute("UPDATE purchase_order_line_items SET quantity=? WHERE id=?", (quantity, line.entity_id))
        begin_write(connection)

    monkeypatch.setattr(persistence, "begin_write", concurrent_edit)
    with pytest.raises(database.StaleRecordError, match="changed since preview"):
        actions.save_closeout(plan)
    assert not InvoiceStore.list_summaries()
    assert not JobStore.list_for_purchase_order(order.entity_id)


def test_failed_job_save_rolls_back_closeout(client, order, monkeypatch):
    from invoicing import persistence

    actions = RemoteBlanketActions(client)
    preview = actions.preview_closeout(order.entity_id)
    save_jobs = persistence.save_closeout_jobs

    def fail_after_jobs(connection, jobs):
        save_jobs(connection, jobs)
        raise ValueError("Cannot save job")

    monkeypatch.setattr(persistence, "save_closeout_jobs", fail_after_jobs)
    with pytest.raises(ValueError, match="Cannot save job"):
        actions.save_closeout(preview)
    assert not InvoiceStore.list_summaries()
    assert not JobStore.list_for_purchase_order(order.entity_id)


def test_closeout_refuses_client_invoice_fields(client, order):
    preview = RemoteBlanketActions(client).preview_closeout(order.entity_id)
    with pytest.raises(ApiError) as caught:
        client._request("POST", f"/v1/master-schedule/blankets/{order.entity_id}/closeout",
                        payload={"reviewed_version": preview.reviewed_version, "invoice": {}})
    assert caught.value.status == 422
    assert not InvoiceStore.closeout_invoices()
