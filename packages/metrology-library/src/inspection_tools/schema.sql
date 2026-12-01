CREATE TABLE IF NOT EXISTS inspection_tools (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    category TEXT NOT NULL,
    manufacturer TEXT,
    model TEXT,
    serial_number TEXT UNIQUE,
    asset_tag TEXT UNIQUE,
    description TEXT,
    calibration_interval_days INTEGER CHECK (calibration_interval_days > 0),
    last_calibrated_on TEXT,
    next_calibration_due_on TEXT,
    status TEXT NOT NULL DEFAULT 'serviceable'
        CHECK (status IN ('serviceable', 'maintenance', 'retired')),
    range_min REAL,
    range_max REAL,
    range_unit TEXT CHECK (range_unit IN ('mm', 'in')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS inspection_tools_category_idx
    ON inspection_tools (category);

CREATE INDEX IF NOT EXISTS inspection_tools_status_idx
    ON inspection_tools (status);

CREATE INDEX IF NOT EXISTS inspection_tools_due_date_idx
    ON inspection_tools (next_calibration_due_on)
    WHERE status <> 'retired';

CREATE TABLE IF NOT EXISTS calibration_events (
    id TEXT PRIMARY KEY,
    tool_id TEXT NOT NULL REFERENCES inspection_tools (id),
    performed_on TEXT NOT NULL,
    next_due_on TEXT,
    performed_by TEXT,
    certificate_number TEXT,
    offset_notes TEXT,
    notes TEXT,
    created_at TEXT NOT NULL,
    certificate_path TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS calibration_events_tool_idx
    ON calibration_events (tool_id, performed_on);
