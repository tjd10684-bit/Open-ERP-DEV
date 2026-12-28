# Material Planner

Plans bar stock purchases for blanket and release orders. It replaces the
`BLANK ORDER CUT LIST.xlsx` workbook. Open it from **Planning & Reports > Material Planner**
in Open ERP, or run `material-planner` on its own.

When launched from Open ERP with API mode enabled, saved plans, remembered materials, purchase
order imports and certificate lookups use the application API. Part Builder stock lookups use the
same API-backed records. Cut-sheet PDFs are still generated on the local PC; standalone and
direct local mode continue to use SQLite.

## How it works

1. **Add parts.**
   - **Add from PO...** adds every *open* line of the chosen blanket, release or standard POs. Closed lines are skipped.
     Its picker distinguishes numbered releases (e.g. `78051-R01`); newly added release
     lines also use that reference in their source label. Existing saved plan snapshots stay unchanged.
   - **Add Line...** enters a part by hand. **Fill from Part Builder** fills in its lengths.
2. **Sort the list.**
   - Each line shows the part #, max cut and the Part Builder **stock note**: the note line under
     the operation the bar stock entry is linked to (any op type, e.g. *Purchase Component*), or under the
     first *Purchase Stock* / *Purchase Material* step. Example: `MMC 89075K17 >> 6FT`.
   - Lengths come from the part's Part Builder bar stock entry:
     - **max cut** = *Cut length*, the longest bar-cut blank the CNC program accepts;
     - **bar length** = *Bar length* ft + in.
   - Use the stock notes to put lines that share a bar next to each other with **Move Up** /
     **Move Down** (Alt+Up / Alt+Down). Several selected lines move together. Nothing is grouped automatically.
   - Lines with no Part Builder record or no bar stock entry are flagged so you can type the lengths in.
3. **Assign material.**
   - Select one or more lines and use **Set Material...**.
   - Suggestions come from earlier plans.
   - Each material gets its own highlight color, and its Material to Order row uses the same color.
   - Each part's material is remembered when the plan is saved and pre-filled the next time that part is planned. You can still edit it.
4. **Material to Order** totals the lines by material and bar length. Lines that don't have a material yet
   are counted in one "(material not assigned)" row. Each row shows:
   - the bars to buy and their length in feet;
   - the total feet of cuts;
   - the parts and max cuts;
   - the drop left over.

   Cuts are packed longest first, and bars are only shared between parts of the same material and bar length.
   No kerf or trim allowance is added, because the max cut already covers it.

   **Bar length override:** when a supplier sells the material in a different bulk bar length than
   the one used for quoting, select the material's row and use **Set Bar Length...** (or right-click it,
   or double-click it). Enter inches (`144`) or feet (`12 ft`). Every line of that material is then packed into
   that bar length as one row, shown as `144 (override)` with the Part Builder bar length in Check.
   The override is saved with the plan only; Part Builder is not changed.
   **Use Part Builder Bar Length** removes the override.
5. **Choose Cert...** links lines to an available Material Library record. The link stores
   only the certificate ID; the PDF stays in the certificate registry.
6. **Cut Sheet PDF...** prints the material-to-order summary followed by a cut list for each material
   (with stock notes), using the same colors.
   The PDF is saved automatically under `400 PRODUCTION\MATERIAL PLANS` in the ERP document
   folder and copied to `Downloads\Open ERP - Material Plans`. The confirmation links to
   the Downloads folder; the PDF opens for printing. Replacement requires confirmation.
   If the ERP folder is unavailable, Save As is offered as an explicit exception.

## Material Recall

The **Material Recall** tab (Qt desktop) lists every job that used the material on one
Material Library certificate. Scan the material tag or use **Choose from Library...**; finished
material is listed too. Each job gets one row, with every source that links it:

- **Inspection:** the job's Quality Builder workbook names the certificate. The API records
  it on a full job save, and **Rebuild Index...** reads jobs saved before Material Recall.
- **Saw scan:** the job's material tag was scanned on a phone at the saw.
- **Planned:** a saved plan line has the certificate chosen with **Choose Cert...**.

Only exact certificate matches are listed. A job that names a PDF shared by several material
lines is only a possible match. **Open in Quality Builder** opens the job through the workspace
API without a local copy. **Open Certificate PDF** shows the certificate. There is no export yet.
The index is described in the Material Library README, and its API routes in the erp-api README.

## Notes

- **Fixing a part's Part Builder data:** right-click a line and choose **Open in Part Builder...**. It opens that
  part's build, or starts a new one with the part's info filled in. Save it there, then come back:
  the planner updates every line's max cut, bar length and stock note from the saved Part Builder records,
  and the status line lists what changed. Save the plan to keep the changes.
  **Refresh from Part Builder** on the right-click menu does the same for the selected lines.
  A max cut or bar length typed by hand is kept until Part Builder has a value for it.
- Lines added before stock notes existed show a blank note. They fill in the next time the plan is refreshed from Part Builder.
- A blanket and its own release can't be in the same plan, and the same PO can't be added twice.
  This stops parts being counted twice. A blanket is planned at its full line quantity.
- A saved plan keeps the Part Builder values it was saved with until it is opened and refreshed (above).
  Quantities come from the PO when it is added; re-add the PO to pick up quantity changes.
- Unit price, program number, stock on hand and shipping from the old workbook are not tracked.

## Development

```powershell
pip install -e .\packages\material-planner[test]
python -m pytest packages\material-planner
```
