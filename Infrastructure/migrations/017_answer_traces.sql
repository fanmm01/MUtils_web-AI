-- Local diagnostic index only: free-form text lives in opt-in payload files.
-- No foreign key: traces can precede answer persistence and survive failed writes.
CREATE TABLE IF NOT EXISTS answer_traces (
    record_id TEXT PRIMARY KEY,
    trace_id TEXT NOT NULL,
    answer_id TEXT NOT NULL,
    launch_id TEXT NOT NULL,
    call_id TEXT,
    stage TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL DEFAULT 'ok',
    reason_code TEXT NOT NULL DEFAULT 'stage_recorded',
    message TEXT NOT NULL DEFAULT '',
    details_json TEXT NOT NULL DEFAULT '{}',
    payload_path TEXT,
    payload_digest TEXT NOT NULL,
    payload_bytes INTEGER NOT NULL DEFAULT 0,
    truncated INTEGER NOT NULL DEFAULT 0 CHECK (truncated IN (0, 1)),
    mode TEXT NOT NULL DEFAULT 'off' CHECK (mode IN ('off', 'local')),
    process_id INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_answer_traces_answer
    ON answer_traces (answer_id, created_at);
CREATE INDEX IF NOT EXISTS idx_answer_traces_launch
    ON answer_traces (launch_id, created_at);
CREATE INDEX IF NOT EXISTS idx_answer_traces_call
    ON answer_traces (call_id, stage, attempt);
