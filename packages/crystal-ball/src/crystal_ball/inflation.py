"""Compatibility exports for the shared annual CPI-U calculations."""

from qms_common.inflation import (
    CPI_ANNUAL, CPI_SOURCE, CPI_SOURCE_URL, dollar_base_year, inflation_factor,
)

__all__ = ["CPI_ANNUAL", "CPI_SOURCE", "CPI_SOURCE_URL", "dollar_base_year", "inflation_factor"]
