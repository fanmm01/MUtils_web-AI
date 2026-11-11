-- P4-A1: retest idempotency (principal + issue + key -> original answer).

CREATE TABLE IF NOT EXISTS issue_retests (
    principal_id TEXT NOT NULL,
    issue_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    answer_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (principal_id, issue_id, idempotency_key)
);
