"""One installed module: its helper process, handshake, state and linked assets."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import logging
import os
from pathlib import Path
import subprocess
import sys
import threading
from typing import Any

from .manifest import PROTOCOL_VERSION, ModuleManifest
from .paths import module_data_dir, module_log_path
from .rpc import ConnectionClosed, JsonRpcConnection, RpcError

INITIALIZE_TIMEOUT_SECONDS = 15.0
REQUEST_TIMEOUT_SECONDS = 5.0
SHUTDOWN_TIMEOUT_SECONDS = 3.0
MAX_LOG_BYTES = 1024 * 1024
MAX_SESSION_LOG_BYTES = 5 * 1024 * 1024
MAX_LINKED_ASSETS = 10_000
ACTIVE_STATES = ("starting", "running", "stopping")
STATE_LABELS = {
    "stopped": "Stopped", "starting": "Starting", "running": "Running", "stopping": "Stopping",
    "failed": "Failed", "incompatible": "Needs update", "invalid": "Invalid",
}

logger = logging.getLogger("open_erp")
_SPAWN_LOCK = threading.Lock()


class ModuleError(RuntimeError):
    """A module problem to show the operator (a ``RuntimeError`` like ``AccessoryError``)."""


@dataclass(frozen=True)
class ModuleStatus:
    module_id: str
    name: str
    version: str
    publisher: str
    description: str
    state: str
    message: str
    folder: Path
    log_path: Path
    linked_assets: int
    acquisition_mode: str
    update_repository: str = ""

    @property
    def state_label(self) -> str:
        return STATE_LABELS.get(self.state, self.state.title())


def _inside(value: str, folder: str) -> bool:
    if not os.path.isabs(value):
        return False
    path, folder = os.path.normcase(os.path.abspath(value)), os.path.normcase(os.path.abspath(folder))
    return path == folder or path.startswith(folder.rstrip("\\/") + os.sep)


def child_environment() -> dict[str, str]:
    """Open ERP's environment without the PyInstaller bundle's private settings and paths."""
    environment = dict(os.environ)
    bundle = getattr(sys, "_MEIPASS", None)
    for key in list(environment):
        if key.startswith("_PYI_") or key == "_MEIPASS2":
            del environment[key]
        elif bundle and key.upper() != "PATH" and _inside(environment[key], bundle):
            del environment[key]
    if bundle:
        for key in [key for key in environment if key.upper() == "PATH"]:
            environment[key] = os.pathsep.join(
                part for part in environment[key].split(os.pathsep) if part and not _inside(part, bundle)
            )
    return environment


@contextmanager
def _standard_dll_search():
    """A frozen Open ERP's DLL directory is inherited by children; launch helpers without it."""
    bundle = getattr(sys, "_MEIPASS", None)
    if sys.platform != "win32" or not getattr(sys, "frozen", False) or not bundle:
        yield
        return
    import ctypes

    kernel32 = ctypes.windll.kernel32
    kernel32.SetDllDirectoryW(None)
    try:
        yield
    finally:
        kernel32.SetDllDirectoryW(bundle)


def spawn(command: list[str], cwd: Path) -> subprocess.Popen:
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    with _SPAWN_LOCK, _standard_dll_search():
        return subprocess.Popen(
            command, cwd=cwd, env=child_environment(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, creationflags=flags, close_fds=True,
        )


def allow_foreground(pid: int | None) -> None:
    """Let the helper bring its own setup window to the front."""
    if pid and sys.platform == "win32":
        import ctypes

        ctypes.windll.user32.AllowSetForegroundWindow(pid)


def _end_process(process: subprocess.Popen, wait: float = 2.0) -> int | None:
    try:
        return process.wait(timeout=wait)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            return process.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            logger.error("Measurement module process %s did not exit after kill", process.pid)
            return None


class HelperModule:
    def __init__(
        self, folder: Path, manifest: ModuleManifest | None, *, problem: str = "", host_version: str = "",
        on_change: Callable[[], None] = lambda: None,
    ):
        self.folder, self.manifest, self.host_version, self._on_change = folder, manifest, host_version, on_change
        self.module_id = manifest.module_id if manifest else folder.name
        self.log_path = module_log_path(self.module_id)
        self.acquisition_mode = "latest"
        self.linked_assets: frozenset[str] = frozenset()
        self._lock = threading.RLock()
        self._log_lock = threading.Lock()
        self._log_file = None
        self._log_written = 0
        self._generation = 0
        self._process: subprocess.Popen | None = None
        self._connection: JsonRpcConnection | None = None
        self._helper_message = ""
        problem = problem or (manifest.incompatibility() if manifest else "module.toml is missing.")
        if manifest is None:
            self.state, self.message = "invalid", problem
        elif problem:
            self.state, self.message = "incompatible", problem
        else:
            self.state, self.message = "stopped", ""

    @property
    def name(self) -> str:
        return self.manifest.name if self.manifest else self.folder.name

    @property
    def startable(self) -> bool:
        return self.manifest is not None and self.state not in ("invalid", "incompatible")

    @property
    def pid(self) -> int | None:
        process = self._process
        return process.pid if process is not None else None

    def status(self) -> ModuleStatus:
        with self._lock:
            manifest = self.manifest
            message = self.message
            if self.state == "running" and self._helper_message:
                message = self._helper_message
            return ModuleStatus(
                self.module_id, self.name, manifest.version if manifest else "",
                manifest.publisher if manifest else "", manifest.description if manifest else "",
                self.state, message, self.folder, self.log_path, len(self.linked_assets), self.acquisition_mode,
                manifest.update_repository if manifest else "",
            )

    def _set(self, state: str, message: str = "") -> None:
        self.state, self.message = state, message
        self._on_change()

    def log(self, text: str) -> None:
        with self._log_lock:
            if self._log_file is None or self._log_written > MAX_SESSION_LOG_BYTES:
                return
            stamp = datetime.now().isoformat(sep=" ", timespec="milliseconds")
            data = f"{stamp} {text.rstrip()}\n".encode("utf-8", "replace")
            try:
                self._log_file.write(data)
                self._log_file.flush()
                self._log_written += len(data)
                if self._log_written > MAX_SESSION_LOG_BYTES:
                    self._log_file.write(b"[host] Log limit reached; later output is not saved.\n")
            except OSError:
                self._log_file = None

    def _open_log(self) -> None:
        with self._log_lock:
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                if self.log_path.exists() and self.log_path.stat().st_size > MAX_LOG_BYTES:
                    os.replace(self.log_path, self.log_path.with_suffix(".log.1"))
                self._log_file = open(self.log_path, "ab")  # noqa: SIM115 - closed when the helper stops.
                self._log_written = 0
            except OSError as error:
                logger.warning("Cannot open measurement module log %s: %s", self.log_path, error)
                self._log_file = None

    def _close_log(self) -> None:
        with self._log_lock:
            if self._log_file is not None:
                try:
                    self._log_file.close()
                except OSError:
                    pass
                self._log_file = None

    def _pump_stderr(self, stream) -> None:
        try:
            for raw in iter(lambda: stream.readline(64 * 1024), b""):
                self.log(raw.decode("utf-8", "replace"))
        except (OSError, ValueError):
            pass

    def start(self) -> None:
        """Launch and initialize the helper; blocks, so call it off the Tk thread."""
        manifest = self.manifest
        with self._lock:
            if manifest is None or not self.startable or self.state in ACTIVE_STATES:
                return
            self._generation += 1
            generation = self._generation
            self._helper_message = ""
            self._set("starting", "Starting...")
            program = manifest.program_path(self.folder)
            if not program.is_file():
                self._set("failed", f"Program not found: {program}")
                return
            data_dir = module_data_dir(manifest.module_id)
            try:
                data_dir.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                self._set("failed", f"Cannot create the module's data folder {data_dir}: {error}")
                return
            self._open_log()
            self.log(f"[host] Starting {manifest.name} {manifest.version}: {program}")
            try:
                process = spawn([str(program), *manifest.args], self.folder)
            except OSError as error:
                self.log(f"[host] Could not start: {error}")
                self._close_log()
                self._set("failed", f"Could not start {program.name}: {error}")
                return
            connection = JsonRpcConnection(
                process.stdout, process.stdin,
                on_notification=lambda method, params: self._notification(generation, method, params),
                on_close=lambda reason, protocol_error: self._closed(generation, reason, protocol_error),
                log=self.log,
            )
            self._process, self._connection = process, connection
            connection.start()
            threading.Thread(target=self._pump_stderr, args=(process.stderr,), daemon=True).start()
        initialize = connection.request("initialize", {
            "protocol_version": PROTOCOL_VERSION,
            "host": {"name": "Open ERP", "version": self.host_version},
            "module_id": manifest.module_id,
            "data_dir": str(data_dir),
        }, timeout=INITIALIZE_TIMEOUT_SECONDS)
        try:
            result = initialize.result()
            problem, state = self._check_initialize(result)
            if problem:
                self._fail(generation, problem, state)
                return
            assets = self._parse_assets(connection.request(
                "linked_assets", timeout=REQUEST_TIMEOUT_SECONDS,
            ).result())
        except (RpcError, ConnectionClosed, ValueError) as error:
            self._fail(generation, f"Start failed: {error}")
            return
        with self._lock:
            if generation != self._generation or self.state != "starting":
                return
            self.acquisition_mode = result["acquisition_mode"]
            self.linked_assets = assets
            self.log(f"[host] Running; {len(assets)} linked asset(s); {self.acquisition_mode} capture.")
            self._set("running", "")

    def _check_initialize(self, result: Any) -> tuple[str, str]:
        manifest = self.manifest
        if not isinstance(result, dict):
            return "The module's initialize reply is malformed.", "failed"
        protocol = result.get("protocol_version")
        if protocol != PROTOCOL_VERSION:
            return (
                f"The program speaks module protocol {protocol!r}; this Open ERP uses {PROTOCOL_VERSION}. "
                "Update the module or Open ERP.", "incompatible",
            )
        module = result.get("module")
        reported = module.get("id") if isinstance(module, dict) else None
        if manifest is not None and reported != manifest.module_id:
            return f"The program reports module id {reported!r}, but module.toml says {manifest.module_id!r}.", "failed"
        if result.get("acquisition_mode") not in ("latest", "fresh"):
            return "The module must declare acquisition_mode 'latest' or 'fresh'.", "failed"
        return "", ""

    @staticmethod
    def _parse_assets(result: Any) -> frozenset[str]:
        assets = result.get("asset_ids") if isinstance(result, dict) else None
        if (
            not isinstance(assets, list) or len(assets) > MAX_LINKED_ASSETS
            or not all(isinstance(item, str) and item.strip() for item in assets)
        ):
            raise ValueError("linked_assets must return asset_ids as a list of text values")
        return frozenset(assets)

    def refresh_linked_assets(self) -> None:
        with self._lock:
            connection, generation = self._connection, self._generation
            if connection is None or self.state != "running":
                return
        future = connection.request("linked_assets", timeout=REQUEST_TIMEOUT_SECONDS)

        def finished(done: Future) -> None:
            try:
                assets = self._parse_assets(done.result())
            except (RpcError, ConnectionClosed, ValueError) as error:
                self.log(f"[host] Could not refresh linked assets: {error}")
                return
            with self._lock:
                if generation == self._generation:
                    self.linked_assets = assets
                    self._on_change()

        future.add_done_callback(finished)

    def _notification(self, generation: int, method: str, params: Any) -> None:
        if generation != self._generation:
            return
        if method == "assets_changed":
            self.refresh_linked_assets()
        elif method == "status" and isinstance(params, dict):
            message = params.get("message", "")
            state = params.get("state", "")
            with self._lock:
                self._helper_message = message[:300] if isinstance(message, str) else ""
                if state in ("warning", "error") and self._helper_message:
                    self._helper_message = f"{state.title()}: {self._helper_message}"
                self._on_change()

    def _closed(self, generation: int, reason: str, protocol_error: bool) -> None:
        process = self._process
        if not protocol_error and process is not None and generation == self._generation:
            try:
                code = process.wait(timeout=1.0)
                reason = f"The module stopped unexpectedly (exit code {code})."
            except subprocess.TimeoutExpired:
                pass
        self._fail(generation, reason)

    def _fail(self, generation: int, message: str, state: str = "failed") -> None:
        with self._lock:
            if generation != self._generation or self.state not in ("starting", "running"):
                return
            connection, process = self._connection, self._process
            self._set(state, message)
        self.log(f"[host] {message}")
        logger.error("Measurement module %s: %s", self.module_id, message)
        if connection is not None:
            connection.close(message)
        if process is not None:
            if process.poll() is None:
                process.kill()
            _end_process(process)
        self._close_log()

    def request(self, method: str, params: Any = None, timeout: float | None = None) -> Future:
        with self._lock:
            connection = self._connection
            if connection is None or self.state != "running":
                raise ModuleError(f"{self.name} is not running ({STATE_LABELS.get(self.state, self.state)}).")
        return connection.request(method, params, timeout=timeout)

    def notify(self, method: str, params: Any = None) -> None:
        connection = self._connection
        if connection is not None and not connection.closed:
            connection.notify(method, params)

    def forget(self, future: Future) -> None:
        connection = self._connection
        if connection is not None:
            connection.forget(future)

    def stop(self, timeout: float | None = None) -> None:
        """Ask the helper to shut down, close stdin, then kill it if it lingers. Blocks."""
        timeout = SHUTDOWN_TIMEOUT_SECONDS if timeout is None else timeout
        with self._lock:
            if self.state not in ("starting", "running"):
                return
            self._generation += 1
            connection, process = self._connection, self._process
            self._set("stopping", "Stopping...")
        if connection is not None:
            try:
                connection.request("shutdown", timeout=timeout).result()
            except (RpcError, ConnectionClosed):
                pass
            connection.close("The module was stopped.")
        code = _end_process(process) if process is not None else None
        self.log(f"[host] Stopped (exit code {code}).")
        self._close_log()
        with self._lock:
            self._connection = self._process = None
            if self.state == "stopping":
                self._set("stopped", "")
