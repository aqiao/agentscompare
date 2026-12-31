CREATE TABLE raw_event_line (
    run_id TEXT NOT NULL REFERENCES run (id),
    line_no INTEGER NOT NULL CHECK (line_no >= 1),
    received_at TEXT NOT NULL,
    byte_offset INTEGER NOT NULL,
    byte_length INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    PRIMARY KEY (run_id, line_no)
);

CREATE TABLE event_conversion (
    run_id TEXT PRIMARY KEY REFERENCES run (id),
    converter TEXT NOT NULL,
    converter_version TEXT NOT NULL,
    raw_sha256 TEXT,
    events_sha256 TEXT,
    event_count INTEGER NOT NULL,
    generated_at TEXT NOT NULL
);
