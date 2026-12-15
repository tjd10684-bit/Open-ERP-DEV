"""Lookup lists shared with Metrology in the selected database."""

from inspection_tools.reference_data import ReferenceData

UNIT_OPTIONS = ("in", "mm")


def load_inspection_method_options() -> list[str]:
    """Return the selected database's categories as inspection method choices."""
    from ..stores import active

    return active().metrology.inspection_methods()
