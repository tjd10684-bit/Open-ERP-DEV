"""The shop's own name, address, contact details and logo, printed on every PDF report.

Stored in the shared database (one row in ``company_profile``) so every computer prints the
same letterhead, and recovery snapshots carry it. Nothing about a specific company is built in:
a new database prints reports with no letterhead until Database > Company Profile is filled in.
"""

from __future__ import annotations

import base64
import binascii
import logging
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from . import desktop_api
from .database import Connection, DatabaseTarget, begin_write, open_connection, schema_setup, table_columns, table_exists

logger = logging.getLogger(__name__)
MAX_LOGO_BYTES = 5 * 1024 * 1024
APPLICATION_ICON_SIZE = 256
DEFAULT_COMPANY_COLOR = "#D71920"
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_JPEG_SIGNATURE = b"\xff\xd8\xff"


@dataclass
class CompanyProfile:
    name: str = ""
    address: str = ""
    phone: str = ""
    email: str = ""
    logo: bytes = b""
    report_color: str = DEFAULT_COMPANY_COLOR
    packing_label_mode: str = "Color"
    application_icon: bytes = b""

    def validate_print_settings(self) -> None:
        if not re.fullmatch(r"#[0-9A-Fa-f]{6}", self.report_color):
            raise ValueError("Company Color must be a six-digit hex color, such as #D71920.")
        if self.packing_label_mode not in ("Color", "Monochrome"):
            raise ValueError("Packing label mode must be Color or Monochrome.")

    @property
    def header_text_color(self) -> str:
        """Choose black or white for the greater contrast against the company color."""
        self.validate_print_settings()
        channels = [int(self.report_color[index:index + 2], 16) / 255 for index in (1, 3, 5)]
        linear = [value / 12.92 if value <= .04045 else ((value + .055) / 1.055) ** 2.4
                  for value in channels]
        luminance = sum(value * weight for value, weight in zip(linear, (.2126, .7152, .0722)))
        return "#000000" if (luminance + .05) / .05 >= 1.05 / (luminance + .05) else "#FFFFFF"

    @property
    def address_lines(self) -> list[str]:
        return [line.strip() for line in self.address.splitlines() if line.strip()]

    @property
    def letterhead_lines(self) -> list[str]:
        """Name, address, phone and email, skipping blanks (plain text, not escaped)."""
        return [line for line in (self.name.strip(), *self.address_lines, self.phone.strip(), self.email.strip()) if line]

    @property
    def author(self) -> str:
        """PDF author metadata: the company name, or a neutral fallback."""
        return self.name.strip() or "Open ERP"


@schema_setup
def ensure_schema(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS company_profile (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            name TEXT NOT NULL DEFAULT '',
            address TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            email TEXT NOT NULL DEFAULT '',
            logo TEXT NOT NULL DEFAULT ''
        )"""
    )
    columns = table_columns(connection, "company_profile")
    if "report_color" not in columns:
        connection.execute(
            "ALTER TABLE company_profile ADD COLUMN report_color TEXT NOT NULL DEFAULT '#D71920'"
        )
    if "packing_label_mode" not in columns:
        connection.execute(
            "ALTER TABLE company_profile ADD COLUMN packing_label_mode TEXT NOT NULL DEFAULT 'Color'"
        )
    if "application_icon" not in columns:
        connection.execute("ALTER TABLE company_profile ADD COLUMN application_icon TEXT NOT NULL DEFAULT ''")


def validate_application_icon(data: bytes) -> None:
    if not data:
        return
    from PIL import Image

    if len(data) > MAX_LOGO_BYTES:
        raise ValueError("The application icon is too large. Create it with the icon crop tool.")
    try:
        with Image.open(BytesIO(data)) as image:
            if image.format != "PNG" or image.size != (APPLICATION_ICON_SIZE, APPLICATION_ICON_SIZE):
                raise ValueError("The application icon must be a 256 x 256 PNG. Use the icon crop tool.")
            image.load()
    except (OSError, Image.DecompressionBombError) as error:
        raise ValueError("The application icon is not a readable PNG image.") from error


def _decode_application_icon(text: str) -> bytes:
    if not text:
        return b""
    try:
        data = base64.b64decode(text.encode("ascii"), validate=True)
        validate_application_icon(data)
        return data
    except (binascii.Error, UnicodeEncodeError, ValueError) as error:
        logger.warning("Could not load the company application icon; using the default icon: %s", error)
        return b""


def _decode_logo(text: str) -> bytes:
    if not text:
        return b""
    try:
        data = base64.b64decode(text.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError):
        return b""
    return data if logo_kind(data) else b""


def logo_kind(data: bytes) -> str | None:
    """``"PNG"`` or ``"JPEG"`` for a supported image, otherwise None."""
    if data.startswith(_PNG_SIGNATURE):
        return "PNG"
    if data.startswith(_JPEG_SIGNATURE):
        return "JPEG"
    return None


def read_logo_file(path: str | Path) -> bytes:
    """Read and check a logo image chosen by the user."""
    try:
        data = Path(path).read_bytes()
    except OSError as error:
        raise ValueError(f"Could not read the logo file: {error}") from error
    if not logo_kind(data):
        raise ValueError("The logo must be a PNG or JPEG image.")
    if len(data) > MAX_LOGO_BYTES:
        raise ValueError(f"The logo must be smaller than {MAX_LOGO_BYTES // (1024 * 1024)} MB.")
    return data


def load_company_profile(database_path: str | Path | None = None, *, strict: bool = False) -> CompanyProfile:
    """The saved profile, or a blank one when no database or profile is available.

    Reports still print without a letterhead rather than failing when the database is offline.
    """
    client = desktop_api.current()
    if client is not None and database_path is None:
        return client.company_profile()
    try:
        with open_connection(database_path) as connection:
            exists = table_exists(connection, "company_profile")
            row = connection.execute(
                "SELECT * FROM company_profile WHERE id = 1"
            ).fetchone() if exists else None
    except (RuntimeError, OSError):
        if strict:
            raise
        return CompanyProfile()
    if row is None:
        return CompanyProfile()
    profile = CompanyProfile(
        name=row["name"], address=row["address"], phone=row["phone"], email=row["email"],
        logo=_decode_logo(row["logo"]),
        report_color=row["report_color"] if "report_color" in row.keys() else DEFAULT_COMPANY_COLOR,
        packing_label_mode=row["packing_label_mode"] if "packing_label_mode" in row.keys() else "Color",
        application_icon=_decode_application_icon(row["application_icon"]) if "application_icon" in row.keys() else b"",
    )
    profile.validate_print_settings()
    return profile


def save_company_profile(
    profile: CompanyProfile, database_path: str | DatabaseTarget | None = None,
    *, before_commit: Callable[[Connection], None] | None = None,
) -> None:
    profile.validate_print_settings()
    validate_application_icon(profile.application_icon)
    if profile.logo and not logo_kind(profile.logo):
        raise ValueError("The logo must be a PNG or JPEG image.")
    if len(profile.logo) > MAX_LOGO_BYTES:
        raise ValueError(f"The logo must be smaller than {MAX_LOGO_BYTES // (1024 * 1024)} MB.")
    client = desktop_api.current()
    if client is not None and database_path is None and before_commit is None:
        client.save_company_profile(profile)
        return
    values = (
        profile.name.strip(), profile.address.strip(), profile.phone.strip(), profile.email.strip(),
        base64.b64encode(profile.logo).decode("ascii") if profile.logo else "",
        profile.report_color.upper(), profile.packing_label_mode,
        base64.b64encode(profile.application_icon).decode("ascii") if profile.application_icon else "",
    )
    with open_connection(database_path) as connection:
        ensure_schema(connection)
        begin_write(connection)
        connection.execute(
            """INSERT INTO company_profile
                (id, name, address, phone, email, logo, report_color, packing_label_mode, application_icon)
            VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET name = excluded.name, address = excluded.address,
                phone = excluded.phone, email = excluded.email, logo = excluded.logo,
                report_color = excluded.report_color, packing_label_mode = excluded.packing_label_mode,
                application_icon = excluded.application_icon""",
            values,
        )
        if before_commit is not None:
            before_commit(connection)


def logo_flowable(profile: CompanyProfile, width: float, height: float):
    """A reportlab Image of the logo fitted inside ``width`` x ``height``, or ``""`` if none."""
    if not profile.logo:
        return ""
    from reportlab.platypus import Image

    try:
        return Image(BytesIO(profile.logo), width=width, height=height, kind="proportional")
    except (OSError, ValueError):
        return ""


def markup(text: str) -> str:
    """Escape text for a reportlab Paragraph."""
    return escape(text)
