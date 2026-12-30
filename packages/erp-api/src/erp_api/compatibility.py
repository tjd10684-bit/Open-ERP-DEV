"""The API contract number: which clients and servers can work together.

Raise CONTRACT when a client starts relying on a request, field or rule that older servers lack.
Raise OLDEST_CLIENT_CONTRACT as well when the server stops accepting what older clients send.
Screen-only changes, math a client does for display, and server fixes leave both alone.
tests/test_api_contract.py fails when the server's routes or fields change, as a reminder to decide.

Every client sends its contract number in CONTRACT_HEADER; a client that sends none counts as
contract 1 (Open ERP desktops up to 0.4.8). Before signing in, a client reads both numbers from
COMPATIBILITY_PATH, so it can tell its user which side to update instead of failing mid-task.
A desktop also names its release in RELEASE_HEADER. When one newer than the server signs in with
the right password, the server still refuses it but tells its administrators which release tried.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

CONTRACT = 1
OLDEST_CLIENT_CONTRACT = 1
CONTRACT_HEADER = "X-Open-ERP-Contract"
RELEASE_HEADER = "X-Open-ERP-Release"
COMPATIBILITY_PATH = "/v1/compatibility"
_RELEASE = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,6}){0,3}")
# The two refusals, as the "error" of a 426 answer; the server's numbers come with them.
CLIENT_TOO_OLD = "client-too-old"
SERVER_TOO_OLD = "server-too-old"


@dataclass(frozen=True)
class ServerContract:
    contract: int
    oldest_client_contract: int


# What servers from before the compatibility check accept.
FIRST_CONTRACT = ServerContract(1, 1)


def mismatch(client_contract: int, server: ServerContract) -> str | None:
    """CLIENT_TOO_OLD or SERVER_TOO_OLD when this client cannot work with this server, else None."""
    if client_contract < server.oldest_client_contract:
        return CLIENT_TOO_OLD
    if client_contract > server.contract:
        return SERVER_TOO_OLD
    return None


def parse_contract(value: str | None) -> int:
    """A contract header's number; ValueError unless it is a plain whole number. No header means 1."""
    if value is None:
        return 1
    if not (value.isascii() and value.isdigit() and len(value) <= 9):
        raise ValueError(f"{CONTRACT_HEADER} must be a whole number.")
    return int(value)


def release_key(value: str | None) -> tuple[int, ...] | None:
    """A release number such as 0.5.0 as numbers to compare, or None unless it is one."""
    if value is None or not _RELEASE.fullmatch(value):
        return None
    return tuple(int(part) for part in value.split("."))
