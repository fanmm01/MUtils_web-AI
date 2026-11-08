-- P4 Contract Gate: feedback/issue provenance + idempotency + CAS tokens.

ALTER TABLE feedback ADD COLUMN source TEXT NOT NULL DEFAULT 'user_dislike';
ALTER TABLE feedback ADD COLUMN answer_revision_id TEXT;
ALTER TABLE feedback ADD COLUMN question TEXT NOT NULL DEFAULT '';
ALTER TABLE feedback ADD COLUMN request_hash TEXT;
ALTER TABLE feedback ADD COLUMN idempotency_key TEXT;

CREATE UNIQUE INDEX IF NOT EXISTS uq_feedback_idempotency
    ON feedback (principal_id, answer_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

ALTER TABLE issues ADD COLUMN source TEXT NOT NULL DEFAULT 'user_dislike';
ALTER TABLE issues ADD COLUMN feedback_id TEXT;
ALTER TABLE issues ADD COLUMN assigned_principal_id TEXT;
ALTER TABLE issues ADD COLUMN resolution_note TEXT NOT NULL DEFAULT '';
ALTER TABLE issues ADD COLUMN resolved_by TEXT;
ALTER TABLE issues ADD COLUMN resolved_at TEXT;
ALTER TABLE issues ADD COLUMN retest_answer_id TEXT;
ALTER TABLE issues ADD COLUMN retest_requested_at TEXT;

CREATE INDEX IF NOT EXISTS idx_issues_feedback ON issues (feedback_id);
