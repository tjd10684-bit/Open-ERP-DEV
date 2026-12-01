"""Measurement-device modules that run as separate helper programs.

Open ERP launches each installed module's helper and exchanges JSON-RPC 2.0 messages with it,
one per line, over the helper's stdin/stdout. Vendor communication stays inside the helper, so
modules and Open ERP update independently. Nothing here imports Tk.
"""

from .manifest import PROTOCOL_VERSION, ManifestError, ModuleManifest, load_manifest, parse_manifest
from .manager import ModuleError, ModuleManager, ModuleStatus, current_manager, set_current_manager
from .package import PackageError, inspect_package
from .paths import module_data_dir, module_log_path, modules_home, modules_root

__all__ = [
    "PROTOCOL_VERSION", "ManifestError", "ModuleError", "ModuleManager", "ModuleManifest", "ModuleStatus",
    "PackageError", "current_manager", "inspect_package", "load_manifest", "module_data_dir", "module_log_path",
    "modules_home", "modules_root", "parse_manifest", "set_current_manager",
]
