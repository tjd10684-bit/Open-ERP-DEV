"""Import a Fusion 360 tool library (``.tools`` zip or ``.json``) into the catalog and assemblies.

Fusion stays the master for geometry: a re-import updates cutter/holder geometry, stick-out and
tool #, but never prices, suppliers, notes, names or components you added in Open ERP.
"""

from __future__ import annotations

import copy
import json
import re
import sqlite3
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from qms_common.database import begin_write, open_connection
from qms_common.machines import resolve_machine

from .model import FUSION_TYPES, HOLDER, Component, SupplierPrice, ToolAssembly, ToolItem, format_inches
from .persistence import ensure_schema, load_assemblies, load_items, write_assembly, write_item
from .suppliers import _name_key, match_supplier_name, registry_supplier_names

GEOMETRY_FIELDS = ("diameter_in", "shank_in", "flutes", "flute_length_in", "overall_length_in", "corner_radius_in",
                   "gauge_length_in")
# Filled from Fusion only while blank in Open ERP, so your edits win.
TEXT_FIELDS = ("description", "manufacturer", "manufacturer_part", "product_link", "grade", "taper",
               "collet_system")
NEW, UPDATED, UNCHANGED, MISSING = "New", "Updated", "Unchanged", "Missing in Fusion"


@dataclass
class FusionTool:
    guid: str
    description: str
    cutter: ToolItem
    holder: ToolItem | None
    tool_number: int | None
    stick_out_in: float | None


@dataclass
class PreviewRow:
    kind: str  # "Catalog" or "Assembly"
    action: str
    description: str
    detail: str = ""


@dataclass
class ImportResult:
    rows: list[PreviewRow] = field(default_factory=list)

    def count(self, kind: str, action: str) -> int:
        return sum(row.kind == kind and row.action == action for row in self.rows)

    def summary(self) -> str:
        parts = []
        for kind, label in (("Catalog", "catalog items"), ("Assembly", "assemblies")):
            counts = [f"{self.count(kind, action)} {action.lower()}" for action in (NEW, UPDATED, UNCHANGED, MISSING)
                      if self.count(kind, action)]
            parts.append(f"{label.capitalize()}: {', '.join(counts) or 'none'}")
        return ". ".join(parts) + "."


def machine_from_filename(path: Path) -> str:
    """``Shop - SYIL X7.tools`` -> ``SYIL X7``."""
    return Path(path).stem.rsplit(" - ", 1)[-1].strip()


def _scale(unit: object) -> float:
    return 1 / 25.4 if str(unit).casefold().startswith("mill") else 1.0


def _length(geometry: dict, key: str, scale: float) -> float | None:
    value = geometry.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    return round(value * scale, 5)


def _taper(text: str) -> str:
    match = re.search(r"\b(BT|CAT|SK|NT|HSK-?|R)\s?(\d{2,3}[A-F]?)\b", text, re.IGNORECASE)
    return f"{match.group(1)}{match.group(2)}".upper() if match else ""


def _collet_system(text: str) -> str:
    match = re.search(r"\b(ER|TG|DA|5C|R8)\s?(\d{0,3})\b", text, re.IGNORECASE)
    return f"{match.group(1)}{match.group(2)}".upper() if match else ""


def _holder(data: dict) -> ToolItem | None:
    if not isinstance(data, dict) or not (data.get("description") or data.get("product-id")):
        return None
    description = str(data.get("description") or "").strip()
    gauge = data.get("gaugeLength")
    return ToolItem(
        item_type=HOLDER, description=description, manufacturer=str(data.get("vendor") or ""),
        manufacturer_part=str(data.get("product-id") or ""), product_link=str(data.get("product-link") or ""),
        taper=_taper(description), collet_system=_collet_system(description), fusion_type="holder",
        gauge_length_in=round(gauge * _scale(data.get("unit")), 5) if isinstance(gauge, (int, float)) else None,
        suppliers=_vendor_supplier(data),
    )


def _vendor_supplier(data: dict) -> list[SupplierPrice]:
    vendor = str(data.get("vendor") or "").strip()
    part = str(data.get("product-id") or "").strip()
    return [SupplierPrice(supplier=vendor, supplier_part=part, is_preferred=True)] if vendor or part else []


def _cutter(data: dict) -> ToolItem:
    geometry = data.get("geometry") or {}
    scale = _scale(data.get("unit"))
    fusion_type = str(data.get("type") or "").strip()
    flutes = geometry.get("NOF")
    grade = str(data.get("GRADE") or "").strip() or str(data.get("BMC") or "").strip().upper()
    return ToolItem(
        item_type=FUSION_TYPES.get(fusion_type.casefold(), "Form Tool" if "mill" in fusion_type else "Other"),
        description=str(data.get("description") or "").strip(), manufacturer=str(data.get("vendor") or ""),
        manufacturer_part=str(data.get("product-id") or ""), product_link=str(data.get("product-link") or ""),
        diameter_in=_length(geometry, "DC", scale), shank_in=_length(geometry, "SFDM", scale),
        flutes=int(flutes) if isinstance(flutes, (int, float)) and flutes > 0 else None,
        flute_length_in=_length(geometry, "LCF", scale), overall_length_in=_length(geometry, "OAL", scale),
        corner_radius_in=_length(geometry, "RE", scale) or None, grade=grade, fusion_type=fusion_type,
        suppliers=_vendor_supplier(data),
    )


def read_library(path: Path) -> list[FusionTool]:
    path = Path(path)
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as archive:
                names = [name for name in archive.namelist() if name.lower().endswith(".json")]
                if not names:
                    raise ValueError("The Fusion library has no tools.json inside.")
                data = json.loads(archive.read(names[0]).decode("utf-8"))
        else:
            data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, zipfile.BadZipFile) as error:
        raise ValueError(f"Could not read the Fusion tool library:\n{error}") from error
    entries = data.get("data") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise ValueError("This is not a Fusion 360 tool library (no tool list found).")
    tools, seen = [], set()
    for entry in entries:
        if not isinstance(entry, dict) or str(entry.get("type", "")).casefold() == "holder":
            continue
        guid = str(entry.get("guid") or "").strip()
        if not guid or guid in seen:
            continue
        seen.add(guid)
        cutter = _cutter(entry)
        number = (entry.get("post-process") or {}).get("number")
        stick_out = _length(entry.get("geometry") or {}, "LB", _scale(entry.get("unit")))
        tools.append(FusionTool(
            guid=guid, description=cutter.description or cutter.item_type, cutter=cutter,
            holder=_holder(entry.get("holder")),
            tool_number=int(number) if isinstance(number, (int, float)) and number > 0 else None,
            stick_out_in=stick_out,
        ))
    return tools


def match_key(item: ToolItem, names: list[str] | None = None) -> tuple:
    """Use retained Fusion identity, or a supplier part # for manually created items.

    Part numbers are only unique per vendor, so a part key carries the vendor (normalized to its
    Contact Registry name when ``names`` is given); an unknown vendor is ``""``."""
    category = "holder" if item.item_type == HOLDER else "tool"
    if item.manufacturer_part:
        return category, "part", _vendor_key(item.manufacturer, names), item.manufacturer_part.casefold()
    supplier = next((supplier for supplier in item.suppliers if supplier.supplier_part), None)
    if supplier is not None:
        return category, "part", _vendor_key(supplier.supplier, names), supplier.supplier_part.casefold()
    return (category, "description", " ".join(item.description.casefold().split()),
            None if item.diameter_in is None else round(item.diameter_in, 4))


def _vendor_key(vendor: str, names: list[str] | None) -> str:
    vendor = match_supplier_name(vendor, names or []) if vendor.strip() else ""
    return _name_key(vendor) or vendor.strip().casefold()


class _Catalog:
    """Existing items by vendor + part # (each supplier part too), with a part-only fallback
    for records that never had a vendor recorded."""

    def __init__(self, items, names: list[str]) -> None:
        self.names = names
        self.by_key: dict[tuple, ToolItem] = {}
        self.by_part: dict[tuple[str, str], list[ToolItem]] = {}
        for item in items:
            self.add(item)

    def add(self, item: ToolItem) -> None:
        key = match_key(item, self.names)
        self.by_key.setdefault(key, item)
        category = key[0]
        keys = [key]
        for supplier in item.suppliers:
            if supplier.supplier_part:
                extra = (category, "part", _vendor_key(supplier.supplier, self.names), supplier.supplier_part.casefold())
                self.by_key.setdefault(extra, item)
                keys.append(extra)
        for part_key in keys:
            if part_key[1] != "part":
                continue
            bucket = self.by_part.setdefault((category, part_key[3]), [])
            if not any(other is item for other in bucket):
                bucket.append(item)

    def find(self, incoming: ToolItem) -> ToolItem | None:
        key = match_key(incoming, self.names)
        found = self.by_key.get(key)
        if found is not None or key[1] != "part":
            return found
        category, _kind, vendor, part = key
        if vendor:
            # The same part # recorded with no vendor is taken to be this vendor's.
            return self.by_key.get((category, "part", "", part))
        candidates = self.by_part.get((category, part), [])
        return candidates[0] if len(candidates) == 1 else None


def _merge(existing: ToolItem, incoming: ToolItem) -> list[str]:
    """Copy Fusion geometry onto ``existing``; return the changed field names."""
    changed = []
    for name in GEOMETRY_FIELDS:
        value = getattr(incoming, name)
        if value is not None and getattr(existing, name) != value:
            setattr(existing, name, value)
            changed.append(name)
    for name in TEXT_FIELDS:
        value = getattr(incoming, name)
        if value and not getattr(existing, name):
            setattr(existing, name, value)
            changed.append(name)
    if incoming.fusion_type and existing.fusion_type != incoming.fusion_type:
        existing.fusion_type = incoming.fusion_type
        changed.append("fusion_type")
    return changed


def _label(name: str) -> str:
    return name.replace("_in", "").replace("_", " ")


def _reconcile(connection: sqlite3.Connection, tools: list[FusionTool], machine: str, write: bool) -> ImportResult:
    result = ImportResult()
    selected_machine = resolve_machine(connection, machine, create=write and bool(tools))
    machine_id = selected_machine.entity_id if selected_machine is not None else None
    machine = selected_machine.name if selected_machine is not None else machine
    items = load_items(connection)
    names = registry_supplier_names(connection)
    catalog = _Catalog(items.values(), registry_supplier_names(connection, active_only=False))
    item_actions: dict[str, str] = {}

    def resolve(incoming: ToolItem) -> ToolItem:
        existing = catalog.find(incoming)
        if existing is None:
            incoming = copy.deepcopy(incoming)
            for supplier in incoming.suppliers:
                supplier.supplier = match_supplier_name(supplier.supplier, names)
            catalog.add(incoming)
            item_actions[incoming.entity_id] = NEW
            source = "; ".join(" / ".join(value for value in (supplier.supplier, supplier.supplier_part) if value)
                               for supplier in incoming.suppliers)
            result.rows.append(PreviewRow("Catalog", NEW, incoming.label(),
                                          "; ".join(value for value in (source, _needs(incoming)) if value)))
            if write:
                write_item(connection, incoming)
            return incoming
        if existing.entity_id in item_actions:
            return existing
        changed = _merge(existing, incoming)
        action = UPDATED if changed else UNCHANGED
        item_actions[existing.entity_id] = action
        detail = ("changed: " + ", ".join(_label(name) for name in changed)) if changed else ""
        result.rows.append(PreviewRow("Catalog", action, existing.label(),
                                      "; ".join(part for part in (detail, _needs(existing)) if part)))
        if write and changed:
            write_item(connection, existing)
        return existing

    loaded = load_assemblies(connection)
    # A Fusion GUID identifies a tool within one machine's library; the same library imported for
    # another machine makes that machine its own assemblies.
    assemblies = {assembly.fusion_guid: assembly for assembly in loaded
                  if assembly.fusion_guid and machine_id is not None and assembly.machine_id == machine_id}
    # Every assembly's number counts, so imports never collide with hand-built assemblies.
    numbers_in_use = {(assembly.machine_id, assembly.tool_number): assembly.fusion_guid or assembly.entity_id
                      for assembly in loaded if assembly.tool_number}
    for tool in tools:
        cutter = resolve(tool.cutter)
        holder = resolve(tool.holder) if tool.holder is not None else None
        fusion_components = [Component(item_id=cutter.entity_id, role="Cutter", from_fusion=True)]
        if holder is not None:
            fusion_components.append(Component(item_id=holder.entity_id, role=HOLDER, from_fusion=True))
        assembly = assemblies.get(tool.guid)
        if assembly is None:
            number = tool.tool_number
            if number and numbers_in_use.get((machine_id, number)) not in (None, tool.guid):
                number = None
            assembly = ToolAssembly(
                name=tool.description, machine=machine, tool_number=number, stick_out_in=tool.stick_out_in,
                fusion_guid=tool.guid, components=fusion_components, machine_id=machine_id or "",
            )
            if number:
                numbers_in_use[(machine_id, number)] = tool.guid
            result.rows.append(PreviewRow("Assembly", NEW, assembly.label(), _stick_out(tool)))
            if write:
                write_assembly(connection, assembly)
            continue
        changed = []
        if tool.stick_out_in is not None and assembly.stick_out_in != tool.stick_out_in:
            assembly.stick_out_in = tool.stick_out_in
            changed.append("stick-out")
        if tool.tool_number and assembly.tool_number != tool.tool_number and numbers_in_use.get(
            (assembly.machine_id, tool.tool_number)
        ) in (None, tool.guid):
            numbers_in_use.pop((assembly.machine_id, assembly.tool_number), None)
            numbers_in_use[(assembly.machine_id, tool.tool_number)] = tool.guid
            assembly.tool_number = tool.tool_number
            changed.append("tool #")
        current = [(component.item_id, component.role) for component in assembly.components if component.from_fusion]
        if current != [(component.item_id, component.role) for component in fusion_components]:
            assembly.components = fusion_components + [
                component for component in assembly.components if not component.from_fusion
            ]
            changed.append("cutter/holder")
        if assembly.fusion_missing:
            assembly.fusion_missing = False
            changed.append("back in Fusion")
        result.rows.append(PreviewRow("Assembly", UPDATED if changed else UNCHANGED, assembly.label(),
                                      ("changed: " + ", ".join(changed)) if changed else ""))
        if write and changed:
            write_assembly(connection, assembly)
    guids = {tool.guid for tool in tools}
    for assembly in assemblies.values():
        if assembly.fusion_guid not in guids:
            result.rows.append(PreviewRow("Assembly", MISSING, assembly.label(),
                                          "kept, flagged for review" if not assembly.fusion_missing else "already flagged"))
            if write and not assembly.fusion_missing:
                assembly.fusion_missing = True
                write_assembly(connection, assembly)
    return result


def _needs(item: ToolItem) -> str:
    needs = [problem for problem in item.problems() if problem.startswith("needs")]
    return "needs info: " + ", ".join(problem.removeprefix("needs ") for problem in needs) if needs else ""


def _stick_out(tool: FusionTool) -> str:
    return f'stick-out {format_inches(tool.stick_out_in)}"' if tool.stick_out_in is not None else ""


def preview_import(tools: list[FusionTool], machine: str) -> ImportResult:
    if not machine.strip():
        raise ValueError("Enter the machine this Fusion library is for.")
    with open_connection() as connection:
        ensure_schema(connection)
        connection.commit()
        connection.execute("BEGIN")
        return _reconcile(connection, tools, machine.strip(), write=False)


def apply_import(tools: list[FusionTool], machine: str) -> ImportResult:
    if not machine.strip():
        raise ValueError("Enter the machine this Fusion library is for.")
    with open_connection() as connection:
        ensure_schema(connection)
        connection.commit()
        begin_write(connection)
        return _reconcile(connection, tools, machine.strip(), write=True)
