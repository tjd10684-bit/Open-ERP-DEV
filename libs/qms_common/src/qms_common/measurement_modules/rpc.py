"""Line-delimited JSON-RPC 2.0 over a helper program's stdin and stdout.

Each message is one UTF-8 JSON object followed by LF. Writes happen on a dedicated thread so the
Tk thread never blocks on a full pipe; replies complete ``concurrent.futures.Future`` objects on
the reader thread. Anything on stdout that is not a protocol message closes the connection.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future, InvalidStateError
import json
import logging
import queue
import threading
from typing import Any, BinaryIO

MAX_LINE_BYTES = 1024 * 1024
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = (
    -32700, -32600, -32601, -32602, -32603,
)

logger = logging.getLogger("open_erp")


class RpcError(RuntimeError):
    """An error object the helper returned; ``message`` is meant for the operator."""

    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


class ConnectionClosed(RuntimeError):
    """The helper stopped, broke the protocol, or a request was abandoned."""


def _reject_constant(name: str):
    raise ValueError(f"{name} is not valid JSON")


def _set(future: Future, *, result: Any = None, error: BaseException | None = None) -> None:
    try:
        if error is None:
            future.set_result(result)
        else:
            future.set_exception(error)
    except InvalidStateError:
        pass  # Cancelled by the caller; a late reply is discarded.


class JsonRpcConnection:
    def __init__(
        self, reader: BinaryIO, writer: BinaryIO, *,
        on_notification: Callable[[str, Any], None],
        on_close: Callable[[str, bool], None],
        log: Callable[[str], None] = lambda _line: None,
    ):
        self._reader, self._writer = reader, writer
        self._on_notification, self._on_close, self._log = on_notification, on_close, log
        self._lock = threading.Lock()
        self._pending: dict[int, tuple[Future, threading.Timer | None]] = {}
        self._next_id = 1
        self._outgoing: queue.SimpleQueue[bytes | None] = queue.SimpleQueue()
        self._closed: str | None = None

    def start(self) -> None:
        threading.Thread(target=self._read_loop, name="module-rpc-reader", daemon=True).start()
        threading.Thread(target=self._write_loop, name="module-rpc-writer", daemon=True).start()

    @property
    def closed(self) -> bool:
        return self._closed is not None

    def request(self, method: str, params: Any = None, timeout: float | None = None) -> Future:
        future: Future = Future()
        future.set_running_or_notify_cancel()
        with self._lock:
            if self._closed is not None:
                future.set_exception(ConnectionClosed(self._closed))
                return future
            request_id = self._next_id
            self._next_id += 1
            timer = None
            if timeout is not None:
                timer = threading.Timer(timeout, self._expire, (request_id, method, timeout))
                timer.daemon = True
            self._pending[request_id] = (future, timer)
        message = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        future.rpc_id = request_id  # type: ignore[attr-defined]
        try:
            self._send(message)
        except ValueError as error:
            self.forget(future)
            future.set_exception(error)
            return future
        if timer is not None:
            timer.start()
        return future

    def notify(self, method: str, params: Any = None) -> None:
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)

    def forget(self, future: Future) -> None:
        """Stop waiting for this request; a reply that arrives later is ignored."""
        request_id = getattr(future, "rpc_id", None)
        with self._lock:
            entry = self._pending.pop(request_id, None)
        if entry is not None and entry[1] is not None:
            entry[1].cancel()

    def close(self, reason: str = "The module was stopped.") -> None:
        """Close stdin (the helper's signal to exit) and fail every waiting request."""
        self._shutdown(reason, protocol_error=False, notify=False)

    def _send(self, message: dict) -> None:
        try:
            data = json.dumps(message, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        except (TypeError, ValueError) as error:
            raise ValueError(f"Cannot send {message.get('method', 'reply')}: {error}") from error
        if self._closed is None:
            self._outgoing.put(data.encode("utf-8") + b"\n")

    def _write_loop(self) -> None:
        while True:
            data = self._outgoing.get()
            if data is None:
                break
            try:
                self._writer.write(data)
                self._writer.flush()
            except (OSError, ValueError) as error:
                self._shutdown(f"Could not send to the module: {error}", protocol_error=False)
                break
        try:
            self._writer.close()
        except OSError:
            pass

    def _expire(self, request_id: int, method: str, timeout: float) -> None:
        with self._lock:
            entry = self._pending.pop(request_id, None)
        if entry is not None:
            _set(entry[0], error=ConnectionClosed(f"The module did not answer {method} within {timeout:g} seconds."))

    def _read_loop(self) -> None:
        reason, protocol_error = "The module stopped.", False
        try:
            while True:
                raw = self._reader.readline(MAX_LINE_BYTES + 1)
                if not raw:
                    break
                if raw.endswith(b"\n"):
                    raw = raw[:-1]
                if raw.endswith(b"\r"):
                    raw = raw[:-1]
                if len(raw) > MAX_LINE_BYTES:
                    raise ValueError(f"a stdout line is longer than {MAX_LINE_BYTES} bytes")
                if not raw.strip():
                    continue
                try:
                    message = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
                except ValueError as error:
                    preview = raw[:200].decode("utf-8", "replace")
                    raise ValueError(f"stdout must carry only JSON-RPC messages; received {preview!r}") from error
                self._dispatch(message)
        except ValueError as error:
            reason, protocol_error = f"Protocol error: {error}.", True
        except OSError as error:
            reason = f"The module connection failed: {error}"
        self._shutdown(reason, protocol_error=protocol_error)

    def _dispatch(self, message: Any) -> None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            raise ValueError("each message must be a JSON-RPC 2.0 object")
        method = message.get("method")
        if method is not None:
            if not isinstance(method, str):
                raise ValueError("method must be text")
            if "id" in message:
                self._send({"jsonrpc": "2.0", "id": message["id"], "error": {
                    "code": METHOD_NOT_FOUND, "message": f"Open ERP does not handle {method}.",
                }})
                return
            try:
                self._on_notification(method, message.get("params"))
            except Exception:  # noqa: BLE001 - a bad notification must not stop the reader.
                logger.exception("Measurement module notification %s failed", method)
            return
        request_id = message.get("id")
        if type(request_id) is not int:
            if request_id is None and isinstance(message.get("error"), dict):
                self._log(f"[host] The module rejected a message: {message['error'].get('message')}")
                return
            raise ValueError("a response must carry the integer id of its request")
        if "error" in message:
            error = message["error"]
            if (
                not isinstance(error, dict) or type(error.get("code")) is not int
                or not isinstance(error.get("message"), str)
            ):
                raise ValueError("an error must have an integer code and a text message")
            outcome: dict = {"error": RpcError(error["code"], error["message"], error.get("data"))}
        elif "result" in message:
            outcome = {"result": message["result"]}
        else:
            raise ValueError("a response needs a result or an error")
        with self._lock:
            entry = self._pending.pop(request_id, None)
        if entry is None:
            return  # Cancelled or timed out; ignore the late reply.
        if entry[1] is not None:
            entry[1].cancel()
        _set(entry[0], **outcome)

    def _shutdown(self, reason: str, *, protocol_error: bool, notify: bool = True) -> None:
        with self._lock:
            if self._closed is not None:
                return
            self._closed = reason
            pending, self._pending = list(self._pending.values()), {}
        self._outgoing.put(None)
        for future, timer in pending:
            if timer is not None:
                timer.cancel()
            _set(future, error=ConnectionClosed(reason))
        if notify:
            self._on_close(reason, protocol_error)
