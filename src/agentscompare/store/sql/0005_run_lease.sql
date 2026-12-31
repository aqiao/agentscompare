CREATE TABLE run_lease (
    run_id TEXT PRIMARY KEY REFERENCES run (id),
    owner_id TEXT NOT NULL,
    owner_pid INTEGER NOT NULL,
    owner_host TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    agent_pid INTEGER,
    agent_pgid INTEGER,
    control_dir TEXT,
    deadline_at TEXT,
    cancel_requested_at TEXT,
    cancel_reason TEXT,
    released_at TEXT
);
