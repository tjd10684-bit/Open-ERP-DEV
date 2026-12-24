"""Single-user mode: run the API on this PC, reachable only from this PC (127.0.0.1)."""

from __future__ import annotations

import asyncio
import secrets
import socket
import threading
import time
from collections.abc import Callable

import uvicorn

from .app import create_app


class LocalApiServer:
    """Start the API on a free loopback port in a background thread with a fresh random token.

    Use as a context manager, or call :meth:`stop` when the app closes.
    """

    def __init__(
        self, *, start_timeout: float = 10.0, workspace_preparer: Callable[[], None] | None = None,
    ) -> None:
        self.token = secrets.token_urlsafe(32)
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._socket.bind(("127.0.0.1", 0))
        self.port = self._socket.getsockname()[1]
        config = uvicorn.Config(
            create_app(self.token, workspace_preparer=workspace_preparer),
            log_level="warning", access_log=False, lifespan="off",
            # Leave logging to the host app; uvicorn's own config would replace its handlers.
            log_config=None,
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._serve, name="open-erp-local-api", daemon=True)
        self._thread.start()
        deadline = time.monotonic() + start_timeout
        while not self._server.started:
            if not self._thread.is_alive() or time.monotonic() > deadline:
                self.stop()
                raise RuntimeError("The local Open ERP API did not start.")
            time.sleep(0.01)

    def _serve(self) -> None:
        # uvicorn picks Windows' Proactor loop, which closes the listening socket for good after a
        # single failed accept (seen after sleep or network changes). The selector loop logs the
        # failure and keeps listening.
        loop = asyncio.SelectorEventLoop()
        try:
            loop.run_until_complete(self._server.serve(sockets=[self._socket]))
        finally:
            loop.close()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        self._server.should_exit = True
        if self._thread.is_alive():
            # The next workspace replaces the process-wide database target. Drain handlers first.
            self._thread.join()
        self._socket.close()

    def __enter__(self) -> LocalApiServer:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()
