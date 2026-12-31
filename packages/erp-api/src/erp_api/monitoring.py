"""Server Health for setup administrators: Open ERP's own checks plus an optional monitoring provider.

Open ERP checks its service, database, backups, disk space, certificates and signed-in PCs itself.
CPU, memory, CPU temperature, network traffic, server uptime and alert rules come from the provider named by
OPEN_ERP_MONITORING on the server:

* ``none`` (the default): those tiles say "Not set up".
* ``prometheus``: Prometheus and its node exporter, on the server and listening on 127.0.0.1 only
  (packaging/linux/prometheus.yml). OPEN_ERP_PROMETHEUS_URL points at a separate monitoring server
  instead, and OPEN_ERP_PROMETHEUS_INSTANCE picks this server out of the several it watches.
* any other name: a shop's own module, registered under the ``open_erp.monitoring_providers``
  entry-point group. The entry point is called with no arguments and returns a MonitoringProvider.

Providers send numbers and alert names, never business data. Alerts show only in Open ERP.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from importlib import metadata
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import TYPE_CHECKING, Literal, Protocol
from urllib.parse import urlencode, urlsplit
from urllib.request import ProxyHandler, build_opener

from pydantic import AwareDatetime, BaseModel, ConfigDict

from qms_common.database import DatabaseError, get_database_target, open_connection
from qms_common.database_targets import PostgreSQLTarget
from qms_common.document_store import DocumentStoreError, current_document_root

from . import backup_status
from .compatibility import CONTRACT

if TYPE_CHECKING:
    from fastapi import APIRouter

logger = logging.getLogger(__name__)

Status = Literal["ok", "attention", "problem", "not_set_up", "unavailable", "info"]
PROVIDER_SETTING = "OPEN_ERP_MONITORING"
PROVIDER_GROUP = "open_erp.monitoring_providers"
PROMETHEUS_URL = "http://127.0.0.1:9090"
LOAD_ATTENTION = 90.0
TEMPERATURE_ATTENTION = 85.0
TEMPERATURE_PROBLEM = 95.0
# Physical network cards only: virtual ones (loopback, Tailscale, containers, bridges, VPNs) repeat traffic
# that a card also carries.
VIRTUAL_NETWORK = "lo|tailscale.*|docker.*|veth.*|br-.*|virbr.*|wg.*|tun.*|tap.*"
DISK_ATTENTION = 0.10
DISK_PROBLEM = 0.05
CERTIFICATE_ATTENTION_DAYS = 60
CERTIFICATE_PROBLEM_DAYS = 7
# A certificate changes only when the API restarts, so its expiry date is read once an hour.
CERTIFICATE_CHECK_SECONDS = 3600
FAILED_CHECK_SECONDS = 300
MAX_ALERTS = 50
# Desktops check their session every 15 seconds, so one silent for 5 minutes has gone away.
CONNECTED_MINUTES = 5
_INSTANCE = re.compile(r"[A-Za-z0-9._:\[\]-]{1,255}")
_started = datetime.now(timezone.utc)
_certificate_lock = threading.Lock()
_certificate_checks: dict[tuple[str, ...], tuple[float, tuple[datetime, datetime] | HealthTile]] = {}


class HealthTile(BaseModel):
    """One check on the board. ``time`` (with ``time_label``) is shown on the desktop's clock."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    key: str
    title: str
    status: Status
    summary: str
    detail: str = ""
    time_label: str = ""
    time: AwareDatetime | None = None


class MonitorAlert(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: str
    severity: str
    summary: str
    since: AwareDatetime | None = None

    @property
    def status(self) -> Status:
        return "problem" if self.severity.lower() in ("critical", "page") else "attention"


class ServerHealth(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    checked_at: AwareDatetime
    source: str
    tiles: list[HealthTile]
    alerts: list[MonitorAlert]

    @property
    def overall(self) -> Status:
        """problem, attention (which includes a check that could not run) or ok."""
        states = {tile.status for tile in self.tiles} | {alert.status for alert in self.alerts}
        if "problem" in states:
            return "problem"
        return "attention" if states & {"attention", "unavailable"} else "ok"

    def tile(self, key: str) -> HealthTile | None:
        return next((tile for tile in self.tiles if tile.key == key), None)


class MonitoringUnavailable(Exception):
    """The provider could not answer; the message is safe to show an administrator."""


@dataclass(frozen=True)
class Reading:
    """What a provider measured just now. None means it has no recent reading or does not measure it."""

    cpu_percent: float | None = None
    memory_percent: float | None = None
    alerts: tuple[MonitorAlert, ...] = ()
    cpu_celsius: float | None = None  # The CPU package
    network_in: float | None = None  # Bytes a second through the network cards
    network_out: float | None = None
    network_errors: float | None = None  # In the last hour
    booted_at: datetime | None = None


class MonitoringProvider(Protocol):
    description: str  # Where readings come from, such as "Prometheus on this server"

    def read(self) -> Reading:
        """Raise MonitoringUnavailable when the provider cannot answer."""


def _text(value: object, limit: int = 200) -> str:
    if not isinstance(value, str):
        return ""
    return "".join(character for character in value if character.isprintable()).strip()[:limit]


class PrometheusProvider:
    def __init__(self, url: str = PROMETHEUS_URL, instance: str | None = None, *, timeout: float = 3) -> None:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.query or parts.fragment:
            raise MonitoringUnavailable("Set OPEN_ERP_PROMETHEUS_URL to Prometheus's address, such as "
                                        f"{PROMETHEUS_URL}.")
        if instance is not None and not _INSTANCE.fullmatch(instance):
            raise MonitoringUnavailable("Set OPEN_ERP_PROMETHEUS_INSTANCE to this server's node exporter "
                                        "address, such as 192.168.1.50:9100.")
        self.url = url.rstrip("/")
        self.instance = instance
        self.timeout = timeout
        on_server = parts.hostname in ("127.0.0.1", "localhost", "::1")
        self.description = "Prometheus on this server" if on_server else f"Prometheus at {parts.hostname}"
        # Never through a proxy: the readings stay between this server and its monitor.
        self._opener = build_opener(ProxyHandler({}))

    @classmethod
    def from_environment(cls) -> PrometheusProvider:
        return cls(os.environ.get("OPEN_ERP_PROMETHEUS_URL", "").strip() or PROMETHEUS_URL,
                   os.environ.get("OPEN_ERP_PROMETHEUS_INSTANCE", "").strip() or None)

    def _selector(self, metric: str, *matchers: str) -> str:
        found = [*matchers, *([f'instance="{self.instance}"'] if self.instance else [])]
        return f"{metric}{{{','.join(found)}}}" if found else metric

    def _get(self, path: str, query: dict[str, str] | None = None) -> dict:
        address = self.url + path + (f"?{urlencode(query)}" if query else "")
        try:
            with self._opener.open(address, timeout=self.timeout) as response:
                body = json.loads(response.read(2_000_000))
        except (OSError, ValueError) as error:
            raise MonitoringUnavailable(f"Prometheus did not answer at {self.url}.") from error
        if not isinstance(body, dict) or body.get("status") != "success" or not isinstance(body.get("data"), dict):
            raise MonitoringUnavailable("Prometheus gave an answer Open ERP does not understand.")
        return body["data"]

    def _number(self, expression: str) -> float | None:
        data = self._get("/api/v1/query", {"query": expression})
        result = data.get("result")
        if data.get("resultType") != "vector" or not isinstance(result, list) or not result:
            return None
        try:
            value = float(result[0]["value"][1])
        except (KeyError, IndexError, TypeError, ValueError) as error:
            raise MonitoringUnavailable("Prometheus gave a reading Open ERP does not understand.") from error
        return value if math.isfinite(value) else None

    def _percent(self, expression: str) -> float | None:
        value = self._number(expression)
        return None if value is None else min(max(value, 0.0), 100.0)

    def _extra(self, expression: str) -> float | None:
        """A reading beyond CPU and memory: if Prometheus refuses it, leave it out rather than hide the rest."""
        try:
            return self._number(expression)
        except MonitoringUnavailable:
            return None

    def _cpu_celsius(self) -> float | None:
        """Intel's "Package id" or AMD's Tdie; else AMD's Tctl, which some older Ryzens report with an offset."""
        temperature = self._selector("node_hwmon_temp_celsius")

        def hottest(labels: str) -> str:
            sensor = self._selector("node_hwmon_sensor_label", f'label=~"{labels}"')
            return f"max({temperature} * on(instance, chip, sensor) {sensor})"

        return self._extra(f"{hottest('Package id [0-9]+|Tdie')} or {hottest('Tctl')}")

    def read(self) -> Reading:
        idle = self._selector("node_cpu_seconds_total", 'mode="idle"')
        cpu = self._percent(f"100 * (1 - avg(rate({idle}[5m])))")
        available = self._selector("node_memory_MemAvailable_bytes")
        total = self._selector("node_memory_MemTotal_bytes")
        memory = self._percent(f"100 * (1 - sum({available}) / sum({total}))")
        cards = f'device!~"{VIRTUAL_NETWORK}"'
        received = self._extra(f"sum(rate({self._selector('node_network_receive_bytes_total', cards)}[5m]))")
        sent = self._extra(f"sum(rate({self._selector('node_network_transmit_bytes_total', cards)}[5m]))")
        # Added after summing: Prometheus 2 refuses increase() over both names at once (same labels).
        errors = self._extra(" + ".join(
            f"sum(increase({self._selector(f'node_network_{way}_errs_total', cards)}[1h]))"
            for way in ("receive", "transmit")))
        booted = self._extra(f"max({self._selector('node_boot_time_seconds')})")
        return Reading(cpu, memory, tuple(self._alerts()), cpu_celsius=self._cpu_celsius(), network_in=received,
                       network_out=sent, network_errors=errors,
                       booted_at=datetime.fromtimestamp(booted, timezone.utc) if booted and booted > 0 else None)

    def _alerts(self) -> list[MonitorAlert]:
        found = []
        items = self._get("/api/v1/alerts").get("alerts")
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict) or item.get("state") != "firing":
                continue
            labels = item.get("labels") if isinstance(item.get("labels"), dict) else {}
            notes = item.get("annotations") if isinstance(item.get("annotations"), dict) else {}
            if self.instance and labels.get("instance") not in (None, self.instance):
                continue
            name = _text(labels.get("alertname"), 100) or "Alert"
            found.append(MonitorAlert(
                name=name, severity=_text(labels.get("severity"), 20) or "warning",
                summary=_text(notes.get("summary")) or _text(notes.get("description")) or name,
                since=_since(item.get("activeAt")),
            ))
            if len(found) == MAX_ALERTS:
                break
        return found


def _since(value: object) -> datetime | None:
    try:
        moment = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    # Prometheus reports an alert that has no start time as year 1.
    return moment if moment is not None and moment.tzinfo is not None and moment.year >= 2000 else None


def configured_provider() -> MonitoringProvider | None:
    name = os.environ.get(PROVIDER_SETTING, "").strip().lower() or "none"
    if name == "none":
        return None
    if name == "prometheus":
        return PrometheusProvider.from_environment()
    for entry in metadata.entry_points(group=PROVIDER_GROUP):
        if entry.name == name:
            return entry.load()()
    raise MonitoringUnavailable(f'No monitoring provider named "{name}" is installed. Check {PROVIDER_SETTING}.')


def _reason(error: Exception) -> str:
    return str(error) if isinstance(error, MonitoringUnavailable) else "See the Open ERP server log."


def _provider_part(now: datetime) -> tuple[str, HealthTile, HealthTile, HealthTile, list[MonitorAlert]]:
    """The source, the load, network and alert tiles, and the firing alerts."""
    load, network = {"key": "load", "title": "Server load"}, {"key": "network", "title": "Network"}
    alert = {"key": "alerts", "title": "Alerts"}
    try:
        provider = configured_provider()
    except Exception as error:  # A shop's own module may fail in any way; the other checks still answer.
        logger.exception("Server Health could not start the monitoring provider")
        detail = _reason(error)
        return ("Open ERP's own checks", HealthTile(**load, status="unavailable", summary="The monitoring provider "
                "did not start.", detail=detail), HealthTile(**network, status="unavailable", summary="No reading.",
                detail=detail), HealthTile(**alert, status="unavailable", summary="Unknown.", detail=detail), [])
    if provider is None:
        return ("Open ERP's own checks",
                HealthTile(**load, status="not_set_up", summary="No monitoring provider.",
                           detail="Set up Prometheus on the server to see CPU, memory and temperature."),
                HealthTile(**network, status="not_set_up", summary="No monitoring provider.",
                           detail="Set up Prometheus on the server to see network traffic and errors."),
                HealthTile(**alert, status="not_set_up", summary="No alert rules.",
                           detail="Alert rules come with a monitoring provider."), [])
    source = _text(getattr(provider, "description", ""), 100) or "Monitoring provider"
    try:
        reading = provider.read()
        if not isinstance(reading, Reading) or not all(isinstance(item, MonitorAlert) for item in reading.alerts):
            raise MonitoringUnavailable(f"{source} returned a reading Open ERP does not understand.")
    except Exception as error:
        logger.exception("Server Health could not read %s", source)
        detail = _reason(error)
        return (source, HealthTile(**load, status="unavailable", summary="No reading.", detail=detail),
                HealthTile(**network, status="unavailable", summary="No reading.", detail=detail),
                HealthTile(**alert, status="unavailable", summary="Unknown.", detail=detail), [])
    alerts = list(reading.alerts[:MAX_ALERTS])
    if reading.cpu_percent is None or reading.memory_percent is None:
        detail = f"Check that {source} is collecting this server's readings."
        load_tile = HealthTile(**load, status="unavailable", summary="No recent CPU or memory reading.", detail=detail)
        network_tile = HealthTile(**network, status="unavailable", summary="No reading.", detail=detail)
    else:
        load_tile = _load_tile(load, reading, now)
        network_tile = _network_tile(network, reading, source)
    if alerts:
        worst = "problem" if any(item.status == "problem" for item in alerts) else "attention"
        alert_tile = HealthTile(**alert, status=worst, summary=f"{len(alerts)} firing.",
                                detail=", ".join(item.name for item in alerts[:3]))
    else:
        alert_tile = HealthTile(**alert, status="ok", summary="None firing.")
    return source, load_tile, network_tile, alert_tile, alerts


def _load_tile(base: dict, reading: Reading, now: datetime) -> HealthTile:
    """One line of detail, so the tile fits a 0.5.0 desktop's dialog: a heat warning, else the server's uptime."""
    status: Status = "attention" if max(reading.cpu_percent, reading.memory_percent) >= LOAD_ATTENTION else "ok"
    summary, detail = f"CPU {reading.cpu_percent:.0f}%, memory {reading.memory_percent:.0f}%", ""
    booted = reading.booted_at
    if isinstance(booted, datetime) and booted.tzinfo is not None and booted <= now:
        detail = f"Server up {_duration(now - booted)}."
    celsius = reading.cpu_celsius
    if celsius is not None:
        summary += f", CPU {celsius:.0f} °C"
        if celsius >= TEMPERATURE_PROBLEM:
            status, detail = "problem", "Overheating: check the fans now."
        elif celsius >= TEMPERATURE_ATTENTION:
            status, detail = "attention", "Running hot: check the fans."
    return HealthTile(**base, status=status, summary=summary, detail=detail)


def _network_tile(base: dict, reading: Reading, source: str) -> HealthTile:
    if reading.network_in is None or reading.network_out is None:
        return HealthTile(**base, status="not_set_up", summary="No network reading.",
                          detail=f"{source} does not report this server's network traffic.")
    summary = f"In {_bits(reading.network_in)}, out {_bits(reading.network_out)}"
    if reading.network_errors is None:
        return HealthTile(**base, status="ok", summary=summary)
    errors = round(reading.network_errors)
    if errors < 1:
        return HealthTile(**base, status="ok", summary=summary, detail="No errors in the last hour.")
    return HealthTile(**base, status="attention", summary=summary,
                      detail=f"{errors} error{'s' * (errors != 1)} in the last hour.")


def _bits(bytes_per_second: float) -> str:
    count = max(bytes_per_second, 0.0) * 8
    for unit in ("bit/s", "kbit/s", "Mbit/s"):
        if count < 1000:
            return f"{count:.0f} {unit}" if unit == "bit/s" else f"{count:.1f} {unit}"
        count /= 1000
    return f"{count:.1f} Gbit/s"


def _duration(span: timedelta) -> str:
    days, hours, minutes = span.days, span.seconds // 3600, span.seconds % 3600 // 60
    if days:
        return f"{days} day{'s' * (days != 1)} {hours} h"
    return f"{hours} h {minutes} min" if hours else f"{minutes} min"


def _size(count: float) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if count < 1024:
            return f"{count:.0f} {unit}" if unit == "bytes" else f"{count:.1f} {unit}"
        count /= 1024
    return f"{count:.1f} TB"


def _service_tile(now: datetime) -> HealthTile:
    return HealthTile(key="service", title="Open ERP service", status="ok", summary="Answering requests.",
                      detail=f"Up {_duration(now - _started)}, API contract {CONTRACT}.",
                      time_label="Started", time=_started)


def _database_tile() -> HealthTile:
    base = {"key": "database", "title": "Database"}
    try:
        target = get_database_target()
        with open_connection() as connection:
            if isinstance(target, PostgreSQLTarget):
                name, size = "PostgreSQL", connection.execute("SELECT pg_database_size(current_database())").fetchone()[0]
            else:
                connection.execute("SELECT 1").fetchone()
                files = (target, target.with_name(target.name + "-wal"))
                name, size = "SQLite", sum(path.stat().st_size for path in files if path.exists())
    except (DatabaseError, SQLiteError, OSError):
        logger.exception("Server Health could not reach the database")
        return HealthTile(**base, status="problem", summary="The database did not answer.",
                          detail="Check the database service and the Open ERP server log.")
    return HealthTile(**base, status="ok", summary=f"{name} answering.", detail=f"Size {_size(size)}.")


_BACKUP_WORDS = {
    "disabled": "not monitored", "verified": "verified", "failed": "failed", "missed": "missed",
    "running": "running", "queued": "queued", "retrying": "retrying", "unavailable": "unknown",
}


def _backup_tile() -> HealthTile:
    base = {"key": "backups", "title": "Backups"}
    if not isinstance(get_database_target(), PostgreSQLTarget):
        return HealthTile(**base, status="not_set_up", summary="No scheduled server backups.",
                          detail="Scheduled backups are for PostgreSQL workspaces. See Backup Settings.")
    try:
        status = backup_status.current()
    except (DatabaseError, SQLiteError, OSError, ValueError):
        logger.exception("Server Health could not read the backup status")
        return HealthTile(**base, status="unavailable", summary="Backup monitoring is not set up correctly.",
                          detail="Check /etc/open-erp/backup-status.env and the Open ERP server log.")
    states = {status.local.state, status.offsite.state}
    if states == {"disabled"}:
        return HealthTile(**base, status="not_set_up", summary="Backup monitoring is off.",
                          detail="See Backup Status.")
    level: Status = ("problem" if states & {"failed", "missed"} else "attention" if states & {"retrying", "unavailable"}
                     else "info" if states & {"running", "queued"} else "ok")
    return HealthTile(
        **base, status=level,
        summary=f"Local {_BACKUP_WORDS[status.local.state]}, off-site {_BACKUP_WORDS[status.offsite.state]}.",
        detail="Open Backup Status to retry." if level == "problem" else "",
        time_label="Last verified local backup", time=status.local.last_verified,
    )


def _disk_tile() -> HealthTile:
    base = {"key": "disk", "title": "Disk space"}
    folders: dict[str, Path] = {}
    try:
        folders["documents"] = current_document_root()
    except DocumentStoreError:
        pass
    if backups := os.environ.get("OPEN_ERP_POSTGRES_BACKUP_DIR", "").strip():
        folders["backups"] = Path(backups)
    target = get_database_target()
    if not isinstance(target, PostgreSQLTarget):
        folders["database"] = target.parent
    readings, missing = [], []
    for name, folder in folders.items():
        try:
            usage = shutil.disk_usage(folder)
        except OSError:
            missing.append(name)
            continue
        if usage.total:
            readings.append((usage.free / usage.total, name, usage))
    if not readings:
        return HealthTile(**base, status="unavailable", summary="No folders to check.",
                          detail="Set up the document folder and backups to check their disks.")
    share, name, usage = min(readings)
    level: Status = "problem" if share < DISK_PROBLEM else "attention" if share < DISK_ATTENTION or missing else "ok"
    details = [f"Fullest: the {name} folder's disk."] if len(readings) > 1 else []
    if missing:
        details.append(f"Could not check the {' and '.join(missing)} folder.")
    return HealthTile(**base, status=level, summary=f"{_size(usage.free)} free of {_size(usage.total)} ({share:.0%}).",
                      detail=" ".join(details))


def _expiry(certificate: dict) -> datetime:
    return datetime.fromtimestamp(ssl.cert_time_to_seconds(certificate["notAfter"]), timezone.utc)


def _check_certificates(address: str, port: int, host: str, authority: Path) -> tuple[datetime, datetime] | HealthTile:
    """Expiry of the certificate desktops see and of the shop authority, checked as a desktop checks them."""
    base = {"key": "certificates", "title": "Certificates"}
    try:
        context = ssl.create_default_context(cafile=str(authority))
        authority_expiry = min(_expiry(item) for item in context.get_ca_certs())
    except (OSError, ssl.SSLError, ValueError, KeyError):
        logger.exception("Server Health could not read the certificate authority %s", authority)
        return HealthTile(**base, status="unavailable", summary="Cannot read the shop certificate authority.",
                          detail="Check OPEN_ERP_CA_CERTIFICATE.")
    try:
        with socket.create_connection((address, port), timeout=3) as raw:
            with context.wrap_socket(raw, server_hostname=host) as tls:
                server_expiry = _expiry(tls.getpeercert())
    except ssl.SSLCertVerificationError as error:
        expired = error.verify_code == 10  # X509_V_ERR_CERT_HAS_EXPIRED
        return HealthTile(**base, status="problem",
                          summary="The server certificate has expired." if expired
                          else "Desktops cannot verify the server certificate.",
                          detail="Make a new one with make-certificates.sh." if expired
                          else _text(error.verify_message) or "Check the certificate files.")
    except (OSError, ssl.SSLError, ValueError, KeyError):
        logger.exception("Server Health could not check the server certificate")
        return HealthTile(**base, status="unavailable", summary="Could not check the server certificate.",
                          detail=f"No HTTPS answer from {host}:{port}.")
    return server_expiry, authority_expiry


def _certificate_tile(now: datetime) -> HealthTile:
    base = {"key": "certificates", "title": "Certificates"}
    host = os.environ.get("OPEN_ERP_PILOT_HOST", "").strip()
    bind = os.environ.get("OPEN_ERP_BIND_ADDRESS", "").strip()
    port = os.environ.get("OPEN_ERP_PORT", "").strip()
    if not (host and bind and port.isdigit()):
        return HealthTile(**base, status="not_set_up", summary="Not checked.",
                          detail="This server has no HTTPS address settings in api.env.")
    from .server_pilot import DEFAULT_CERTIFICATE_AUTHORITY  # server_pilot registers this module

    authority = Path(os.environ.get("OPEN_ERP_CA_CERTIFICATE", "").strip() or DEFAULT_CERTIFICATE_AUTHORITY)
    address = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(bind, bind)
    key = (address, port, host, str(authority))
    with _certificate_lock:
        checked = _certificate_checks.get(key)
        wait = CERTIFICATE_CHECK_SECONDS if checked and isinstance(checked[1], tuple) else FAILED_CHECK_SECONDS
        if checked is None or time.monotonic() - checked[0] > wait:
            checked = _certificate_checks[key] = (time.monotonic(), _check_certificates(address, int(port), host, authority))
    if isinstance(checked[1], HealthTile):
        return checked[1]
    server_expiry, authority_expiry = checked[1]
    expiry = min(server_expiry, authority_expiry)
    days = (expiry - now).days
    first = "server certificate" if server_expiry <= authority_expiry else "shop certificate authority"
    level: Status = ("problem" if days <= CERTIFICATE_PROBLEM_DAYS else
                     "attention" if days <= CERTIFICATE_ATTENTION_DAYS else "ok")
    return HealthTile(
        **base, status=level, summary="Expired." if expiry <= now else f"Valid for {days} more days.",
        detail=f"Renew the {first} with make-certificates.sh." if level != "ok" else "Checked as a desktop checks them.",
        time_label=f"The {first} expires", time=expiry,
    )


def _devices_tile(now: datetime) -> HealthTile:
    from . import accounts  # Server only: the desktop reads this module for its models.

    base = {"key": "devices", "title": "Connected devices"}
    try:
        connected, silent = accounts.session_activity(now, now - timedelta(minutes=CONNECTED_MINUTES))
    except (DatabaseError, SQLiteError):
        logger.exception("Server Health could not count signed-in PCs")
        return HealthTile(**base, status="unavailable", summary="Unknown.", detail="The database did not answer.")
    summary = f"{connected} connected" + (f", {silent} not responding" if silent else "") + "."
    return HealthTile(**base, status="info", summary=summary,
                      detail=f"Not responding: signed in, but no contact for {CONNECTED_MINUTES} minutes.")


def _safely(key: str, title: str, check) -> HealthTile:
    try:
        return check()
    except Exception:  # One broken check must not hide the rest of the board.
        logger.exception("Server Health check %s failed", key)
        return HealthTile(key=key, title=title, status="unavailable", summary="This check failed.",
                          detail="See the Open ERP server log.")


def current_health() -> ServerHealth:
    now = datetime.now(timezone.utc)
    source, load, network, alerts_tile, alerts = _provider_part(now)
    tiles = [
        _service_tile(now), _safely("database", "Database", _database_tile),
        _safely("backups", "Backups", _backup_tile), load, network, alerts_tile,
        _safely("disk", "Disk space", _disk_tile),
        _safely("certificates", "Certificates", lambda: _certificate_tile(now)),
        _safely("devices", "Connected devices", lambda: _devices_tile(now)),
    ]
    return ServerHealth(checked_at=now, source=source, tiles=tiles, alerts=alerts)


def register(router: APIRouter) -> None:
    """On the setup administrators' router (server_pilot.register_setup)."""
    global _started
    _started = datetime.now(timezone.utc)

    @router.get("/v1/monitoring/health")
    def health() -> ServerHealth:
        return current_health()
