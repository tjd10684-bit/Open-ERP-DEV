"""Stable traveler identities for printed QR codes and keyboard-wedge scanners."""

from uuid import UUID

SCAN_PREFIX = "OPEN-ERP:TRAVELER:"


def traveler_id_from_scan(text: str) -> str:
    value = text.strip()
    if not value.startswith(SCAN_PREFIX):
        raise ValueError("Scan an Open ERP traveler QR code, not a PO number or material tag.")
    identity = value[len(SCAN_PREFIX):]
    try:
        canonical = str(UUID(identity))
    except (ValueError, AttributeError) as error:
        raise ValueError("The traveler QR code contains an invalid traveler ID.") from error
    if canonical != identity.lower():
        raise ValueError("The traveler QR code contains an invalid traveler ID.")
    return canonical


def scan_payload(traveler_id: str) -> str:
    return SCAN_PREFIX + traveler_id_from_scan(SCAN_PREFIX + traveler_id)
