"""Shared BLS CPI-U annual averages, not seasonally adjusted (1982-84 = 100).

The values live in the shared Open ERP database so every PC uses the same table and only an
administrator refreshes it. The bundled table seeds an empty database once.
"""

from calendar import monthrange
from datetime import date, datetime, timezone
import json
import logging
import math
from pathlib import Path
import time
from urllib.request import Request, urlopen

from . import desktop_api
from .database import DatabaseError, begin_write, open_connection, schema_setup


CPI_SOURCE = "BLS CPI-U, U.S. city average, all items, not seasonally adjusted"
UPDATE_TITLE = "Update CPI Data"
UPDATE_LABEL = "Update CPI Data..."
CPI_SOURCE_URL = (
    "https://api.bls.gov/publicAPI/v2/timeseries/data/CUUR0000SA0"
)
# BLS series CUUR0000SA0, annual-average period M13; verified 2026-10-15.
CPI_ANNUAL = dict(zip(range(2000, 2026), (
    172.2, 177.1, 179.9, 184.0, 188.9, 195.3, 201.6, 207.342, 215.303, 214.537,
    218.056, 224.939, 229.594, 232.957, 236.736, 237.017, 240.007, 245.120,
    251.107, 255.657, 258.811, 270.970, 292.655, 304.702, 313.689, 321.943,
)))
_BUNDLED_CPI = CPI_ANNUAL.copy()
_BUNDLED_AS_OF = "2026-10-15"
_logger = logging.getLogger(__name__)
MAX_RESPONSE_BYTES = 1024 * 1024

CPI_TABLE = "cpi_annual"
CPI_STATE_TABLE = "cpi_update_state"
CPI_TABLES = (CPI_TABLE, CPI_STATE_TABLE)
BUNDLED_SOURCE = "bundled"
BLS_SOURCE = "BLS"
# Other PCs' administrator updates are picked up at most this often while a calculation runs.
REFRESH_SECONDS = 5.0
_refresh_state: tuple[float, bool] | None = None


def _annual_values(payload: object) -> dict[int, float]:
    if not isinstance(payload, dict) or not payload:
        raise ValueError("CPI data must be a nonempty year/value mapping.")
    result = {}
    for year, value in payload.items():
        if not isinstance(year, str) or len(year) != 4 or not year.isascii() or not year.isdigit():
            raise ValueError("Invalid CPI year.")
        if isinstance(value, bool) or not isinstance(value, (float, int, str)):
            raise ValueError(f"Invalid CPI value for {year}.")
        number = float(value)
        if not math.isfinite(number) or number <= 0:
            raise ValueError(f"CPI for {year} must be finite and positive.")
        result[int(year)] = number
    return result


def quarterly_due(previous: datetime, now: datetime) -> bool:
    if now < previous:
        return True
    month = previous.month - 1 + 3
    year, month = previous.year + month // 12, month % 12 + 1
    due = previous.replace(year=year, month=month, day=min(previous.day, monthrange(year, month)[1]))
    return now >= due


@schema_setup
def ensure_schema(connection) -> None:
    connection.execute(f"""
        CREATE TABLE IF NOT EXISTS {CPI_TABLE} (
            year INTEGER PRIMARY KEY CHECK(year BETWEEN 1900 AND 2999),
            value REAL NOT NULL CHECK(value > 0),
            source TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            updated_by TEXT NOT NULL DEFAULT ''
        )
    """)
    connection.execute(f"""
        CREATE TABLE IF NOT EXISTS {CPI_STATE_TABLE} (
            id INTEGER PRIMARY KEY CHECK(id = 1),
            last_attempt TEXT NOT NULL,
            last_attempt_by TEXT NOT NULL DEFAULT ''
        )
    """)
    if connection.execute(f"SELECT 1 FROM {CPI_TABLE} LIMIT 1").fetchone() is None:
        connection.executemany(
            f"INSERT INTO {CPI_TABLE}(year, value, source, updated_at) VALUES (?, ?, ?, ?)",
            [(year, value, BUNDLED_SOURCE, _BUNDLED_AS_OF) for year, value in _BUNDLED_CPI.items()],
        )


def read_cpi(connection) -> dict[int, float]:
    rows = connection.execute(f"SELECT year, value FROM {CPI_TABLE} ORDER BY year").fetchall()
    if not rows:
        raise ValueError("The shared CPI table is empty.")
    return _annual_values({str(row[0]): row[1] for row in rows})


def _parse_attempt(text: object) -> datetime:
    if not isinstance(text, str):
        raise ValueError("Invalid CPI check timestamp.")
    attempt = datetime.fromisoformat(text)
    if attempt.tzinfo is None:
        raise ValueError("CPI check timestamp has no time zone.")
    return attempt


def validate_restored_cpi(connection) -> None:
    read_cpi(connection)
    row = connection.execute(f"SELECT last_attempt FROM {CPI_STATE_TABLE} WHERE id = 1").fetchone()
    if row is not None:
        _parse_attempt(row[0])


def _publish(values: dict[int, float]) -> None:
    """Keep the exported dictionary identity so every consumer sees the new values."""
    global _refresh_state
    CPI_ANNUAL.clear()
    CPI_ANNUAL.update(values)
    _refresh_state = (time.monotonic(), True)


def refresh_cpi(database_path: str | Path | None = None, *, force: bool = False) -> bool:
    """Reload ``CPI_ANNUAL`` from the shared database; a failure keeps the values already loaded."""
    global _refresh_state
    if not force and _refresh_state is not None and time.monotonic() - _refresh_state[0] < REFRESH_SECONDS:
        return _refresh_state[1]
    try:
        client = desktop_api.current()
        if client is not None and database_path is None:
            values = _annual_values(client.cpi_values())
        else:
            with open_connection(database_path) as connection:
                ensure_schema(connection)
                values = read_cpi(connection)
    except (DatabaseError, OSError, ValueError) as error:
        _logger.warning("Could not load shared CPI data; retaining existing CPI values: %s", error)
        _refresh_state = (time.monotonic(), False)
        return False
    _publish(values)
    return True


def claim_cpi_check(now: datetime, *, manual: bool, updated_by: str = "",
                    database_path: str | Path | None = None) -> bool:
    """Record this attempt unless another PC already checked within the quarter.

    The check and the write share one transaction, so two PCs cannot both claim the same quarter.
    """
    client = desktop_api.current()
    if client is not None and database_path is None:
        return client.claim_cpi_check(manual, updated_by)
    with open_connection(database_path) as connection:
        ensure_schema(connection)
        begin_write(connection)
        row = connection.execute(f"SELECT last_attempt FROM {CPI_STATE_TABLE} WHERE id = 1").fetchone()
        previous = None
        if row is not None:
            try:
                previous = _parse_attempt(row[0])
            except ValueError as error:
                _logger.warning("Could not read CPI check state: %s", error)
        if not manual and previous is not None and not quarterly_due(previous, now):
            return False
        connection.execute(
            f"INSERT INTO {CPI_STATE_TABLE}(id, last_attempt, last_attempt_by) VALUES (1, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET last_attempt = excluded.last_attempt, "
            "last_attempt_by = excluded.last_attempt_by",
            (now.isoformat(), updated_by),
        )
    return True


def fetch_annual_cpi(today: date | None = None) -> dict[int, float]:
    today = today or date.today()
    end = today.year - 1
    start = max(2000, end - 9)
    url = (
        f"{CPI_SOURCE_URL}?startyear={start}&endyear={end}&annualaverage=true"
    )
    request = Request(url, headers={"User-Agent": "Open-ERP-CPI", "Accept": "application/json"})
    with urlopen(request, timeout=15) as response:
        content = response.read(MAX_RESPONSE_BYTES + 1)
    if len(content) > MAX_RESPONSE_BYTES:
        raise ValueError("BLS CPI response exceeded the size limit.")
    payload = json.loads(content)
    if not isinstance(payload, dict) or payload.get("status") != "REQUEST_SUCCEEDED":
        raise ValueError(f"BLS CPI request failed: {payload.get('message') if isinstance(payload, dict) else payload}")
    results = payload.get("Results")
    series = results.get("series") if isinstance(results, dict) else None
    if (not isinstance(series, list) or len(series) != 1 or not isinstance(series[0], dict)
            or series[0].get("seriesID") != "CUUR0000SA0"):
        raise ValueError("BLS returned an unexpected CPI series.")
    records = series[0].get("data")
    if not isinstance(records, list):
        raise ValueError("BLS CPI response has no data list.")
    annual = {}
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("Invalid BLS CPI record.")
        if record.get("period") != "M13":
            continue
        year_text = record.get("year")
        if not isinstance(year_text, str):
            raise ValueError("BLS annual CPI record has an invalid year.")
        values = _annual_values({year_text: record.get("value")})
        year, value = next(iter(values.items()))
        if not start <= year <= end or year in annual:
            raise ValueError("BLS returned an out-of-range or duplicate annual CPI year.")
        annual[year] = value
    if not annual or any(year not in annual for year in range(start, end)):
        raise ValueError("BLS response is missing expected completed-year annual averages.")
    return annual


def save_cpi_update(values: dict[int, float], now: datetime | None = None, *,
                    database_path: str | Path | None = None, updated_by: str = "") -> None:
    now = now or datetime.now(timezone.utc)
    validated = _annual_values({str(year): value for year, value in values.items()})
    if any(year >= now.year for year in validated):
        raise ValueError("Only completed-year annual CPI may be saved.")
    client = desktop_api.current()
    if client is not None and database_path is None:
        _publish(_annual_values(client.save_cpi(validated, updated_by)))
        return
    with open_connection(database_path) as connection:
        ensure_schema(connection)
        begin_write(connection)
        connection.executemany(
            f"INSERT INTO {CPI_TABLE}(year, value, source, updated_at, updated_by) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(year) DO UPDATE SET value = excluded.value, source = excluded.source, "
            "updated_at = excluded.updated_at, updated_by = excluded.updated_by",
            [(year, value, BLS_SOURCE, now.isoformat(), updated_by) for year, value in validated.items()],
        )
        merged = read_cpi(connection)
    _publish(merged)


def dollar_base_year(today: date) -> int:
    # Every inflation-adjusted calculation starts here, so it also picks up updates other PCs saved.
    refresh_cpi()
    year = today.year - 1
    if year not in CPI_ANNUAL:
        raise ValueError(
            f"CPI-U annual average for {year} is unavailable. Ask an administrator to use "
            "Update CPI Data, or select nominal dollars."
        )
    return year


def inflation_factor(year: int, base_year: int) -> float:
    for required in (base_year, year):
        if required not in CPI_ANNUAL:
            raise ValueError(
                f"CPI-U annual average for {required} is unavailable "
                f"(available coverage {min(CPI_ANNUAL)}-{max(CPI_ANNUAL)}). "
                "Choose covered fit years or nominal dollars."
            )
    return CPI_ANNUAL[base_year] / CPI_ANNUAL[year]
