"""Start, stop and register the installed measurement modules for an Open ERP window.

Call these on the UI thread. The manager is registered as the measurement accessory only while
at least one module is installed, and never replaces an in-process provider registered by
someone else.
"""

from __future__ import annotations

import logging

from ..measurement_accessory import get_accessory, register_accessory, unregister_accessory
from .manager import ModuleManager, current_manager, set_current_manager

__all__ = ["start_measurement_modules", "stop_measurement_modules", "sync_registration"]

logger = logging.getLogger("open_erp")


def sync_registration(manager: ModuleManager) -> None:
    registration = get_accessory()
    if registration is not None and registration.accessory is not manager:
        return
    if manager.has_modules() and registration is None:
        def configure(parent, equipment) -> None:
            from .window import show_modules_window

            show_modules_window(parent, manager, equipment)

        register_accessory(manager, configure)
    elif not manager.has_modules() and registration is not None:
        unregister_accessory(manager)


def start_measurement_modules(host_version: str = "") -> ModuleManager:
    """Find installed modules and start their helpers once; later calls return the same manager."""
    manager = current_manager(create=False)
    if manager is None:
        manager = ModuleManager(host_version=host_version)
        set_current_manager(manager)
        manager.start_all()
        logger.info("Found %d measurement module(s) in %s", len(manager.statuses()), manager.root)
    sync_registration(manager)
    return manager


def stop_measurement_modules() -> None:
    """Stop every helper when Open ERP closes."""
    manager = current_manager(create=False)
    if manager is None:
        return
    registration = get_accessory()
    if registration is not None and registration.accessory is manager:
        unregister_accessory(manager)
    set_current_manager(None)
    manager.shutdown()
