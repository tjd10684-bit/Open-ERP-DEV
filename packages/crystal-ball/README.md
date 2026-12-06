# Crystal Ball

Per-part order history by year, with projections. It replaces the
`Crystal Ball Part Projections MK7_0.xlsx` workbook. A part is customer + part # + revision
(case-insensitive).

Drag a column heading onto another heading to move it. Pause at either edge to reach
off-screen columns, or press Escape to cancel. Right-click a heading and choose
**Reset Column Order** to restore just that table's default. Layouts are remembered
for your Windows account, including the detail and Edit History tables. Changing
the order does not change any records. In Projections, clicking still sorts, dragging
a divider still resizes, and the totals row follows its headings.

## Projections tab

Filters at the top (shared with Rankings): Search, Customer, Year, *Show inactive*, and
*Only parts that need building*.

**Show in Crystal Ball** from Master Schedule opens Projections with a temporary filter for
the selected part revisions. Each appears once, including inactive parts, with its normal hand
count and demand across all orders. The banner identifies the source PO(s) and flags parts
that have no Crystal Ball record; a missing record or blank stock is not a zero count. The
filter also limits Rankings and Forecasting until **Clear Schedule Filter** restores the
previous Search, Customer, inactive and shortage filters.

Edgar can apply the same filter to a list of parts, for example groups of parts customers
keep ordering together (found by `ordered_together.py`). Its banner reads "From Edgar" and
the button is **Clear Filter**.

A fixed totals row beneath the Projections table sums only the filtered parts, including
rows outside the current vertical viewport. It stays visible while scrolling and follows
horizontal scrolling and column resizing. All numeric columns are totaled; unknown stock
and revenue contribute nothing. Average, pace and delta totals sum the displayed rounded
whole-piece values. Totals update automatically when filters, year or data change and are
shown every time the screen opens.

| Column | Meaning |
|---|---|
| Five year columns | Quantity due each year, ending at the chosen year (`YTD` on the current year; includes known future due lines) |
| 3yr Avg | Mean of the three full years before the chosen year (missing years count as 0) |
| Pace | Current year: YTD / fraction of the year gone by. Past years: the actual total |
| Δ | Pace - 3yr Avg |
| Stock | Hand count (Update Stock... stamps the count date) |
| Short | 3yr Avg - due this year - Stock, if above 0. The row is red |
| Revenue | Quantity x the line's invoice price (averaged by quantity when invoiced in parts), else its imported historical unit price, else the saved PO unit price, else the exact-quantity quote price, else nothing |
| Last Order | Latest PO date for the part |

A year's quantity is the PO Builder line quantities **due that year**, regardless of
when the PO was received. Closed lines still count, plus any stored history for that year.
Workbook reporting-year metadata does not override the line's due-date year.
Lines missing due dates are excluded from annual totals and flagged in the summary;
use *Show inactive* to inspect parts with only undated lines. Invalid due dates produce an error.
Both received and due dates appear in order detail; ordering cadence and Last Order
continue to use the original received dates.
Gray rows are inactive (nothing due or stored in history in the chosen year or the 3 before it). They are hidden
unless *Show inactive* is ticked.

Selecting a part shows:
- a bar chart of every year (dashed outline = this year's pace, dashed line = 3yr avg);
- every PO order (date, PO #, qty, unit/extended price, invoices); blanket releases display
  their permanent reference (e.g. `78051-R01`) without changing sales quantities or customer PO numbers;
- typical order quantity, typical interval between orders, last order and next expected order
  (from the last 6 orders).

Buttons:
- **Update Stock...** (or double-click the row). Job Builder has the same button for the selected
  PO line, and writes the same count.
- **Edit Part Info...**: treatment and notes.
- **Edit History...**: stored yearly totals for years before PO Builder. These are *added* to PO
  orders for the same year, so don't enter a year that's already on POs.
- **Add Part...**: a part with no orders yet.

Right-clicking a part row offers **Print Stock Label...** plus Update Stock, Edit Part Info and
Edit History.

### Stock labels

**Print Stock Label...** (`stock_label.py`) makes a 62 x 25 mm label for parts on the shelf
(Brother QL-800, 62 mm roll):
- the part number and revision (`SMT520450-0`) in large bold type, shrinking to fit long
  numbers, in the company colour when Company Profile labels use Color (black in Monochrome);
- the selected year and that year's 3yr average (`2026 AVG 50`), matching the table;
- a Code 128 barcode of the part number only (no revision), with bars sized to whole 300-DPI
  printer dots. Part numbers containing characters Code 128 cannot hold are refused, because
  reportlab would otherwise drop them silently and the barcode would scan as a different part.

Labels are a convenience, not a record: the PNG (for P-touch Editor) and PDF go only to
`Downloads\Open ERP - Stock Labels`, never to the database or document folder. Click the
Downloads path in the confirmation to open its folder. Reprinting an
identical label reuses the existing file; a changed one is numbered (`-02`, ...).

### Crystal Ball menu: Combine / Set Revision...

This fixes a part listed twice because its revision was entered inconsistently (for example blank on imported orders and `B` on newer ones).
1. Select the part, then choose **Crystal Ball → Combine / Set Revision...**.
2. The dialog lists every revision of that customer + part # with the records using it: part builds, quotes, quote lines, PO lines, jobs, travelers, invoice lines and Crystal Ball.
3. Check the revisions to change and pick or type the revision to set. Checking just one renames it.

What it changes:
- Every one of those records is rewritten in one transaction, after a recovery snapshot.
- Crystal Ball rows are merged: yearly history is added together, stock is summed with the newest count date kept, and treatment/notes are kept (or joined if they differ).

Safeguards (on purpose):
- You have to type the part number to enable **Combine**.
- A revision with history from a previous year (stored history, or a PO received before this year) is locked. This is an onboarding cleanup tool for new parts, not a way to rewrite established history.

The logic is in `crystal_ball/revisions.py`.

## Rankings tab

Top 10/20/50/100 parts for the chosen year and customer, by quantity or revenue. Ties share a
rank. *Prev* is the part's rank the year before, and *Move* shows ↑/↓/=/new.

Select a ranked row to display its annual trend below the table. The first row is selected
initially; selection stays on the same customer/part/revision when still in the ranking after
refresh or metric changes. The table initially uses about one-third of the available pane
and the chart section two-thirds. Drag the divider to customize that ratio; it is retained
when resizing the window in this session. The module resizes within the shell rather than
forcing the entire page below the window. Tables retain their own scrollbars. Ranking membership,
ties, Customer/Year filters and Quantity/Revenue metrics are unchanged.

- **Chart metric** offers **Order quantity**, **Total sales dollars**, and **Average price / part**.
  Dollars use the same historical/invoice/imported/quote values as Rankings, not profit or
  accounting revenue. Average price is quantity-weighted: known dollars divided by only the
  quantities with known prices, rather than averaging line prices or including unpriced units.
  Annual summaries with revenue use their full recorded quantity; nonpositive-quantity entries
  cannot establish an average price. Dollar values display cents.
  Chart choices do not change the ranking order. Changing the ranking's Quantity/Revenue
  control also selects the corresponding chart metric; otherwise chart choices stay selected
  when switching parts.
- **Inflation-adjusted (CPI-U)** switches either dollar metric from nominal dollars to the
  latest completed calendar year's purchasing power (currently **2025 dollars**). Quantity
  is never adjusted. History is converted **before fitting** using
  `nominal value * CPI(base year) / CPI(source year)`. A nominal price increase can therefore
  appear as a real decline if it falls short of inflation.
  The source is BLS **CUUR0000SA0**, period **M13**: U.S. city average CPI-U, all items,
  not seasonally adjusted, annual averages (1982-84 = 100).
  Verified annual data for **2000-2025** is bundled for offline use; see the
  [BLS source API](https://api.bls.gov/publicAPI/v2/timeseries/data/CUUR0000SA0?startyear=2016&endyear=2025&annualaverage=true)
  and [inflation.py](src/crystal_ball/inflation.py). Earlier years use the same API with a
  different start/end range. **Crystal Ball > Update CPI Data...** (also available in
  Quote Builder, administrators only) fetches official annual averages and saves them to
  the shared database, so every PC and both modules use the same values.
  Startup checks automatically when three calendar months have elapsed since the last
  attempt by any PC; manual checks bypass that interval. The network request runs in the
  background and sends no business data or credentials. Failed updates retain existing
  values, log the error, and show it for manual requests. Open charts refresh after
  successful updates.
  If required CPI or the new base year is unavailable, the chart
  explicitly reports it instead of substituting a guessed rate or stale base year.
  CPI measures broad consumer purchasing power, **not manufacturing input costs or margins**.
- **Fit years** selects historical start/end years; **Exclude years...** omits known incomplete
  years. The initial range spans available history (at least five years), ending at the selected
  ranking year or the last completed calendar year, whichever is earlier. The unfinished current
  year is excluded by default. Fit choices stay in this session when selecting other parts.
- Solid lines show recorded annual totals; dotted lines show the least-squares fitted trend.
  Dashed lines extrapolate the annual change, clamped at zero, with projected values and
  **Growing / Declining / Flat** above the chart. This is a straight-line planning estimate,
  not a guaranteed order forecast or a nonlinear curve fit.
- When current-year evidence exists, a dotted connector and point show the annualized
  year-to-date pace between completed history and future projections. Average price uses the
  weighted average of known current-year prices. This incomplete-year point is always nominal:
  CPI adjustment is not applied, and this is explained in **Chart notes...** and point hover.
- Projections cover the next **three future calendar years**, currently 2027-2029 in 2026.
  If fit years are deliberately extended further, projections begin after the last fit year.
  In nominal mode, squares separately show recorded due orders in those projection years;
  they are not added to the estimate. Average-price markers require positively quantified,
  priced orders. Adjusted mode hides future-order markers because future annual CPI is
  unknown. Its projections stay in the same constant base-year dollars; future inflation
  is not guessed or added back. Changing the historical fit range does not move the horizon
  into the past.
- At least two selected years with recorded evidence are required to project. Missing-evidence
  years have no history marker and do not affect the fit. Explicit recorded zero years do affect it.
  Dollar mode omits unpriced entries and warns about missing values; a partly priced year can
  still understate dollar demand. Average-price projections fit annual weighted prices;
  total-dollar projections do not separately predict quantity and price.
- Hover within a point's marker to see its year, series and value. Historical dollar points
  show both nominal and inflation-adjusted values in latest completed-year dollars, regardless
  of which dollar basis is plotted. Fitted/projected points show their plotted basis, not a
  guessed future inflation adjustment. Missing CPI is explicitly reported in the hover.
  Hover boxes stay inside the chart and disappear on exit/redraw.
- The Y-axis dynamically fits the visible values with padding, including flat series and
  negative fitted trends; it need not start at zero. Missing-evidence years and nonexistent
  future orders no longer add artificial zero points or force dollar-price charts down to zero.
  Explicit recorded zero values remain visible. The underlying fit rules are unchanged.
- Open **Chart notes...** for fit years, legend, CPI source and data-quality caveats in a
  separate scrollable dialog, leaving room for the plot at smaller window sizes. Missing
  years are not proof of zero demand; exclude partial history rather than interpreting it
  as a decline.

## Forecasting tab

Choose **Demand Outlook**, **Customer Outlook**, **Part Demand** or
**Customer Comparison** in the view selector. The first three use the shared
Year, Customer and Search filters.
The inactive and short-only checkboxes do not restrict this view. The year selector
also includes next year.

- Demand Outlook shows the combined monthly estimate for the selected scope.
- Customer Outlook ranks customers by full-year outlook, highest first.
  Part Demand ranks customer + part number + revision identities; matching part
  numbers at different customers and different revisions stay separate.
  Customer/part keys are case-insensitive and ignore surrounding whitespace.
- Each ranked row shows annual baseline, recorded due demand, estimated additional
  demand and total outlook. Select a row to see its monthly chart, source-year
  quantities and scope-specific coverage warnings. The first row is initially
  selected; selection is retained on refresh/filter/year changes when still present.
  Drag the divider to resize the ranking list and monthly detail.
- Grouped estimates are calculated independently per customer or part. Their sums
  may exceed Demand Outlook: excess orders in one group do not offset unmet
  expectations in another group. No grouped total is presented as the aggregate
  Demand Outlook. Rankings include zero-outlook/annual-summary-only identities
  so missing monthly evidence remains inspectable.
- Monthly historical columns show dated PO-line quantities due in each of the
  three preceding years. Original received dates do not assign demand to months.
- The baseline is the same month's average across those three years, including
  zero for missing months. Source completeness is **not verified**: a partial or
  missing year can understate the estimate, and warnings identify entirely
  missing baseline years and unfinished/future baseline years.
- Recorded demand includes **open and closed** PO lines due in the selected year;
  it is not open backlog, verified shipments or a historical as-of backtest.
- For each month across the selected customer/search scope, estimated additional
  demand is `max(baseline - recorded demand, 0)`. Recorded orders count toward
  the baseline, not on top of it. This aggregate outlook does not predict the
  specific part mix.
- The outlook is recorded plus estimated additional demand. Solid bars show
  recorded units, hatched bars show additional units, and a dashed line shows
  the historical baseline. The table exposes all source-year quantities.
- Estimates cover the **full calendar year**, not only months remaining after
  today. They do not guarantee future orders or distinguish one-off/dissolved
  customer work yet; use Customer/Search to scope the view.
- Annual summaries are never distributed into invented months; their excluded
  quantities and missing-due-date lines are shown in the warnings. Invalid due
  dates are reported as errors. Recorded units can include assemblies, lots and
  service charges, not exclusively individual manufactured pieces.

Forecasting is read-only and does not create orders, change annual summaries,
or modify Finance. No forecast is written to the database.

### Customer Comparison

- Uses Year and Search, but deliberately ignores the single-customer dropdown.
  Click customer checkboxes (or focus a row and press Space) to compare two or
  more customers. The two highest-outlook customers start selected on first use.
  Clear selection allows starting over; zero or one selection is also supported.
- Selection is remembered during the current screen session and survives refresh,
  year changes and switching views. Search hides nonmatching customers without
  forgetting their checkmarks; only visible checked customers enter the comparison.
- Monthly lines show each customer's **total outlook** (recorded plus estimated
  additional), not revenue, backlog or historical actual shipments. The colored,
  numbered legend identifies each line; larger selections also use dash patterns.
  Drag the divider to resize the customer checklist and chart.
- **Order units** compares absolute volume. **% of annual outlook** divides each
  customer's monthly outlook by its own annual outlook, making seasonal patterns
  comparable at different volumes. A zero annual outlook displays 0% throughout;
  it does not establish a seasonal pattern.
- The table shows each customer's annual baseline, recorded demand, estimated
  additional demand and outlook in order units in either mode. Scroll horizontally
  for exact monthly units/percentages. Its vertical scrollbar and the scrollable
  legend/coverage notes support comparisons of more than two customers.
- The same three-year baseline, exclusions and independent-customer calculation
  apply. Customer-specific coverage warnings remain available below the table.
  Percentages normalize scale, not data quality or differences in unit meaning.

#### Multi-Year Trend

Switch from **Monthly Outlook** to **Multi-Year Trend** within Customer Comparison.
Customer selection and Search still apply. The shared Year selector does not
limit this view: choose **Fit years** instead.

- Fit years initially cover the available history (at least the previous five
  calendar years) through last year, excluding the unfinished current year by
  default. Use **Exclude years...** to omit known incomplete years or outliers;
  exclusions and range settings remain in effect during the screen session.
  Source completeness cannot be inferred automatically from imported records.
- Annual recorded totals use the same `PartRecord.quantity` calculation as
  Crystal Ball: stored annual summaries plus dated due-order quantities. Unlike
  the monthly view, annual summaries can contribute without invented monthly dates.
- A least-squares straight line is fitted independently to each customer's
  selected years with recorded evidence. Calendar-year gaps retain their real
  spacing. Entirely missing-evidence years are shown as zero and explicitly
  excluded from the fit; explicit stored zero totals do count as evidence.
  At least two evidence years are required, otherwise the fit/projection is
  unavailable and the table displays N/A.
- Solid lines/points show recorded annual totals, dotted lines show the fit,
  and dashed lines extend that fit **1, 2 or 3 years** after the final included
  historical year. The table reports historical totals, estimated annual change
  in order units/year, and projected totals. Negative projections are limited to
  zero with a warning; the slope itself remains unchanged.
- Square markers and separate table columns show already-recorded **due orders**
  in the projection years. They are not added to the projected totals. These
  reference quantities exclude annual summaries and are not open backlog.
- **Indexed growth (first year = 100)** scales each customer's recorded, fitted,
  projected and recorded-order reference values relative to the first selected
  historical year's annual total. This compares relative growth, not absolute
  volume. If that customer's first selected total is zero, indexed lines are
  unavailable with a warning; choose a later start year or Order units.
  The comparison table always remains in order units.
- These are transparent planning estimates, not promised orders, confidence
  intervals or historical as-of backtests. Annual totals may contain partial
  imports, one-offs and dissolved customers. Review the scrollable per-customer
  warnings and exclude unsuitable years before relying on a trend.

## Storage

- `crystal_ball_parts`: treatment, stock, stock count date and notes per part (owned here).
- `crystal_ball_history`: quantity + optional revenue per part per year (owned here).
- Reads `purchase_orders` / `purchase_order_line_items`, `invoices` / `invoice_line_items` and
  `quotes` / `quote_line_items`. It never writes them, except for the revision column when
  **Combine / Set Revision** is used (which also covers part builds, jobs and travelers).

WIP and part-family colors from the workbook are intentionally dropped. See
[ADR 0016](../../docs/adr/0016-crystal-ball-part-history-and-projections.md).

## Layout

- `src/crystal_ball/projection_model.py`: pure averages/pace/short/cadence/ranking logic.
- `src/crystal_ball/forecast_model.py`: pure monthly historical baseline and demand outlook.
- `src/crystal_ball/persistence.py`: loading parts and orders, and storing part info and history.
- `src/crystal_ball/revisions.py`: the Combine / Set Revision tool (writes revision columns in every module's tables).
- `src/crystal_ball/gui.py`: `CrystalBallFrame` and its dialogs.
- `src/crystal_ball/app.py` / `__main__.py`: embedding in the master front end / standalone launch.