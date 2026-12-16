"""Reusable churn profiles, independent of saved Part Builder estimate copies."""

from __future__ import annotations

from qms_common.database import begin_write, open_connection

from .churn import ChurnProfile, WearLine
from .persistence import ensure_schema

LINE_FIELDS = ("item_id", "description", "supplier", "supplier_part", "unit_cost", "life_minutes",
               "usage_percent", "fusion_minutes", "quantity", "usable_edges", "notes")


class ChurnProfileStore:
    @staticmethod
    def profiles() -> list[ChurnProfile]:
        with open_connection() as connection:
            ensure_schema(connection)
            lines: dict[str, list[WearLine]] = {}
            for row in connection.execute("SELECT * FROM tooling_churn_lines ORDER BY profile_id, position"):
                lines.setdefault(row["profile_id"], []).append(WearLine(
                    entity_id=row["id"], **{field: row[field] for field in LINE_FIELDS},
                ))
            return [ChurnProfile(entity_id=row["id"], name=row["name"], op_type=row["op_type"],
                                 fusion_total_minutes=row["fusion_total_minutes"], notes=row["notes"],
                                 lines=lines.get(row["id"], []))
                    for row in connection.execute("SELECT * FROM tooling_churn_profiles ORDER BY LOWER(name)")]

    @staticmethod
    def save(profile: ChurnProfile) -> None:
        profile.validate()
        if not profile.name.strip():
            raise ValueError("Enter a profile name.")
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            connection.execute("""
                INSERT INTO tooling_churn_profiles (id, name, op_type, fusion_total_minutes, notes)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET name=excluded.name, op_type=excluded.op_type,
                    fusion_total_minutes=excluded.fusion_total_minutes, notes=excluded.notes
            """, (profile.entity_id, profile.name.strip(), profile.op_type.strip(),
                  profile.fusion_total_minutes, profile.notes))
            connection.execute("DELETE FROM tooling_churn_lines WHERE profile_id=?", (profile.entity_id,))
            connection.executemany(f"""
                INSERT INTO tooling_churn_lines (id, profile_id, position, {", ".join(LINE_FIELDS)})
                VALUES (?, ?, ?, {", ".join("?" for _ in LINE_FIELDS)})
            """, [(line.entity_id, profile.entity_id, position, *(getattr(line, field) for field in LINE_FIELDS))
                  for position, line in enumerate(profile.lines)])

    @staticmethod
    def delete(entity_id: str) -> None:
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            connection.execute("DELETE FROM tooling_churn_profiles WHERE id=?", (entity_id,))
