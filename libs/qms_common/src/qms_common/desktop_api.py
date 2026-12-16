"""Shared desktop helpers use the Tk thread's client, never the loopback server's workers."""

from __future__ import annotations

from threading import local
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from erp_api.client import ApiClient

_state = local()


def configure(client: ApiClient | None) -> None:
    _state.client = client


def current() -> ApiClient | None:
    return getattr(_state, "client", None)
