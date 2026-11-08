-- P3-A1 conversational persistence. Sessions pin selection/inference revisions;
-- answers are immutable request snapshots; answer events are persisted before
-- replay so a reconnect cannot re-run generation.

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    principal_id TEXT NOT NULL,
    selection TEXT NOT NULL,
    scope_revision INTEGER NOT NULL,
    history_policy TEXT NOT NULL,
    inference TEXT NOT NULL,
    inference_revision INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS answers (
    answer_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    question TEXT NOT NULL,
    status TEXT NOT NULL,
    answer TEXT NOT NULL,
    effective_selection TEXT,
    scope_revision INTEGER NOT NULL,
    effective_inference TEXT,
    inference_revision INTEGER NOT NULL,
    idempotency_key TEXT,
    request_hash TEXT,
    created_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_answers_idempotency
    ON answers (principal_id, session_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_answers_session ON answers (session_id);

CREATE TABLE IF NOT EXISTS answer_events (
    answer_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    event TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (answer_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_answer_events_answer ON answer_events (answer_id, seq);
