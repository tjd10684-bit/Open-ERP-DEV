"""Data model for a company record: canonical name/code/address/contact info shared by every
module that needs to print or look up a customer, instead of each module keeping its own free-
text copy.

Customer and supplier roles are independent; the legacy Customer class name is retained for
compatibility with existing records and callers.

``customer_code`` is a short human-chosen identifier (e.g. "ACME" for Acme Corporation) used in
generated identifiers elsewhere in the suite - e.g. Invoicing's
``<CustomerCode><YYMMDD>`` invoice numbers - the same role Quote Builder's free-text
``customer_code`` field already anticipates.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from uuid import uuid4


@dataclass
class Contact:
    """One person at a customer. ``role`` is free text (e.g. "Purchasing", "Accounts Payable").
    Inactive contacts are kept for the record but skipped when choosing the invoice Attn."""

    name: str = ""
    title: str = ""
    role: str = ""
    phone: str = ""
    email: str = ""
    is_primary: bool = False
    invoice_attn: bool = False
    inactive: bool = False
    entity_id: str = field(default_factory=lambda: str(uuid4()))

    def attn_text(self) -> str:
        return ", ".join(part for part in (self.name.strip(), self.title.strip()) if part)


@dataclass
class Customer:
    name: str = ""
    customer_code: str = ""
    street_address: str = ""
    city: str = ""
    state: str = ""
    zip_code: str = ""
    phone: str = ""
    email: str = ""
    # Payment terms new invoices start with (e.g. "NET45"); blank = Invoice Builder's default.
    default_terms: str = ""
    entity_id: str = field(default_factory=lambda: str(uuid4()))
    contacts: list[Contact] = field(default_factory=list)
    is_customer: bool = True
    is_supplier: bool = False
    # Kept for history and links, but hidden from customer pickers for new work.
    inactive: bool = False
    # When this copy was loaded/saved; CustomerStore.save refuses to overwrite a newer row.
    updated_at: str = field(default="", compare=False)

    def attn_contact(self) -> Contact | None:
        """Who invoices are addressed to: the active "Attn on invoices" contact, else the active
        primary contact, else nobody."""
        active = [contact for contact in self.contacts if not contact.inactive and contact.name.strip()]
        for flag in ("invoice_attn", "is_primary"):
            for contact in active:
                if getattr(contact, flag):
                    return contact
        return None

    def attn_text(self) -> str:
        contact = self.attn_contact()
        return contact.attn_text() if contact else ""
