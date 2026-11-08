-- P3-A1 feedback/issues: negative feedback creates an issue; resolution is
-- optimistic and retest is a separate explicit answer request.

CREATE TABLE IF NOT EXISTS feedback (
    feedback_id TEXT PRIMARY KEY,
    answer_id TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    rating TEXT NOT NULL,
    comment TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_feedback_answer ON feedback (answer_id);

CREATE TABLE IF NOT EXISTS issues (
    issue_id TEXT PRIMARY KEY,
    answer_id TEXT NOT NULL,
    question TEXT NOT NULL,
    status TEXT NOT NULL,
    linked_version_id TEXT,
    linked_revision_id TEXT,
    revision INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_issues_status ON issues (status, issue_id);
