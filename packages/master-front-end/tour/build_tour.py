"""Build the guided tour HTML from the running app.

Opens the suite on a throwaway copy of the example database (dark theme, temporary settings),
screenshots each page listed in ``content.toml`` and records where its buttons, tabs and lists
are, then writes one self-contained HTML file.

    python packages\\master-front-end\\tour\\build_tour.py              # build the tour
    python packages\\master-front-end\\tour\\build_tour.py --inventory  # list every control

The window must stay visible while it runs (it is kept on top); screenshots are taken from the
screen. Controls on a page that have no description are listed at the end so the content file
can be kept complete.
"""

from __future__ import annotations

import argparse
import base64
import html
import io
import json
import os
import re
import sys
import tempfile
import tomllib
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONTENT = HERE / "content.toml"
TEMPLATE = HERE / "template.html"
OUTPUT = HERE.parent / "src" / "master_front_end" / "assets" / "guided-tour.html"
WINDOW = (1300, 800)
SHELL = "_shell"
DESCRIBED_KINDS = ("button", "tab", "check", "option", "menu", "sidebar", "list")


def _isolate_settings(folder: Path) -> None:
    """Point settings and the default database somewhere disposable before any app import."""
    for name in ("appdata", "localappdata"):
        (folder / name).mkdir()
    os.environ["APPDATA"] = str(folder / "appdata")
    os.environ["LOCALAPPDATA"] = str(folder / "localappdata")
    os.environ["OPEN_ERP_DATABASE_PATH"] = str(folder / "not-used.sqlite3")
    os.environ["OPEN_ERP_MODULES_HOME"] = str(folder / "modules")


def _silence_dialogs() -> None:
    from tkinter import filedialog, messagebox, simpledialog

    def fail_dialog(*args, **kwargs):
        raise RuntimeError(f"Tour error dialog: {args or kwargs}")

    for target, names, answer in (
        (messagebox, ("showinfo", "showwarning"), None),
        (messagebox, ("askyesno", "askokcancel", "askyesnocancel", "askretrycancel", "askquestion"), False),
        (simpledialog, ("askstring", "askinteger", "askfloat"), None),
        (filedialog, ("askopenfilename", "askopenfilenames", "asksaveasfilename", "askdirectory"), ""),
    ):
        for name in names:
            setattr(target, name, lambda *_a, _answer=answer, **_k: _answer)
    messagebox.showerror = fail_dialog


def _dpi_aware() -> None:
    """Make Tk report physical pixels so window coordinates match the screen grab under display scaling."""
    if sys.platform == "win32":
        import ctypes

        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except (AttributeError, OSError):
            ctypes.windll.user32.SetProcessDPIAware()


def _key(text) -> str:
    """A control's name as the tour content refers to it (a changing count like "(2 due)" is dropped)."""
    name = " ".join(str(text).replace("\n", " ").split())
    return re.sub(r"\s*\(\d+ due\)$", "", name)


def _prose(text: str) -> str:
    """Join TOML-wrapped lines; a blank line still starts a new paragraph."""
    return "\n\n".join(" ".join(part.split()) for part in str(text).strip().split("\n\n") if part.strip())


def _walk(widget):
    for child in widget.winfo_children():
        yield child
        yield from _walk(child)


def _first(rows: list[dict], **match) -> dict:
    for row in rows:
        if all(row.get(key) == value for key, value in match.items()):
            return row
    raise SystemExit(f"Example record not found: {match}")


def _add_assembly_example(today: date) -> None:
    """Add one assembly order to the disposable copy of the example database.

    The shipped example database has no assembly, so the Sub Component, assembly pricing,
    Assembly Components and Schedule component screens get theirs here (tour only).
    """
    from job_traveler.persistence import save_job_tree
    from job_traveler.traveler_factory import build_job_tree
    from part_builder.operation_rates import OperationRates
    from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
    from part_builder.persistence import PartBuildStore
    from po_builder.persistence import PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder
    from quote_builder.persistence import QuoteStore
    from quote_builder.quote_model import QuantityTier, Quote

    rates = OperationRates()
    summaries = PartBuildStore.list_summaries()
    boss = PartBuildStore.load(_first(summaries, part_number="EX-200")["id"])
    spacer = PartBuildStore.load(_first(summaries, part_number="EX-100", revision="B")["id"])
    assembly = PartBuild(
        customer=boss.customer, part_number="EX-500", revision="A",
        description="Actuator assembly - boss with two spacers",
        operation_lines=[
            OperationLine(op_type="Hand Work", description="Press spacers onto the boss", total_minutes=6),
            OperationLine(op_type="Inspect", description="Final inspection of the assembly", total_minutes=2),
        ],
    )
    for component, quantity in ((boss, 1), (spacer, 2)):
        step = OperationLine(op_type="Sub Component")
        assembly.operation_lines.insert(len(assembly.operation_lines) - 2, step)
        assembly.expense_lines.append(ExpenseLine(
            name="Sub Component", linked_operation_id=step.entity_id,
            component_build_id=component.entity_id, component_quantity=quantity,
        ))
    assembly.sync_non_value_add_expenses(rates)
    PartBuildStore.save(assembly)

    base = QuoteStore.load(_first(QuoteStore.list_summaries(), quote_number="EX-Q-002")["id"])
    quote = Quote(
        customer=base.customer, customer_code=base.customer_code, quote_number="EX-Q-007",
        date_requested=base.date_requested, requested_by=base.requested_by,
        salesperson_id=base.salesperson_id, lead_time_weeks=6,
        quantity_tiers=[QuantityTier(quantity=q, markup_percent=m) for q, m in ((20, 35), (50, 25), (100, 18))],
    )
    quote.stage_part_build(assembly, rates)
    for quantity in (20, 50):
        quote.add_line_item(quantity)
    QuoteStore.save(quote)

    order = PurchaseOrder(po_number="EX-PO-005", customer=assembly.customer, date_received=today.isoformat())
    order.add_line_item("EX-500", "A", 20, (today + timedelta(days=14)).isoformat(), assembly.entity_id,
                        unit_price=quote.line_items[0].price_each)
    PurchaseOrderStore.save(order)
    line = order.line_items[0]
    save_job_tree(build_job_tree(
        assembly, line.quantity, line.due_date, order.customer, order.po_number, order.entity_id, line.entity_id,
    ))


class Harvester:
    def __init__(self, folder: Path):
        import tkinter as tk

        from master_front_end.example_data import build_example_database, build_example_inspection
        from master_front_end.shell import MasterShell
        from qms_common.database import configure_database
        from qms_common.theme import DARK, apply_theme, save_theme_preference

        database = build_example_database(folder / "Tour Example.sqlite3", today=date.today())
        configure_database(database)
        _add_assembly_example(date.today())
        # Settings are isolated, so the default document-root registry is disposable too.
        self.inspection_job = build_example_inspection(folder / "Tour Documents", today=date.today())
        # The example document folder makes the monthly cleanup reminder due; acknowledge it like a user would
        # so its banner never covers the screenshots.
        from part_builder.folder_cleanup import root_identity
        from qms_common.document_cleanup import acknowledge_reminder
        from qms_common.document_store import current_document_root
        acknowledge_reminder(root_identity(current_document_root()))
        save_theme_preference(DARK)
        self.tk = tk
        self.root = tk.Tk()
        self.callback_errors: list[str] = []
        self.root.report_callback_exception = lambda _kind, error, _tb: self.callback_errors.append(str(error))
        apply_theme(self.root, DARK)
        self.shell = MasterShell(self.root)
        scale = self.root.winfo_fpixels("1i") / 96
        width, height = (round(size * scale) for size in WINDOW)
        self.root.geometry(f"{width}x{height}+20+20")
        self.root.attributes("-topmost", True)
        self.settle(500)

    def settle(self, delay_ms: int = 250) -> None:
        end = int(self.root.tk.call("clock", "milliseconds")) + delay_ms
        while int(self.root.tk.call("clock", "milliseconds")) < end:
            self.root.update()
        self.root.update_idletasks()
        if self.callback_errors:
            raise RuntimeError("Tour callback error: " + "; ".join(self.callback_errors))

    def close(self) -> None:
        from qms_common.database import configure_database

        if self.shell.session_timeout is not None:
            self.shell.session_timeout.stop()
        self.shell._cancel_backup()
        self.root.destroy()
        configure_database(None)

    # ---- navigation -------------------------------------------------------------------------

    def show(self, module: str, tabs: list[str]) -> None:
        if module != SHELL:
            self.shell.open_module(module)
            self.settle()
        container = self.shell._containers[self.shell._active_module_id]
        for tab in tabs:
            notebook, index = self._find_tab(container, tab)
            if notebook is None:
                raise SystemExit(f"{module}: no visible tab named {tab!r}")
            notebook.select(index)
            self.settle()
            container = notebook.nametowidget(notebook.tabs()[index])
        self.settle(400)

    @staticmethod
    def _find_tab(widget, text):
        from tkinter import ttk

        for child in _walk(widget):
            if isinstance(child, ttk.Notebook) and child.winfo_viewable():
                for index, tab_id in enumerate(child.tabs()):
                    if _key(child.tab(tab_id, "text")) == text:
                        return child, index
        return None, None

    # ---- example records shown in the screenshots -------------------------------------------

    def prepare(self, name: str) -> None:
        from master_front_end import module_registry as registry

        frames = registry._content
        if name == "part":
            from part_builder.persistence import PartBuildStore
            build = _first(PartBuildStore.list_summaries(), part_number="EX-200")
            frames["part_builder"].open_part_for(build["customer"], build["part_number"], build["revision"], build["id"])
        elif name == "quote":
            from quote_builder.gui import QuoteBuilderFrame
            from quote_builder.persistence import QuoteStore
            quote = _first(QuoteStore.list_summaries(), quote_number="EX-Q-002")
            frame = next(w for w in _walk(self.shell._containers["quote_builder"]) if isinstance(w, QuoteBuilderFrame))
            frame._open_quote_id(quote["id"])
        elif name in ("po", "job"):
            from po_builder.persistence import PurchaseOrderStore
            order = _first(PurchaseOrderStore.list_summaries(), po_number="EX-PO-002")
            if name == "po":
                frames["po_builder"].open_po_id(order["id"])
            else:
                line = PurchaseOrderStore.load(order["id"]).line_items[0]
                frames["job_traveler"].open_po_line(order["id"], line.entity_id)
        elif name == "po_release":
            from po_builder.persistence import PurchaseOrderStore
            release = _first(PurchaseOrderStore.list_summaries(), display_number="EX-BL-001-R02")
            frames["po_builder"].open_po_id(release["id"])
        elif name == "invoice":
            from invoicing.persistence import InvoiceStore
            frames["invoicing"].open_invoice_id(_first(InvoiceStore.list_summaries(), invoice_number="EX-INV-003")["id"])
        elif name == "inspection":
            from inspection_front_end.gui.job_info import JobInfoFrame
            frame = next(w for w in _walk(self.shell._containers["inspection_front_end"])
                         if isinstance(w, JobInfoFrame))
            frame.load_job(self.inspection_job)
            self.settle(400)
            from inspection_front_end.gui.inspection import InspectionFrame
            # The modal Assign Equipment review would block the harvester; show the job as already reviewed.
            for inspection in _walk(self.shell._containers["inspection_front_end"]):
                if isinstance(inspection, InspectionFrame):
                    inspection._equipment_reviewed = True
        elif name == "tool_item":
            from tooling_library.gui import ToolingLibraryFrame
            from tooling_library.persistence import ToolingStore
            frame = next(w for w in _walk(self.shell._containers["tooling_library"])
                         if isinstance(w, ToolingLibraryFrame))
            item = next(i for i in ToolingStore.items().values() if i.description == "1/4 inch carbide end mill")
            frame.show_item(item.entity_id)
        elif name == "assembly_part":
            from part_builder.persistence import PartBuildStore
            build = _first(PartBuildStore.list_summaries(), part_number="EX-500")
            frames["part_builder"].open_part_for(build["customer"], build["part_number"], build["revision"], build["id"])
        elif name == "assembly_quote":
            from quote_builder.gui import QuoteBuilderFrame
            from quote_builder.persistence import QuoteStore
            quote = _first(QuoteStore.list_summaries(), quote_number="EX-Q-007")
            frame = next(w for w in _walk(self.shell._containers["quote_builder"]) if isinstance(w, QuoteBuilderFrame))
            frame._open_quote_id(quote["id"])
            frame.line_item_quantity_var.set("20")
            frame._refresh_line_item_preview()
        elif name == "assembly_job":
            from po_builder.persistence import PurchaseOrderStore
            order = _first(PurchaseOrderStore.list_summaries(), po_number="EX-PO-005")
            line = PurchaseOrderStore.load(order["id"]).line_items[0]
            frames["job_traveler"].open_po_line(order["id"], line.entity_id)
        elif name == "schedule_by_po":
            from master_schedule.gui import MasterScheduleFrame
            frame = next(w for w in _walk(self.shell._containers["master_schedule"])
                         if isinstance(w, MasterScheduleFrame))
            frame.schedule_view.set("By PO")
            self.settle(400)
            frame._expand_orders(True)
        elif name == "schedule_row":
            from tkinter import ttk
            tree = next(w for w in _walk(self.shell._containers["master_schedule"])
                        if isinstance(w, ttk.Treeview) and w.winfo_viewable())
            rows = [row for row in tree.get_children() if not tree.get_children(row)] or list(tree.get_children())
            if rows:
                tree.selection_set(rows[-1])
                tree.focus(rows[-1])
                tree.event_generate("<<TreeviewSelect>>")
        else:
            raise SystemExit(f"Unknown prepare step {name!r}")
        self.settle(400)

    def _visible(self, kind):
        found = [w for w in _walk(self.root) if isinstance(w, kind) and w.winfo_viewable()]
        return sorted(found, key=lambda w: (w.winfo_rooty() // 8, w.winfo_rootx()))

    def scroll_to(self, label: str) -> None:
        from qms_common.report_widgets import ScrollableTab
        from tkinter import ttk

        button = next((w for w in self._visible(ttk.Button) if _key(w.cget("text")) == label), None)
        if button is None:
            raise RuntimeError(f"No button named {label!r} to scroll into view")
        parent = button.master
        while parent is not None:
            if isinstance(parent, ScrollableTab):
                offset = button.winfo_rooty() - parent.content.winfo_rooty()
                parent.canvas.yview_moveto(
                    max(0, offset - parent.canvas.winfo_height() // 2) / parent.content.winfo_height()
                )
                self.settle(400)
            parent = parent.master

    def select_row(self, list_name: str, match: tuple[str, ...] = ()) -> None:
        """Select the first row of the top-most visible list headed ``list_name`` whose values
        include every string in ``match``."""
        from tkinter import ttk

        tree = next((t for t in self._visible(ttk.Treeview) if _key(self._list_name(t)) == list_name), None)
        rows = tree.get_children() if tree is not None else ()
        rows = [r for r in rows if all(m in [str(v) for v in tree.item(r, "values")] for m in match)]
        if not rows:
            raise SystemExit(f"No rows matching {match!r} in a visible list named {list_name!r}")
        tree.selection_set(rows[0])
        tree.focus(rows[0])
        tree.see(rows[0])
        tree.event_generate("<<TreeviewSelect>>")
        self.settle(400)

    def invoke(self, label: str) -> None:
        from tkinter import ttk

        button = next((b for b in self._visible((ttk.Button, self.tk.Button)) if _key(b.cget("text")) == label), None)
        if button is None:
            raise SystemExit(f"No visible button {label!r}")
        button.invoke()
        self.settle(400)

    # ---- capture ----------------------------------------------------------------------------

    def screenshot(self) -> tuple[bytes, int, int]:
        from PIL import ImageGrab

        self.root.lift()
        self.settle(250)
        x, y = self.root.winfo_rootx(), self.root.winfo_rooty()
        width, height = self.root.winfo_width(), self.root.winfo_height()
        image = ImageGrab.grab((x, y, x + width, y + height), all_screens=True)
        buffer = io.BytesIO()
        image.convert("RGB").save(buffer, "PNG", optimize=True)
        return buffer.getvalue(), image.width, image.height

    def controls(self) -> list[dict]:
        """Every visible button, check box, tab, list and canvas, in window coordinates."""
        from tkinter import ttk

        tk = self.tk
        left, top = self.root.winfo_rootx(), self.root.winfo_rooty()
        width, height = self.root.winfo_width(), self.root.winfo_height()
        found: list[dict] = []

        def add(kind, text, x, y, w, h):
            x0, y0 = max(x - left, 0), max(y - top, 0)
            x1, y1 = min(x - left + w, width), min(y - top + h, height)
            if x1 - x0 < 6 or y1 - y0 < 6:
                return
            found.append(dict(kind=kind, text=_key(text), x=x0, y=y0, w=x1 - x0, h=y1 - y0))

        for widget in _walk(self.root):
            try:
                if not widget.winfo_ismapped() or not widget.winfo_viewable():
                    continue
            except tk.TclError:
                continue
            x, y, w, h = widget.winfo_rootx(), widget.winfo_rooty(), widget.winfo_width(), widget.winfo_height()
            if isinstance(widget, (ttk.Button, tk.Button)):
                add("button", widget.cget("text") or widget.winfo_name(), x, y, w, h)
            elif isinstance(widget, (ttk.Checkbutton, tk.Checkbutton)):
                add("check", widget.cget("text"), x, y, w, h)
            elif isinstance(widget, (ttk.Radiobutton, tk.Radiobutton)):
                add("option", widget.cget("text"), x, y, w, h)
            elif isinstance(widget, (ttk.Menubutton, tk.Menubutton)):
                add("menu", widget.cget("text"), x, y, w, h)
            elif isinstance(widget, ttk.Treeview):
                add("list", self._list_name(widget), x, y, w, h)
            elif isinstance(widget, ttk.Notebook):
                for box in self._tab_boxes(widget):
                    add("tab", *box)
        return found

    @staticmethod
    def _list_name(tree) -> str:
        for column in tree.cget("columns"):
            heading = _key(tree.heading(column, "text"))
            if heading:
                return heading
        return tree.winfo_name()

    def _tab_boxes(self, notebook):
        """Tab header rectangles, found by probing the tab strip with ``identify``."""
        x0, y0, width = notebook.winfo_rootx(), notebook.winfo_rooty(), notebook.winfo_width()

        def index_at(column, row):
            try:
                value = notebook.tk.call(notebook._w, "identify", "tab", column, row)
            except self.tk.TclError:
                return None
            return None if value == "" else int(value)

        best = []
        for row in range(2, 80, 2):
            spans, current, start = [], None, 0
            for column in range(0, width + 2, 2):
                index = index_at(column, row) if column < width else None
                if index != current:
                    if current is not None:
                        spans.append((current, start, column))
                    current, start = index, column
            if len(spans) > len(best):
                best, best_row = spans, row
        boxes = []
        for index, a, b in best:
            probe = (a + b) // 2
            top = bottom = best_row
            while top > 0 and index_at(probe, top - 1) == index:
                top -= 1
            while bottom < 120 and index_at(probe, bottom + 1) == index:
                bottom += 1
            boxes.append((notebook.tab(notebook.tabs()[index], "text"), x0 + a, y0 + top, b - a, bottom - top + 1))
        return boxes

    def sidebar(self) -> list[dict]:
        """The whole module list as one area (individual rows would bury the screenshot)."""
        left, top = self.root.winfo_rootx(), self.root.winfo_rooty()
        listbox = self.shell.sidebar_list
        boxes = [listbox.bbox(row) for row, module in enumerate(self.shell._row_module_ids) if module]
        boxes = [box for box in boxes if box]
        if not boxes:
            return []
        y0 = min(box[1] for box in boxes)
        y1 = max(box[1] + box[3] for box in boxes)
        return [dict(kind="sidebar", text="sidebar", x=listbox.winfo_rootx() - left,
                     y=listbox.winfo_rooty() - top + y0, w=listbox.winfo_width(), h=y1 - y0)]


def _lookup(control: dict, items: dict[str, dict], seen: dict[str, int]):
    """Match ``kind:label`` or ``label``; ``#2``, ``#3``... address repeats, counted top to bottom."""
    name = f"{control['kind']}:{control['text']}"
    seen[name] = seen.get(name, 0) + 1
    occurrence = seen[name]
    keys = [f"{name}#{occurrence}", f"{control['text']}#{occurrence}"]
    if occurrence == 1:
        keys += [name, control["text"]]
    for key in keys:
        if key in items:
            return key, items[key]
    return None


SHARED_MENUS = {"Database", "View", "Help"}
# The shell's Back/Forward and To Do buttons sit on every page; they are described once, on Orientation.
SHARED_BUTTONS = {"◀ Back", "Forward ▶", "To Do"}


def build(inventory: bool) -> int:
    content = tomllib.loads(CONTENT.read_text(encoding="utf-8"))
    pages, missing, report = [], [], {}
    with tempfile.TemporaryDirectory(prefix="open-erp-tour-", ignore_cleanup_errors=True) as folder:
        _isolate_settings(Path(folder))
        _silence_dialogs()
        _dpi_aware()
        harvester = Harvester(Path(folder))
        try:
            for page in content["page"]:
                tabs = page.get("tabs", [])
                harvester.show(page["module"], tabs)
                if page.get("prepare"):
                    harvester.prepare(page["prepare"])
                for entry in page.get("select", []):
                    if isinstance(entry, str):
                        harvester.select_row(entry)
                    else:
                        harvester.select_row(entry["list"], tuple(entry.get("row", ())))
                for label in page.get("invoke", []):
                    harvester.invoke(label)
                if page.get("scroll_to"):
                    harvester.scroll_to(page["scroll_to"])
                controls = sorted(harvester.controls(), key=lambda c: (c["y"] // 8, c["x"])) + harvester.sidebar()
                name = f"{page['module']} > {' > '.join(tabs)}"
                if inventory:
                    report[name] = [f"{c['kind']}:{c['text']}" for c in controls if c["kind"] != "sidebar"]
                    continue
                items = {_key(key): value for key, value in page.get("items", {}).items()}
                ignore = {_key(key) for key in page.get("ignore", [])}
                used, hotspots, seen = set(), [], {}
                for control in controls:
                    hit = _lookup(control, items, seen)
                    if hit is None:
                        shared = ((control["kind"] == "menu" and control["text"] in SHARED_MENUS)
                                  or (control["kind"] == "button" and control["text"] in SHARED_BUTTONS))
                        ignored = f"{control['kind']}:{control['text']}" in ignore or control["text"] in ignore
                        if (control["kind"] in DESCRIBED_KINDS[:5] and not shared and not ignored
                                and not page.get("partial")):
                            missing.append(f"{page['title']}: {control['kind']}:{control['text']}")
                        continue
                    key, item = hit
                    if key in used:
                        continue
                    used.add(key)
                    hotspots.append(dict(
                        x=control["x"], y=control["y"], w=control["w"], h=control["h"],
                        label=item.get("label", control["text"]), what=_prose(item["what"]),
                        links=_prose(item.get("links", "")),
                    ))
                for key in sorted(set(items) - used):
                    missing.append(f"{page['title']}: described but not on screen: {key!r}")
                image, width, height = harvester.screenshot()
                pages.append(dict(
                    section=page.get("section", ""), title=page["title"], intro=_prose(page.get("intro", "")),
                    image=base64.b64encode(image).decode("ascii"), width=width, height=height, hotspots=hotspots,
                ))
                print(f"  {page['title']}: {len(hotspots)} hotspots")
        finally:
            harvester.close()
    if inventory:
        print(json.dumps(report, indent=1))
        return 0
    checklist = [dict(title=item["title"], steps=_prose(item["steps"])) for item in content.get("checklist", [])]
    data = dict(pages=pages, checklist=checklist, version=_version(),
                built=date.today().isoformat())
    output = TEMPLATE.read_text(encoding="utf-8").replace(
        "/*TOUR_DATA*/null", json.dumps(data, separators=(",", ":")).replace("</", "<\\/"),
    ).replace("{{VERSION}}", html.escape(data["version"]))
    OUTPUT.write_text(output, encoding="utf-8", newline="\n")
    print(f"Wrote {OUTPUT} ({OUTPUT.stat().st_size // 1024} KB, {len(pages)} pages)")
    if missing:
        print(f"\n{len(missing)} controls without a description (not shown in the tour):")
        for line in missing:
            print("  ", line)
    return 0


def _version() -> str:
    from master_front_end import __version__

    return __version__


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--inventory", action="store_true", help="list each page's controls instead of building")
    sys.exit(build(parser.parse_args().inventory))
