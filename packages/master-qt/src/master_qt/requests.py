"""Run bounded API requests away from the Qt event loop."""

import logging
import sqlite3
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
        except (RuntimeError, OSError, ValueError, sqlite3.Error) as error:
            logger.exception("Qt workspace request failed")
            self.failed(error)
        else:
            self.finished(result)
