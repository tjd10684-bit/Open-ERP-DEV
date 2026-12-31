"""Server Health: Open ERP's own checks, the monitoring provider, and the PCs signed in to the server."""

import json
import socket
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI

from erp_api import accounts, monitoring
from erp_api.client import ApiClient, ApiError
from qms_common.database import open_connection

from erp_api_testkit import OPERATOR_PASSWORD, OWNER_PASSWORD, make_certificates, serving

SERVER_SETTINGS = (
    "OPEN_ERP_MONITORING", "OPEN_ERP_PROMETHEUS_URL", "OPEN_ERP_PROMETHEUS_INSTANCE", "OPEN_ERP_PILOT_HOST",
    "OPEN_ERP_BIND_ADDRESS", "OPEN_ERP_PORT", "OPEN_ERP_CA_CERTIFICATE",
)
THIS_SERVER = "192.168.1.50:9100"
UP_FOR = timedelta(days=2, hours=5, minutes=1)
# What the fake Prometheus answers, by a name in the query.
PROMETHEUS_ANSWERS = {
    "node_cpu_seconds_total": "42.4", "node_memory": "93.6", "node_hwmon": "54.2",
    "receive_bytes": "150000", "transmit_bytes": "50000", "errs_total": "2.2",
}


@pytest.fixture(autouse=True)
def plain_server(monkeypatch):
    for name in SERVER_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    monitoring._certificate_checks.clear()


def statuses(health):
    return {tile.key: tile.status for tile in health.tiles}


def test_admin_sees_server_health_and_which_pcs_are_signed_in(auth_api_url, auth_database):
    accounts.create_first_admin("owner", OWNER_PASSWORD)
    admin = ApiClient(auth_api_url)
    admin.login("owner", OWNER_PASSWORD)
    admin.create_user_account("operator", OPERATOR_PASSWORD, is_admin=False)
    operator = ApiClient(auth_api_url, release="0.5.0")
    operator.login("operator", OPERATOR_PASSWORD)

    health = admin.server_health()
    assert [tile.key for tile in health.tiles] == [
        "service", "database", "backups", "load", "network", "alerts", "disk", "certificates", "devices",
    ]
    assert health.source == "Open ERP's own checks" and health.alerts == []
    found = statuses(health)
    assert (found["service"], found["database"], found["devices"]) == ("ok", "ok", "info")
    assert found["load"] == found["network"] == found["alerts"] == found["certificates"] == found["backups"] == (
        "not_set_up")
    assert health.tile("devices").summary == "2 connected."
    with pytest.raises(ApiError) as error:
        operator.server_health()
    assert error.value.status == 403

    sessions = {item.username: item for item in admin.user_sessions()}
    assert sessions["owner"].device == sessions["operator"].device == socket.gethostname()[:64]
    assert sessions["owner"].address == "127.0.0.1"
    assert (sessions["owner"].release, sessions["operator"].release) == (None, "0.5.0")

    # A PC that stopped checking in still holds a session until it expires or is signed out.
    silent = (datetime.now(timezone.utc) - timedelta(minutes=monitoring.CONNECTED_MINUTES + 1)).isoformat()
    with open_connection(auth_database) as connection:
        connection.execute("UPDATE erp_user_sessions SET last_seen_at=? WHERE id=?",
                           (silent, sessions["operator"].session_id))
        connection.commit()
    assert admin.server_health().tile("devices").summary == "1 connected, 1 not responding."

    operator.current_user()
    seen = {item.username: item.last_seen_at for item in admin.user_sessions()}
    assert seen["operator"] > silent
    operator.current_user()
    assert {item.username: item.last_seen_at for item in admin.user_sessions()}["operator"] == seen["operator"]
    assert admin.server_health().tile("devices").summary == "2 connected."


class ShopMonitor:
    description = "Shop monitor"
    reading = monitoring.Reading(12.4, 30.0)

    def read(self):
        if isinstance(self.reading, Exception):
            raise self.reading
        return self.reading


def test_an_installed_monitoring_provider_feeds_load_and_alerts(monkeypatch, auth_database):
    entry = SimpleNamespace(name="shop", load=lambda: ShopMonitor)
    monkeypatch.setattr(monitoring.metadata, "entry_points",
                        lambda group: [entry] if group == monitoring.PROVIDER_GROUP else [])
    monkeypatch.setenv("OPEN_ERP_MONITORING", "Shop")

    health = monitoring.current_health()
    assert health.source == "Shop monitor"
    assert (health.tile("load").status, health.tile("load").summary) == ("ok", "CPU 12%, memory 30%")
    assert (health.tile("alerts").status, health.tile("alerts").summary) == ("ok", "None firing.")
    # A provider that does not measure the network leaves the tile "not set up", not a warning.
    assert (health.tile("network").status, health.tile("network").detail) == (
        "not_set_up", "Shop monitor does not report this server's network traffic.")

    booted = datetime.now(timezone.utc) - timedelta(days=12, hours=3, minutes=1)
    for celsius, errors, expected in ((52.0, 0.2, ("ok", "Server up 12 days 3 h.", "ok", "No errors in the last hour.")),
                                      (86.0, 3.0, ("attention", "Running hot: check the fans.", "attention",
                                                   "3 errors in the last hour.")),
                                      (96.0, None, ("problem", "Overheating: check the fans now.", "ok", ""))):
        monkeypatch.setattr(ShopMonitor, "reading", monitoring.Reading(
            12.4, 30.0, cpu_celsius=celsius, network_in=150_000, network_out=50_000, network_errors=errors,
            booted_at=booted))
        health = monitoring.current_health()
        load, network = health.tile("load"), health.tile("network")
        assert (load.status, load.detail, network.status, network.detail) == expected
        assert load.summary == f"CPU 12%, memory 30%, CPU {celsius:.0f} °C"
        assert network.summary == "In 1.2 Mbit/s, out 400.0 kbit/s"

    alert = monitoring.MonitorAlert(name="Overheating", severity="critical", summary="GPU at 95 C.")
    monkeypatch.setattr(ShopMonitor, "reading", monitoring.Reading(95.0, 30.0, (alert,)))
    health = monitoring.current_health()
    assert (health.tile("load").status, health.tile("alerts").status, health.overall) == (
        "attention", "problem", "problem")
    assert health.alerts == [alert]

    # A provider's own error stays in the server log.
    monkeypatch.setattr(ShopMonitor, "reading", RuntimeError("password=secret"))
    tile = monitoring.current_health().tile("load")
    assert (tile.status, tile.detail) == ("unavailable", "See the Open ERP server log.")

    monkeypatch.setenv("OPEN_ERP_MONITORING", "missing")
    health = monitoring.current_health()
    assert health.tile("load").detail == (
        'No monitoring provider named "missing" is installed. Check OPEN_ERP_MONITORING.')
    assert (health.tile("alerts").status, statuses(health)["database"]) == ("unavailable", "ok")


@contextmanager
def prometheus(alerts, refused=()):
    queries = []

    class Prometheus(BaseHTTPRequestHandler):
        def do_GET(self):
            address = urlsplit(self.path)
            code = 200
            if address.path == "/api/v1/query":
                query = parse_qs(address.query)["query"][0]
                queries.append(query)
                answers = {**PROMETHEUS_ANSWERS,
                           "node_boot_time_seconds": str((datetime.now(timezone.utc) - UP_FOR).timestamp())}
                value = next(answer for name, answer in answers.items() if name in query)
                data = {"resultType": "vector", "result": [{"metric": {}, "value": [1767225600, value]}]}
            else:
                data = {"alerts": alerts}
            answer = {"status": "success", "data": data}
            if address.path == "/api/v1/query" and any(name in query for name in refused):
                code, answer = 422, {"status": "error", "errorType": "execution",
                                     "error": "vector cannot contain metrics with the same labelset"}
            body = json.dumps(answer).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_arguments):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Prometheus)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", queries
    finally:
        server.shutdown()
        server.server_close()


def test_prometheus_readings_and_firing_alerts_for_this_server(monkeypatch, auth_database):
    alerts = [
        {"state": "firing", "activeAt": "2026-01-02T03:04:05.123456789Z",
         "labels": {"alertname": "DiskAlmostFull", "severity": "critical", "instance": THIS_SERVER},
         "annotations": {"summary": "Disk nearly full.\x07"}},
        {"state": "firing", "activeAt": "0001-01-01T00:00:00Z",
         "labels": {"alertname": "HighCpu", "instance": THIS_SERVER}, "annotations": {}},
        {"state": "firing", "labels": {"alertname": "OtherServer", "instance": "192.168.1.51:9100"}},
        {"state": "pending", "labels": {"alertname": "NotYet", "instance": THIS_SERVER}},
    ]
    monkeypatch.setenv("OPEN_ERP_MONITORING", "prometheus")
    monkeypatch.setenv("OPEN_ERP_PROMETHEUS_INSTANCE", THIS_SERVER)
    with prometheus(alerts) as (url, queries):
        monkeypatch.setenv("OPEN_ERP_PROMETHEUS_URL", url)
        health = monitoring.current_health()

    assert health.source == "Prometheus on this server"
    assert len(queries) == 7 and all(f'instance="{THIS_SERVER}"' in query for query in queries)
    load, network = health.tile("load"), health.tile("network")
    assert (load.status, load.summary, load.detail) == (
        "attention", "CPU 42%, memory 94%, CPU 54 °C", "Server up 2 days 5 h.")
    assert (network.status, network.summary, network.detail) == (
        "attention", "In 1.2 Mbit/s, out 400.0 kbit/s", "2 errors in the last hour.")
    assert [(alert.name, alert.severity, alert.summary, alert.since) for alert in health.alerts] == [
        ("DiskAlmostFull", "critical", "Disk nearly full.", datetime(2026, 1, 2, 3, 4, 5, 123456, timezone.utc)),
        ("HighCpu", "warning", "HighCpu", None),
    ]
    assert (health.tile("alerts").status, health.tile("alerts").summary, health.overall) == (
        "problem", "2 firing.", "problem")

    # Prometheus has stopped: its tiles say so, and Open ERP's own checks still answer.
    health = monitoring.current_health()
    assert (health.tile("load").status, health.tile("load").detail) == (
        "unavailable", f"Prometheus did not answer at {url}.")
    assert (health.tile("network").status, health.tile("alerts").status, statuses(health)["service"]) == (
        "unavailable", "unavailable", "ok")


def test_a_refused_extra_reading_leaves_the_others(monkeypatch, auth_database):
    monkeypatch.setenv("OPEN_ERP_MONITORING", "prometheus")
    with prometheus([], refused=("node_hwmon", "errs_total")) as (url, queries):
        monkeypatch.setenv("OPEN_ERP_PROMETHEUS_URL", url)
        health = monitoring.current_health()

    assert sum("errs_total" in query for query in queries) == 1
    assert not any("__name__" in query for query in queries)
    load, network = health.tile("load"), health.tile("network")
    assert (load.status, load.summary, load.detail) == ("attention", "CPU 42%, memory 94%", "Server up 2 days 5 h.")
    assert (network.status, network.summary, network.detail) == ("ok", "In 1.2 Mbit/s, out 400.0 kbit/s", "")
    assert (health.tile("alerts").status, health.tile("alerts").summary) == ("ok", "None firing.")


def test_disk_space_levels_and_a_failed_check(monkeypatch, auth_database):
    gigabyte = 1024 ** 3
    for free, expected in ((4, "problem"), (8, "attention"), (50, "ok")):
        usage = SimpleNamespace(total=100 * gigabyte, used=(100 - free) * gigabyte, free=free * gigabyte)
        monkeypatch.setattr(monitoring.shutil, "disk_usage", lambda _folder, usage=usage: usage)
        tile = monitoring.current_health().tile("disk")
        assert (tile.status, tile.summary) == (expected, f"{free:.1f} GB free of 100.0 GB ({free}%).")

    def broken(_folder):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(monitoring.shutil, "disk_usage", broken)
    health = monitoring.current_health()
    assert (health.tile("disk").status, health.tile("disk").summary) == ("unavailable", "This check failed.")
    assert statuses(health)["database"] == "ok"


def test_certificates_are_checked_as_a_desktop_checks_them(tmp_path, monkeypatch, auth_database):
    certificates = make_certificates(tmp_path)
    monkeypatch.setenv("OPEN_ERP_PILOT_HOST", "127.0.0.1")
    monkeypatch.setenv("OPEN_ERP_BIND_ADDRESS", "0.0.0.0")
    monkeypatch.setenv("OPEN_ERP_CA_CERTIFICATE", str(certificates.authority))
    with serving(FastAPI(), certificate=certificates.server) as url:
        monkeypatch.setenv("OPEN_ERP_PORT", str(urlsplit(url).port))
        tile = monitoring.current_health().tile("certificates")
        # The test certificates last 30 days, inside the 60-day renewal warning.
        assert (tile.status, tile.summary) == ("attention", "Valid for 29 more days.")
        assert tile.time is not None and tile.time_label.startswith("The ")

    with serving(FastAPI(), certificate=certificates.other_server) as url:
        monkeypatch.setenv("OPEN_ERP_PORT", str(urlsplit(url).port))
        tile = monitoring.current_health().tile("certificates")
        assert (tile.status, tile.summary) == ("problem", "Desktops cannot verify the server certificate.")
