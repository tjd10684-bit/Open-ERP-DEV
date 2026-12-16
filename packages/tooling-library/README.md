# Tooling Library

Tool catalog, tool assemblies built from it, Fusion 360 tool-library import and bench build sheets.
Shown in the master front end under **Quality & Tooling**; it also runs on its own with the
`tooling-library` console script.

Shared editor controls and unsaved-change handling live in `editor_helpers.py`, used by
the catalog, assembly and churn screens. Churn table initialization lives in `churn_schema.py`,
below both persistence stores. These helpers do not import their calling screens/stores.

When launched from the master front end in API mode (the default), catalog, assembly, type/series,
churn-profile, supplier-choice and Fusion-import database operations use the application API.
The desktop still reads the selected Fusion file and generates build-sheet PDFs locally.
Standalone mode continues to use the configured local database.

## Tool Catalog

Every purchasable item: cutters (end mills, drills, taps, ...), holders, collets, inserts, pull studs,
extensions. Each item has a description, pack qty, geometry (inches; `1/4`, `1-1/2`, `6mm`
are accepted), a product link and any number of supplier lines (supplier from the Contact Registry
active suppliers, supplier part #, price per pack, price date with a **Choose...** calendar, one marked
preferred). The list can be filtered to items that need info or have no price. Items used by an
assembly can't be deleted; Delete instead lists those assemblies (with qty) and **Go to Assembly**
opens one, or mark the item **Discontinued**. Right-click an item for **Used In** (jump straight to
any assembly using it) and **Where Used...**. Vendor names and part numbers belong to the supplier lines,
not the tool itself, so the same tool can be bought from multiple sources. Searches include every
supplier's name and part number; the lists and build sheets show the preferred source.
Supplier choices share Contact Registry's active/role filtering, name/contact-code search
and refresh-on-open. Saved inactive supplier names and prices remain readable/editable;
typed names outside the choices are still allowed.

**Series and grouping.** Each item can carry a **Series** - a product family within its type, such
as `Jobber - HSS Black Oxide` or `Stub - Cobalt` (the editor suggests series already used for that
type). The catalog list is a collapsible tree: Type, then Series, with item counts on each group.
Groups start collapsed and remember what you open; **Expand All** / **Collapse All** are on the
filter bar, a search or **Needs info** opens every matching group, and the **Series** filter narrows
to one family. Items without a series sit directly under their type, or under `(no series)` once
that type has series.

**Types & Series...** (catalog filter bar) manages the lists behind the Type and Series dropdowns.
The built-in types are fixed because Fusion import and tool assemblies rely on them. Add your own
types as a **Cutter** (Cutter role in assemblies, offered in Tooling Churn) or a **Component**
(Other role, not offered in Tooling Churn). You can rename them, change their kind, or remove them
once no items use them. Series can be added ahead of any items, renamed or removed under any type.
Renaming a type or series to one that already exists merges the two after a confirmation. Removing
a series keeps its items, with no series. The editor's Type field is a fixed list, so new types are
added here rather than typed in.

**Sorting and size search.** Items within each group sort by diameter by default, so fractional,
letter, wire-gauge and metric drills interleave by actual size. Click any heading to sort by that
column instead (again to reverse); blanks always sort last. Typing just a size in Search -
`.201`, `0.201"`, `13/64`, `5mm` - also shows every item within 0.005" of it, and the count beside
the filters names the nearest item. A bare whole number (`16`) stays a text search.

**Pack part numbers.** A supplier line can set its own **Pack qty** for a part number that buys a
pack (e.g. a 12-pack of drills); blank uses the item's pack qty. Unit prices, the cheapest-supplier
fallback and the list's `price / pack` use each line's own pack qty.

## Tool Assemblies

A named build for a machine: tool # (unique per machine), ordered components with qty, role and a
note, and the stick-out (holder face to tip). Stick-out comes from Fusion (length below holder) and
can be overridden. The Check column flags a missing cutter or holder, a holder without a collet, a
collet that doesn't match the holder or shank, stick-out longer than the tool or shorter than the
flutes, discontinued parts, and assemblies that are no longer in the Fusion library.

### Shared machine identity

Machine choices come from the same registry as Master Schedule's **Machine Capacity...**,
including machines with no tooling assemblies yet. Each assembly stores a `machine_id`;
the visible name is the registry's current name. A machine name is not a work-center type:
`CNC 1` can belong to `Mill`, but entering a machine name never creates or guesses a type.
Reopen a machine dropdown or return to Tooling to refresh names. Filters follow the machine
ID across renames without discarding pending editor fields.

Existing scheduling IDs are retained. Legacy tooling names match only by case and outer
spaces; unmatched names become unclassified machines with zero hours and no working days.
The same applies when saving/importing a new typed machine name. Configure its type/hours/days
in Machine Capacity before it contributes scheduling capacity. Previewing an import creates
no new machine.

Rename the physical machine in Machine Capacity, rather than typing a different machine
into an assembly. Renames keep its ID and retain former-name aliases, so an old Fusion
filename still resolves to the same machine. Tool numbers and Fusion GUIDs are scoped by
machine ID. A machine used by tooling cannot be deleted; keep zero capacity or remove those
references first. Previously generated PDFs are not rewritten.

**Build Sheet PDF...** prints one page per selected assembly: components, sizes, preferred supplier
and part #, optional cost, the checks, and a bench row for measured stick-out and H offset.
It saves automatically under `400 PRODUCTION\TOOL BUILD SHEETS` in the ERP document folder,
then makes a verified copy in `Downloads\Open ERP - Tool Build Sheets` and opens that PDF.
The confirmation links to the Downloads folder; replacing an ERP output asks first.
If the ERP folder is unavailable, Save As is offered as an explicit exception.

## Fusion 360 import

**Import Fusion Library...** reads an exported `.tools` file (or its `tools.json`), shows a preview,
then imports it for a machine. Fusion stays the master for geometry: re-importing updates geometry,
stick-out, tool # and the Fusion cutter/holder, but keeps names, prices, suppliers, notes and
components added here. Fusion vendors and product IDs become supplier rows. A clear match to an
active Contact Registry supplier uses the registry's full name (for example, `shars` becomes
`Shars Tool Company`). Matching ignores company suffixes and accepts small spelling differences;
ambiguous or unmatched names are kept as imported, and customer-only contacts are not candidates.
The preview shows the matched supplier and part number. Re-imports preserve edited or deleted
supplier rows rather than undoing your corrections.
Historical vendor migration and import identity matching still resolve inactive suppliers,
so changing activity does not split existing items or rewrite saved supplier prices.

Catalog items are matched on their retained Fusion source part # or a supplier part # (else
description and diameter). The original source identity is kept internally so editing a supplier
doesn't create duplicate tools on re-import. Assemblies that disappear from the file are flagged,
never deleted.

## Tooling Churn

The **Tooling Churn** tab stores reusable wear profiles, e.g. **Sampleton standard milling**.
Choose an operation type (normally Mill or Turn), then add the cutters/inserts consumed by it.
Each row records a supplier unit-price snapshot, estimated cutting life (minutes or hours), usage
percentage, optional Fusion tool time, pieces replaced together and usable edges per piece.
Solid cutters normally use one piece and one edge. Holders, collets and probes are not consumables.
Life for an insert is entered **per usable edge**.

Enter Fusion's total program time and each tool's time, then click **Calculate % from Fusion Times**.
This explicitly replaces percentages only for rows with Fusion times; other rows retain their
percentages. Percentages can then be adjusted manually (`*` indicates a difference from the Fusion
ratio). Assigned percentages must total at most 100%; the remainder is non-cutting/unassigned time.
Times from multiple setups must use the same combined-program basis.

Part Builder's **Tooling Churn...** copies a profile into that part's operation-type breakdown.
It uses the sum of Part Builder's current minutes for that type, never Fusion's total time:

`wear $/part = unit price x pieces x (Part Builder minutes x usage % / 100) / (life minutes x usable edges)`

Profile changes, catalog price changes and deletions do not reprice saved part copies.
**Update Prices from Catalog** explicitly refreshes estimate prices; absent prices must be supplied
manually. Positive life and a replacement price (including an explicit zero) are required.
No inventory, tool-change logging or automatic Fusion timing extraction is implemented.

## Data

Tables `tooling_items`, `tooling_item_suppliers`, `tooling_assemblies` and
`tooling_assembly_components` in the shared database; included in recovery exports.
Schema v3 also includes `tooling_churn_profiles` and `tooling_churn_lines`. Their catalog item IDs
are source references, not foreign keys: deleting an unused catalog item does not destroy historical
wear estimates. Profiles participate in unsaved-change handling and session draft recovery.
Schema v2 moves existing manufacturer/vendor and part information into supplier rows while keeping
prices and preferred suppliers. A per-record migration marker also supports older recovery exports
without recreating supplier rows you intentionally removed.
Schema v4 adds `tooling_items.series` and an optional `tooling_item_suppliers.pack_qty`; existing
databases get the columns automatically (blank series, line pack qty unset).
Schema v5 adds `tooling_types` (custom types and their kind) and `tooling_series` (series added
before any items use them); any non-built-in types already on items are registered as custom cutter
types. Both tables are included in recovery exports.
Schema v7 adds the assembly's nullable `machine_id` foreign key to the shared registry,
retaining `machine` as a compatibility display field. `shop_board_machines` keeps existing
UUIDs; `machine_name_aliases` preserves former names. JSON recovery loads machine parents
before tooling and supports older name-only exports. Colliding legacy tool numbers/Fusion
identities are reported, never silently merged.
For API callers, `machine_id` is authoritative when present. To reassign by a name, clear
`machine_id` and supply the desired name, or assign the target machine ID explicitly.
Back up before upgrading and use the updated version on every PC.
Tool inventory, per-job tool lists and PO links are planned for later.
