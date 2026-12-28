"""Refresh the current desktop pages using offscreen Qt screenshots.

The remaining tour pages and checklist are kept, but marked as legacy until later refreshes.
This builder only renders widgets in Qt's offscreen platform; it never captures the desktop.
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import os
import sys
import tempfile
import time
import tomllib
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONTENT = HERE / "qt_core.toml"
TEMPLATE = HERE / "template.html"
OUTPUT = HERE.parent / "src" / "master_front_end" / "assets" / "guided-tour.html"
WINDOW_SIZE = (1300, 800)


def _environment(folder: Path) -> None:
    for name in ("appdata", "localappdata", "modules"):
        (folder / name).mkdir()
    os.environ["APPDATA"] = str(folder / "appdata")
    os.environ["LOCALAPPDATA"] = str(folder / "localappdata")
    os.environ["OPEN_ERP_MODULES_HOME"] = str(folder / "modules")
    os.environ["OPEN_ERP_QT_SETTINGS"] = str(folder / "qt-settings.ini")
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    if Path(r"C:\Windows\Fonts").is_dir():
        os.environ["QT_QPA_FONTDIR"] = r"C:\Windows\Fonts"


class QtHarvester:
    def __init__(self, folder: Path) -> None:
        from PySide6.QtCore import QSettings
        from PySide6.QtGui import QFont, QFontDatabase
        from PySide6.QtWidgets import QApplication

        from erp_api.client import ApiClient
        from erp_api.local import LocalApiServer
        from erp_api.access import FULL_ACCESS
        from master_front_end.example_data import build_example_database, build_example_inspection
        from master_qt.connection import WorkspaceSession
        from master_qt.shell import MasterQtShell
        from qms_common.database import configure_database
        from qms_common.document_store import to_relative

        self.configure_database = configure_database
        self.database = build_example_database(folder / "Tour Example.sqlite3", today=date.today())
        configure_database(self.database)
        documents = folder / "Tour Documents"
        self.inspection_key = to_relative(documents, build_example_inspection(documents, today=date.today()))
        self.server = LocalApiServer()
        self.client = ApiClient(self.server.base_url, self.server.token)
        self.app = QApplication.instance() or QApplication([])
        self.app.setStyle("Fusion")
        if "Segoe UI" in QFontDatabase.families():
            # Offscreen Qt otherwise uses the first installed family, which differs between PCs.
            self.app.setFont(QFont("Segoe UI", 9))
        session = WorkspaceSession(self.client, FULL_ACCESS, "Tour Example", local_server=self.server)
        settings = QSettings(str(folder / "qt-settings.ini"), QSettings.Format.IniFormat)
        self.window = MasterQtShell(session=session, settings=settings)
        self.window.resize(*WINDOW_SIZE)
        self.window.show()
        self.settle(300)

    def settle(self, milliseconds: int = 250) -> None:
        from PySide6.QtCore import QElapsedTimer

        timer = QElapsedTimer()
        timer.start()
        while timer.elapsed() < milliseconds:
            self.app.processEvents()
            time.sleep(0.005)

    def wait_idle(self, page) -> None:
        deadline = time.monotonic() + 20
        stable = 0
        while time.monotonic() < deadline:
            self.app.processEvents()
            if not getattr(page, "busy", False):
                stable += 1
                if stable >= 5:
                    self.settle(150)
                    return
            else:
                stable = 0
            time.sleep(0.01)
        raise RuntimeError(f"{type(page).__name__} did not finish loading for the guided tour.")

    def prepare(self, name: str, page):
        if name in ("part", "assembly_part"):
            part_number = "EX-500" if name == "assembly_part" else "EX-200"
            build = next(
                row for row in self.client.part_build_summaries(include_obsolete=True)
                if row["part_number"] == part_number
            )
            page.open_part_for(build["customer"], build["part_number"], build["revision"], build["id"])
        elif name in ("quote", "assembly_quote"):
            quote_number = "EX-Q-007" if name == "assembly_quote" else "EX-Q-002"
            quote = next(row for row in self.client.quote_summaries() if row["quote_number"] == quote_number)
            page.load_quote(quote["id"])
        elif name in ("po", "po_release", "job", "assembly_job"):
            if name == "po_release":
                summary = next(
                    row for row in self.client.purchase_order_summaries()
                    if row["display_number"] == "EX-BL-001-R02"
                )
            else:
                po_number = "EX-PO-005" if name == "assembly_job" else "EX-PO-002"
                summary = next(
                    row for row in self.client.purchase_order_summaries()
                    if row["po_number"] == po_number and row["order_type"] == "Standard"
                )
            if name in ("job", "assembly_job"):
                order = self.client.purchase_order(summary["id"])
                page.load_order(summary["id"], order.line_items[0].entity_id)
            else:
                page.load_purchase_order(summary["id"])
        elif name == "invoice":
            invoice = next(row for row in self.client.invoice_summaries() if row["invoice_number"] == "EX-INV-003")
            page.load_invoice(invoice["id"])
        elif name in ("schedule", "schedule_by_po"):
            from master_qt.master_schedule import SCHEDULE_IDS
            from master_qt.widgets import tree_items

            if name == "schedule_by_po":
                page.view_group.button(1).click()
                page.expand_button.click()
            part = "EX-510" if name == "schedule_by_po" else "EX-300"
            column = SCHEDULE_IDS.index("part")
            item = next(row for row in tree_items(page.schedule_tree) if row.text(column) == part)
            page.schedule_tree.setCurrentItem(item, column)
        elif name == "blankets":
            self.select_tab(page, "Blankets")
            page.blanket_tree.setCurrentItem(page.blanket_tree.topLevelItem(0))
        elif name == "shop_board":
            card = next(card for card in page.board.shown if card.row.part_number == "EX-300")
            page.board.select(card.row.line_id)
            self.wait_idle(page.board.panel)
        elif name == "inspection":
            from master_qt import job_store

            job = job_store.read(self.client, self.inspection_key)
            page.job_info._show(job)
            page._job_loaded(job)
            page._start_in_process = lambda: None
            page._start_inspection = lambda: None
            page.results.refresh = lambda: None
        else:
            raise ValueError(f"Unknown Qt tour setup: {name}")
        self.wait_idle(page)
        if name == "assembly_job":
            page.component_group.set_expanded(True, animate=False)

    def select_tab(self, page, name: str) -> None:
        index = next((i for i in range(page.tabs.count()) if page.tabs.tabText(i) == name), None)
        if index is None:
            raise ValueError(f"{type(page).__name__} has no tab named {name!r}.")
        page.tabs.setCurrentIndex(index)
        self.settle(250)

    def scroll_to(self, page, label: str) -> None:
        from PySide6.QtWidgets import QAbstractButton, QScrollArea

        target = next((button for button in page.findChildren(QAbstractButton) if button.text() == label), None)
        if target is None:
            raise RuntimeError(f"{type(page).__name__} has no button named {label!r}.")
        parent = target.parentWidget()
        while parent is not None:
            if isinstance(parent, QScrollArea):
                parent.ensureWidgetVisible(target)
                self.settle(250)
                return
            parent = parent.parentWidget()
        raise RuntimeError(f"Could not find the scroll area containing {label!r}.")

    def screenshot(self) -> tuple[str, int, int]:
        from PySide6.QtCore import QBuffer, QIODevice

        pixmap = self.window.grab()
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        if not pixmap.save(buffer, "PNG"):
            raise RuntimeError("Qt could not encode a guided-tour screenshot.")
        return base64.b64encode(bytes(buffer.data())).decode("ascii"), pixmap.width(), pixmap.height()

    def controls(self) -> list[dict]:
        from PySide6.QtCore import QPoint, QRect
        from PySide6.QtWidgets import (
            QAbstractButton, QAbstractItemView, QComboBox, QGroupBox, QLineEdit, QTabWidget,
            QToolButton, QTreeWidget, QWidget,
        )

        from master_qt.kanban_board import CardWidget
        from master_qt.sidebar import NavigationButton

        found = []

        def add(kind: str, target: str, widget, rect=None) -> None:
            bounds = rect or widget.rect()
            origin = widget.mapTo(self.window, bounds.topLeft())
            bounds = QRect(origin, bounds.size()).intersected(self.window.rect())
            if bounds.width() < 6 or bounds.height() < 6:
                return
            found.append({
                "kind": kind, "target": " ".join(target.split()),
                "x": bounds.x(), "y": bounds.y(), "w": bounds.width(), "h": bounds.height(),
            })

        for widget in self.window.findChildren(QWidget):
            if not widget.isVisible():
                continue
            if isinstance(widget, NavigationButton):
                add("nav", widget.accessibleName(), widget)
            elif isinstance(widget, CardWidget) and widget.property("selected"):
                add("card", widget.accessibleName(), widget)
            elif isinstance(widget, QGroupBox) and widget.title():
                add("group", widget.title(), widget)
            elif isinstance(widget, QLineEdit):
                target = widget.accessibleName()
                if target:
                    add("field", target, widget)
            elif isinstance(widget, QComboBox):
                target = widget.accessibleName()
                if target:
                    add("field", target, widget)
            elif isinstance(widget, QTabWidget):
                tab_bar = widget.tabBar()
                for index in range(widget.count()):
                    add("tab", widget.tabText(index), tab_bar, tab_bar.tabRect(index))
            elif isinstance(widget, QAbstractItemView):
                target = widget.accessibleName() or widget.objectName()
                if target:
                    add("table", target, widget)
                if isinstance(widget, QTreeWidget) and (selected := widget.selectedItems()):
                    row = widget.visualItemRect(selected[0]).intersected(widget.viewport().rect())
                    if not row.isEmpty():
                        add("row", "Selected row", widget.viewport(), row)
            elif isinstance(widget, QAbstractButton):
                target = widget.text() or widget.accessibleName()
                if isinstance(widget, QToolButton) and not target:
                    target = widget.toolTip().split(":", 1)[0]
                if target:
                    add("button", target, widget)
        return found

    def close(self) -> None:
        self.window.hide()
        self.window.deleteLater()
        self.app.sendPostedEvents()
        self.app.processEvents()
        self.server.stop()
        self.configure_database(None)


def _legacy_data() -> dict:
    output = OUTPUT.read_text(encoding="utf-8")
    marker = "const TOUR = "
    start = output.index(marker) + len(marker)
    data, _end = json.JSONDecoder().raw_decode(output[start:])
    return data


def _render_page(harvester: QtHarvester, page_config: dict, inventory: bool) -> dict:
    module = page_config["module"]
    if not harvester.window.open_module(module):
        raise RuntimeError(f"Qt module {module!r} is unavailable in the example workspace.")
    page = harvester.window.pages[module]
    harvester.wait_idle(page)
    if setup := page_config.get("prepare"):
        harvester.prepare(setup, page)
    if page_config.get("select_quote_line") and page.lines.rowCount():
        page.lines.selectRow(0)
        harvester.settle(100)
    if tab := page_config.get("tab"):
        harvester.select_tab(page, tab)
    if target := page_config.get("scroll_to"):
        harvester.scroll_to(page, target)
    harvester.settle(300)
    controls = harvester.controls()
    if inventory:
        print(f"\n{page_config['title']} ({module})")
        for control in controls:
            print(f"  {control['kind']}:{control['target']}")
        return {}
    hotspots = []
    for spec in page_config.get("hotspots", []):
        control = next((
            item for item in controls
            if item["kind"] == spec["kind"] and item["target"] == spec["target"]
        ), None)
        if control is None:
            raise RuntimeError(
                f"{page_config['title']}: could not find {spec['kind']}:{spec['target']}"
            )
        hotspots.append({
            **{key: control[key] for key in ("x", "y", "w", "h")},
            "label": spec["label"], "what": " ".join(spec["what"].split()),
            "links": " ".join(spec.get("links", "").split()),
        })
    image, width, height = harvester.screenshot()
    print(f"  {page_config['title']}: captured {len(hotspots)} hotspots")
    return {
        "section": page_config.get("section", ""), "title": page_config["title"],
        "intro": " ".join(page_config.get("intro", "").split()), "image": image,
        "width": width, "height": height, "hotspots": hotspots, "legacy": False,
    }


def build(inventory: bool) -> int:
    config = tomllib.loads(CONTENT.read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix="open-erp-qt-tour-") as folder:
        _environment(Path(folder))
        harvester = QtHarvester(Path(folder))
        try:
            refreshed = [_render_page(harvester, page, inventory) for page in config["page"]]
        finally:
            harvester.close()
    if inventory:
        return 0

    data = _legacy_data()
    replacements = {}
    for source, rendered in zip(config["page"], refreshed):
        # A previous refresh may already have renamed the page to its Qt title.
        replacements[source["replace"]] = replacements[source["title"]] = (source["replace"], rendered)
    found = set()
    for index, page in enumerate(data["pages"]):
        replacement = replacements.get(page["title"])
        if replacement is not None:
            data["pages"][index] = replacement[1]
            found.add(replacement[0])
        else:
            page["legacy"] = True
            if not page["section"].startswith("Legacy Tk"):
                page["section"] = f"Legacy Tk - {page['section']}"
    missing = {source["replace"] for source in config["page"]} - found
    if missing:
        raise RuntimeError("Existing tour is missing pages to replace: " + ", ".join(sorted(missing)))
    from master_front_end import __version__

    data["version"] = __version__
    data["built"] = date.today().isoformat()
    data["legacyChecklist"] = True
    source = TEMPLATE.read_text(encoding="utf-8")
    output = source.replace(
        "/*TOUR_DATA*/null", json.dumps(data, separators=(",", ":")).replace("</", "<\\/"),
    ).replace("{{VERSION}}", html.escape(data["version"]))
    OUTPUT.write_text(output, encoding="utf-8", newline="\n")
    print(f"Wrote {OUTPUT} ({OUTPUT.stat().st_size // 1024} KB, {len(data['pages'])} pages)")
    print(f"Refreshed {len(refreshed)} Qt pages; remaining pages and checklist are marked Legacy Tk.")
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory", action="store_true", help="list controls on the Qt tour pages")
    raise SystemExit(build(parser.parse_args().inventory))
