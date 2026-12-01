"""Convenience launcher for running Metrology from source without installing it.

Equivalent to installing the package (``pip install -e .``) and running the
``metrology`` console script, but useful when you just want to run the app
directly from a checkout.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Allow running this script directly (``python scripts/run_metrology.py``)
# without first installing the package, by adding ../src to sys.path.
_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from inspection_tools.app import main

if __name__ == "__main__":
    main()
