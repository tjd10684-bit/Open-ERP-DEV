"""Finds installed modules, starts their helpers and routes captures to the right one.

``ModuleManager`` implements ``MeasurementAccessory``, so Inspection captures through it exactly
as it would through an in-process provider. Each capture goes to the single module that has
linked the requested asset.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterable
from concurrent.futures import Future, InvalidStateError
from datetime import datetime
import logging
from pathlib import Path
import shutil
import threading
import time
from typing import Any
from uuid import uuid4

from ..measurement_accessory import API_VERSION, AcquisitionMode, CaptureRequest, Equipment, Reading
from .helper import HelperModule, ModuleError, ModuleStatus, STATE_LABELS, allow_foreground
from .manifest import ManifestError, ModuleManifest, load_manifest
from .package import extract_package, inspect_package
from .paths import modules_root
from .rpc import ConnectionClosed, RpcError

__all__ = ["ModuleError", "ModuleManager", "ModuleStatus", "current_manager", "set_current_manager"]

logger = logging.getLogger("open_erp")
_MODE_HISTORY = 256
_LINK_HINT = "Link it in Settings > Measurement Devices."


def _time(value: Any, field: str, *, optional: bool = False) -> datetime | None:
    if value is None and optional:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be an ISO 8601 time")
    return datetime.fromisoformat(value)


def _reading(result: Any) -> Reading:
    if not isinstance(result, dict):
        raise ValueError("the capture result must be an object")
    return Reading(
        capture_id=result.get("capture_id"), asset_id=result.get("asset_id"), value=result.get("value"),
        units=result.get("units"), source_id=result.get("source_id"),
        received_at=_time(result.get("received_at"), "received_at"),
        acquisition_mode=result.get("acquisition_mode"),
        sampled_at=_time(result.get("sampled_at"), "sampled_at", optional=True),
    )


def _retry(action: Callable[[], None], attempts: int = 10) -> None:
    """Windows can hold a just-exited program's files briefly (antivirus, indexer)."""
    for attempt in range(attempts):
        try:
            action()
            return
        except OSError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.2)


class ModuleManager:
    api_version = API_VERSION
    accessory_id = "open-erp.measurement-modules"
    name = "Measurement modules"
    acquisition_mode: AcquisitionMode = "latest"

    def __init__(self, root: Path | None = None, *, host_version: str = ""):
        self.root = root if root is not None else modules_root()
        self.host_version = host_version
        self._lock = threading.RLock()
        self._modules: dict[str, HelperModule] = {}
        self._captures: dict[str, tuple[HelperModule, Future]] = {}
        self._modes: OrderedDict[str, AcquisitionMode] = OrderedDict()
        self._closed = False
        self.discover()

    def _load(self, folder: Path) -> HelperModule:
        try:
            manifest: ModuleManifest | None = load_manifest(folder)
            problem = ""
            if manifest.module_id != folder.name:
                problem = f"The folder name must match the module id {manifest.module_id!r}."
                manifest = None
        except ManifestError as error:
            manifest, problem = None, str(error)
        return HelperModule(folder, manifest, problem=problem, host_version=self.host_version)

    def discover(self) -> None:
        """Pick up module folders added or removed by hand; running modules are left alone."""
        try:
            folders = {
                path.name: path for path in self.root.iterdir()
                if path.is_dir() and not path.name.startswith(".")
            } if self.root.is_dir() else {}
        except OSError as error:
            logger.error("Cannot list measurement modules in %s: %s", self.root, error)
            folders = {}
        with self._lock:
            for name in list(self._modules):
                if name not in folders and self._modules[name].state not in ("starting", "running", "stopping"):
                    del self._modules[name]
            for name, folder in folders.items():
                if name not in self._modules:
                    self._modules[name] = self._load(folder)

    def has_modules(self) -> bool:
        with self._lock:
            return bool(self._modules)

    def statuses(self) -> list[ModuleStatus]:
        with self._lock:
            modules = list(self._modules.values())
        return sorted((module.status() for module in modules), key=lambda item: item.name.lower())

    def _module(self, module_id: str) -> HelperModule:
        with self._lock:
            module = self._modules.get(module_id)
        if module is None:
            raise ModuleError(f"Module {module_id} is not installed.")
        return module

    def start_all(self) -> None:
        """Start every startable module in the background; failures stay with that module."""
        with self._lock:
            modules = [module for module in self._modules.values() if module.startable]
        for module in modules:
            threading.Thread(target=module.start, name=f"module-start-{module.module_id}", daemon=True).start()

    # MeasurementAccessory -------------------------------------------------------------------

    def capture(self, request: CaptureRequest) -> Future[Reading]:
        if self._closed:
            raise ModuleError("Measurement modules are shutting down.")
        with self._lock:
            modules = list(self._modules.values())
        claims = [module for module in modules if request.asset_id in module.linked_assets]
        if not claims:
            if any(module.state == "starting" for module in modules):
                raise ModuleError("Measurement modules are still starting. Try again in a moment.")
            down = sorted(module.name for module in modules if module.state not in ("running", "stopping"))
            note = f" Not running: {', '.join(down)}." if down else ""
            raise ModuleError(f"This asset is not linked to a measurement device. {_LINK_HINT}{note}")
        if len(claims) > 1:
            names = ", ".join(sorted(module.name for module in claims))
            raise ModuleError(f"This asset is linked in more than one module ({names}). Unlink it in all but one.")
        module = claims[0]
        if module.state != "running":
            label = STATE_LABELS.get(module.state, module.state)
            action = "Add the updated module" if module.state == "incompatible" else "Restart it"
            raise ModuleError(f"{module.name} is not running ({label}). {action} in Settings > Measurement Devices.")
        mode = module.acquisition_mode
        rpc = module.request("capture", {
            "capture_id": request.capture_id, "asset_id": request.asset_id, "units": request.units,
            "input_name": request.input_name, "requested_at": request.requested_at.isoformat(),
            "timeout_seconds": request.timeout_seconds,
        })
        outer: Future[Reading] = Future()
        with self._lock:
            self._captures[request.capture_id] = (module, rpc)
            self._modes[request.capture_id] = mode
            while len(self._modes) > _MODE_HISTORY:
                self._modes.popitem(last=False)

        def finished(done: Future) -> None:
            with self._lock:
                self._captures.pop(request.capture_id, None)
            try:
                result: Reading | BaseException = _reading(done.result())
            except RpcError as error:
                result = ModuleError(error.message)
            except ConnectionClosed as error:
                result = ModuleError(f"{module.name}: {error}")
            except (ValueError, TypeError) as error:
                result = ModuleError(f"{module.name} returned a malformed reading: {error}.")
            try:
                if isinstance(result, BaseException):
                    outer.set_exception(result)
                else:
                    outer.set_result(result)
            except InvalidStateError:
                pass  # Inspection already cancelled this capture.

        rpc.add_done_callback(finished)
        return outer

    def cancel(self, capture_id: str) -> None:
        with self._lock:
            entry = self._captures.pop(capture_id, None)
        if entry is not None:
            module, rpc = entry
            module.forget(rpc)
            module.notify("cancel", {"capture_id": capture_id})

    def acquisition_mode_for(self, capture_id: str) -> AcquisitionMode:
        """The declared mode of the module that took this capture."""
        with self._lock:
            return self._modes.get(capture_id, self.acquisition_mode)

    # Setup and maintenance ------------------------------------------------------------------

    def open_setup(
        self, module_id: str, equipment: Iterable[Equipment], *, theme: dict[str, object] | None = None,
    ) -> Future:
        """Show the module's own setup window; the future completes when the helper closes it."""
        module = self._module(module_id)
        allow_foreground(module.pid)
        params: dict[str, object] = {"equipment": [
            {"asset_id": item.asset_id, "tag": item.tag, "name": item.name, "category": item.category}
            for item in equipment
        ]}
        if theme is not None:
            params["theme"] = theme
        future = module.request("open_setup", params)
        future.add_done_callback(lambda _done: module.refresh_linked_assets())
        return future

    def _in_background(self, name: str, work: Callable[[], Any]) -> Future:
        future: Future = Future()
        future.set_running_or_notify_cancel()

        def run() -> None:
            try:
                future.set_result(work())
            except Exception as error:  # noqa: BLE001 - reported to the caller through the future.
                logger.exception("Measurement module %s failed", name)
                future.set_exception(error)

        threading.Thread(target=run, name=f"module-{name}", daemon=True).start()
        return future

    def restart(self, module_id: str) -> Future:
        """Stop the helper, re-read module.toml and start it again."""
        def work() -> None:
            module = self._module(module_id)
            module.stop()
            fresh = self._load(module.folder)
            with self._lock:
                self._modules[module_id] = fresh
            fresh.start()
            if fresh.state != "running":
                raise ModuleError(f"{fresh.name}: {fresh.message or fresh.status().state_label}")

        return self._in_background(f"restart-{module_id}", work)

    def install_package(self, package: Path) -> Future:
        """Validate, extract and swap in a module package, replacing any older copy."""
        def work() -> ModuleManifest:
            manifest = inspect_package(package)
            if manifest.incompatibility():
                raise ModuleError(manifest.incompatibility())
            self.root.mkdir(parents=True, exist_ok=True)
            staging = extract_package(package, self.root)
            target = self.root / manifest.module_id
            backup = self.root / f".old-{uuid4().hex}"
            with self._lock:
                existing = self._modules.get(manifest.module_id)
            swapped = False
            try:
                if existing is not None:
                    existing.stop()
                if target.exists():
                    _retry(lambda: target.rename(backup))
                try:
                    _retry(lambda: staging.rename(target))
                    swapped = True
                except OSError:
                    if backup.exists():
                        _retry(lambda: backup.rename(target))
                    raise
            except OSError as error:
                if existing is not None and target.exists():
                    existing.start()
                raise ModuleError(
                    f"Could not replace {manifest.name}: {error}. Close anything using its folder and try again."
                ) from error
            finally:
                shutil.rmtree(staging, ignore_errors=True)
                if swapped:
                    shutil.rmtree(backup, ignore_errors=True)
            module = self._load(target)
            with self._lock:
                self._modules[manifest.module_id] = module
            module.start()
            if module.state != "running":
                raise ModuleError(f"{module.name} was installed but did not start: {module.message}")
            return manifest

        return self._in_background("install", work)

    def remove(self, module_id: str) -> Future:
        """Stop and delete the module program; its settings folder is kept."""
        def work() -> None:
            module = self._module(module_id)
            module.stop()
            if module.folder.exists():
                _retry(lambda: shutil.rmtree(module.folder))
            with self._lock:
                if self._modules.get(module_id) is module:
                    del self._modules[module_id]

        return self._in_background(f"remove-{module_id}", work)

    def shutdown(self, timeout: float = 5.0) -> None:
        """Stop every helper in parallel; called once when Open ERP closes."""
        self._closed = True
        with self._lock:
            modules = list(self._modules.values())
        threads = [threading.Thread(target=module.stop, daemon=True) for module in modules]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + timeout
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))


_current: ModuleManager | None = None


def current_manager(*, create: bool = True) -> ModuleManager | None:
    """The process-wide manager; created unstarted on first use if startup did not create one."""
    global _current
    if _current is None and create:
        _current = ModuleManager()
    return _current


def set_current_manager(manager: ModuleManager | None) -> None:
    global _current
    _current = manager
