# ADR 0013: Configurable Price Each rounding increment

**Status:** Accepted
**Date:** 2026-10-04

## Context

`QuantityTier.price_each()` always rounded every computed Price Each **up** to the next $0.50,
hard-coded as a `Decimal("0.50")` literal. The user pointed out that different customers/
applications of this suite will want to set their own rounding precision (e.g. round to the
nearest cent, nickel, quarter, or whole dollar) rather than being stuck with the business's
original $0.50 workbook convention.

## Decision

- `QuantityTier.price_each()` gains an optional `rounding_increment: float` parameter, defaulting
  to `DEFAULT_ROUNDING_INCREMENT` (`0.50`) for backward compatibility with existing callers and
  tests. It still always rounds **up** (`ROUND_CEILING`); only the step size is configurable.
  Passing a non-positive increment raises `ValueError`.
- `Quote.price_line_item()`/`Quote.add_line_item()` thread the same `rounding_increment` through
  to the throwaway `QuantityTier` they build, so Add to Quote previews and frozen Quote Lines
  round the same way as the Quantity & Pricing table.
- This is an **installation-wide setting, not a per-quote field** - the user's framing ("customers
  will want to set their rounding precision for their own application") matches the existing Shop
  Rate pattern (`OperationRates`' `operation_rate_settings` singleton table) rather than something
  that should vary quote-to-quote or be frozen into each saved quote. A new
  `QuoteSettingsStore` (in `persistence.py`) persists it in a single-row `quote_builder_settings`
  table (`id = 1`, `rounding_increment REAL NOT NULL DEFAULT 0.5 CHECK (rounding_increment > 0)`),
  mirroring `operation_rate_settings` exactly. The `quote_builder` schema migration version is
  bumped to 5.
- A new **Settings...** toolbar button on `QuoteBuilderFrame` opens a small dialog to view/edit
  the increment. Saving it updates `self.rounding_increment` on the frame and immediately
  refreshes the Quantity & Pricing table so the new precision is visible without reopening the
  quote.
- Already-frozen `QuoteLineItem`s are never recalculated when the setting changes, consistent
  with ADR 0012's frozen-line-item design: changing the increment only affects prices computed
  from that point forward.

## Consequences

- Every Price Each calculation path (Quantity & Pricing table, Markup Reference dialog, Add to
  Quote preview) now rounds using the same installation-wide value, kept in one place
  (`QuoteBuilderFrame.rounding_increment`, loaded once at startup and refreshed when Settings is
  saved) rather than being recomputed or hard-coded per call site.
- Existing saved quotes and tests are unaffected: the default increment is still $0.50 until a
  user explicitly changes it via Settings.
- If a future module needs a different per-installation default, it would need its own
  `*_settings` table following this same singleton-row pattern (as `OperationRates` and
  `QuoteSettingsStore` both already do) - this ADR does not generalize a shared settings
  mechanism across modules, only replicates the existing one.
