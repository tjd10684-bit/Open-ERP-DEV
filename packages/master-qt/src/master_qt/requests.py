"""Run bounded API requests away from the Qt event loop."""

import logging
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Generic, TypeVar

from PySide6.QtCore import QObject, QTimer

T = TypeVar("T")
logger = logging.getLogger(__name__)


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
