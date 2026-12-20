"""Run bounded API requests away from the Qt event loop."""

import logging
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Generic, TypeVar

from PySide6.QtCore import QObject, QTimer

from erp_api.client import ApiClient
from qms_common import desktop_api

T = TypeVar("T")
logger = logging.getLogger(__name__)


@contextmanager
def api_context(client: ApiClient | None) -> Iterator[None]:
    """Point shared helpers on this thread (such as the CPI refresh) at the session's API client.

    desktop_api is per thread and the Qt client never configures it globally, so without this those
    helpers would read this PC's default database instead of the workspace the user signed in to.
    """
    previous = desktop_api.current()
    desktop_api.configure(client)
    try:
        yield
    finally:
        desktop_api.configure(previous)


class Request(Generic[T], QObject):
    def __init__(
        self, parent: QObject, action: Callable[[], T], finished: Callable[[T], None],
        failed: Callable[[Exception], None],
    ) -> None:
        super().__init__(parent)
        self.finished = finished
        self.failed = failed
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="open-erp-qt")
        self.future = self.executor.submit(action)
        self.running = True
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(30)

    def poll(self) -> None:
        if not self.future.done():
            return
        self.timer.stop()
        self.running = False
        self.executor.shutdown(wait=False)
        try:
            result = self.future.result()
        except Exception as error:  # noqa: BLE001 - any failure must reach `failed`, or a frozen widget never thaws
            logger.exception("Qt workspace request failed")
            self.failed(error)
        else:
            self.finished(result)


class RequestOwner:
    """Mixin for a QWidget that runs one background `Request` at a time.

    `launch` ignores a call made while busy (so a double click cannot run an action twice) unless
    `queue=True`, which runs it as soon as the current request ends. `freeze=True` disables the
    widget while the request runs.
    """

    request: Request | None = None
    _queued_requests: list | None = None

    @property
    def busy(self) -> bool:
        return self.request is not None and self.request.running

    def launch(
        self, action: Callable[[], T], finished: Callable[[T], None], failed: Callable[[Exception], None], *,
        freeze: bool = False, queue: bool = False,
    ) -> bool:
        """Run `action` off the GUI thread. Returns False when it was queued or dropped."""
        if self.busy:
            if queue:
                if self._queued_requests is None:
                    self._queued_requests = []
                self._queued_requests.append((action, finished, failed, freeze))
            return False
        if self.request is not None:
            self.request.deleteLater()
        if freeze:
            self.setEnabled(False)

        def settle(callback: Callable, value) -> None:
            if freeze:
                self.setEnabled(True)
            try:
                callback(value)
            finally:
                self._start_queued()

        self.request = Request(
            self, action, lambda result: settle(finished, result), lambda error: settle(failed, error),
        )
        return True

    def _start_queued(self) -> None:
        if self._queued_requests and not self.busy:
            action, finished, failed, freeze = self._queued_requests.pop(0)
            self.launch(action, finished, failed, freeze=freeze, queue=True)
