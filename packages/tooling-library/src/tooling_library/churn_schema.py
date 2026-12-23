"""Tooling-wear tables shared by catalog and churn persistence."""

import sqlite3
from qms_common.database import run_script, schema_setup
from qms_common.database_adapter import PostgreSQLConnection


@schema_setup
def ensure_churn_schema(connection: sqlite3.Connection) -> None:
    real_type = "DOUBLE PRECISION" if isinstance(connection, PostgreSQLConnection) else "REAL"
    run_script(connection, f"""
        CREATE TABLE IF NOT EXISTS tooling_churn_profiles (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            op_type TEXT NOT NULL,
            fusion_total_minutes {real_type} CHECK (fusion_total_minutes > 0),
            notes TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS tooling_churn_lines (
            id TEXT PRIMARY KEY,
            profile_id TEXT NOT NULL REFERENCES tooling_churn_profiles(id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK (position >= 0),
            item_id TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL,
            supplier TEXT NOT NULL DEFAULT '',
            supplier_part TEXT NOT NULL DEFAULT '',
            unit_cost {real_type} NOT NULL CHECK (unit_cost >= 0),
            life_minutes {real_type} NOT NULL CHECK (life_minutes > 0),
            usage_percent {real_type} NOT NULL CHECK (usage_percent >= 0 AND usage_percent <= 100),
            fusion_minutes {real_type} CHECK (fusion_minutes >= 0),
            quantity INTEGER NOT NULL CHECK (quantity >= 1),
            usable_edges INTEGER NOT NULL CHECK (usable_edges >= 1),
            notes TEXT NOT NULL DEFAULT '',
            UNIQUE (profile_id, position)
        );
    """)
