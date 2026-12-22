"""Fields and filters for the material certificate registry."""

from collections.abc import Iterable

from qms_common.record_search import ranked_search

from .persistence import Certificate


def registry_columns(record: Certificate) -> tuple[str, ...]:
    return (
        record.cert_number, record.supplier, record.material_class, record.material_subclass,
        record.material, record.heat_number, record.status, "Registered",
    )


def search_certificates(
    records: Iterable[Certificate], text: str, material_class: str = "", material_subclass: str = "",
) -> tuple[list[Certificate], bool]:
    candidates = (
        record for record in records
        if (not material_class or record.material_class == material_class)
        and (not material_subclass or record.material_subclass == material_subclass)
    )
    return ranked_search(candidates, text, lambda record: (
        *registry_columns(record), record.material_tag, record.notes, record.file_path, record.entity_id,
    ))
