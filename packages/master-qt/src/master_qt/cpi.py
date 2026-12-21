"""Shared Qt CPI updates and the quarterly startup check."""

from datetime import datetime, timezone
from http.client import HTTPException
import logging
from threading import Lock

from PySide6.QtCore import QObject, QTimer, Signal

from erp_api.client import ApiClient
from qms_common import inflation

from .requests import RequestOwner, api_context

logger = logging.getLogger(__name__)
_update_lock = Lock()


def update_cpi(client: ApiClient, actor: str, *, manual: bool) -> int | None:
    if not _update_lock.acquire(blocking=False):
        if manual:
            raise RuntimeError("A CPI update is already in progress.")
        return None
    try:
        with api_context(client):
            if not inflation.claim_cpi_check(datetime.now(timezone.utc), manual=manual, updated_by=actor):
                if manual:
                    raise RuntimeError("Could not start the CPI data update.")
                return None
            try:
                annual = inflation.fetch_annual_cpi()
            except HTTPException as error:
                raise RuntimeError(f"Could not download CPI data: {error}") from error
            inflation.save_cpi_update(annual, updated_by=actor)
            return max(annual)
    finally:
        _update_lock.release()


class CPIStartup(RequestOwner, QObject):
    updated = Signal()

    def __init__(self, parent: QObject, client: ApiClient | None, actor: str, *, allowed: bool) -> None:
        super().__init__(parent)
        self.client = client
        self.actor = actor
        self.allowed = allowed
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(4000)
        self.timer.timeout.connect(self.check)

    def schedule_startup(self) -> None:
        if self.client is not None and self.allowed:
            self.timer.start()

    def check(self) -> None:
        if self.client is not None and self.allowed:
            self.launch(
                lambda: update_cpi(self.client, self.actor, manual=False),
                self._finished,
                lambda error: logger.warning("Automatic CPI update failed; existing values retained: %s", error),
            )

    def _finished(self, year: int | None) -> None:
        if year is not None:
            self.updated.emit()

    def stop(self) -> None:
        self.timer.stop()
