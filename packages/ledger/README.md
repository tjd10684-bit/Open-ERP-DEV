# General Ledger

The ledger stores immutable, balanced journal entries and account mappings in the shared
Open ERP SQLite database. Posted entries are corrected with reversing entries. Amounts are
stored as integer cents. Reports provide trial balance, cash-basis profit and loss, balance
sheet, cash flow and general-ledger detail.

The package provides the accounting foundation; source-module posting rules and user-facing
reports are integrated by Finance. Install this package before Finance.
