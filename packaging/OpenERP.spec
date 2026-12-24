# -*- mode: python ; coding: utf-8 -*-
# PyInstaller recipe for the whole Open ERP suite. Run packaging\build.ps1 rather than calling
# this directly; it writes the version resource, builds, and then makes the installer.

from pathlib import Path

import tessdata
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

REPO = Path(SPECPATH).parent
SOURCE_DIRS = sorted(
    str(path) for path in [*REPO.glob("packages/*/src"), *REPO.glob("libs/*/src")]
    if not path.parent.name.startswith("_")
)
# Every Open ERP import package. Modules load lazily from the sidebar, so collect them all
# instead of trusting import analysis to find every screen.
SUITE_PACKAGES = [
    "crystal_ball", "customer_registry", "erp_api", "employee_registry", "expense_tracker", "finance", "inspection_front_end",
    "inspection_tools", "invoicing", "job_traveler", "ledger", "master_front_end", "master_qt", "master_schedule",
    "material_certificates", "material_planner", "part_builder", "po_builder", "qms_common",
    "quote_builder", "tooling_library", "time_tracker",
]

hiddenimports = ["fitz", "pymupdf", "tkinterdnd2", "openpyxl"]
hiddenimports += collect_submodules("psycopg")
hiddenimports += collect_submodules("keyring.backends")
# reportlab loads barcode symbologies by name at runtime, so PyInstaller cannot see them.
hiddenimports += collect_submodules("reportlab.graphics.barcode")
# uvicorn picks its event loop, HTTP protocol, and lifespan modules by name at startup.
hiddenimports += collect_submodules("uvicorn")
datas = []
for package in SUITE_PACKAGES:
    hiddenimports += collect_submodules(package, filter=lambda name: ".tests" not in name)
    # Sounds, icons, shared user guide, guided tour, and the metrology schema.sql.
    datas += collect_data_files(package)
# tkdnd's Tcl scripts and DLLs; without them drag and drop falls back to Browse only.
datas += collect_data_files("tkinterdnd2")
datas += collect_data_files("docx")
# QtAwesome loads its icon fonts and their character maps at runtime.
datas += collect_data_files("qtawesome")
# PyMuPDF includes Tesseract; the English model lives outside site-packages.
datas.append((str(Path(tessdata.data_path()) / "eng.traineddata"), "share/tessdata"))

ICON = str(REPO / "packages/master-front-end/src/master_front_end/assets/open_erp.ico")

a = Analysis(
    [str(REPO / "packaging/launch_open_erp.py")],
    pathex=SOURCE_DIRS,
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # Test-only tooling must not bloat the installer.
    excludes=["pytest", "_pytest", "PyInstaller", "zxingcpp"],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="OpenERP",
    icon=ICON,
    version=str(REPO / "packaging/build/version_info.txt"),
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    # UPX-compressed DLLs trip antivirus scanners far more often; keep them plain.
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="OpenERP",
)
