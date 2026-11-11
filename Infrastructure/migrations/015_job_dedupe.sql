-- P4-A1 dedupe of concurrent installs: the check "is another transfer for this
-- same target/model already active?" used to be a read-then-enqueue, so two
-- confirmations could both pass and start duplicate pulls. A server-computed
-- dedupe key plus a partial unique index over *active* states makes the
-- database the arbiter; a finished job no longer blocks a legitimate reinstall.
ALTER TABLE jobs ADD COLUMN dedupe_key TEXT;

CREATE UNIQUE INDEX IF NOT EXISTS uq_jobs_active_dedupe
    ON jobs (kind, dedupe_key)
    WHERE dedupe_key IS NOT NULL
      AND state IN ('queued', 'running', 'cancel_requested');
