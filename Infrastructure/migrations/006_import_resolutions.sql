-- P3-A1 conflict short fix: immutable, idempotent resolution records plus the
-- durable record of a source/manual divergence kept by ``keep_manual``.
--
-- A resolution is evidence about a preview, not permission to skip validation:
-- apply re-checks every bound revision/digest against live rows. The unique
-- (principal_id, idempotency_key) index makes a replay return the first record
-- and a different body under the same key a conflict.

-- The frozen `ImportPreview.conflict_details` field is additive; persist what
-- the server observed so resolve/apply compare against the same facts.
ALTER TABLE import_previews ADD COLUMN conflict_details TEXT NOT NULL DEFAULT '[]';

CREATE TABLE IF NOT EXISTS import_resolutions (
    resolution_id TEXT PRIMARY KEY,
    kb_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    preview_id TEXT NOT NULL,
    preview_hash TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    expected_active_version_id TEXT,
    decisions TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_import_resolutions_key
    ON import_resolutions (principal_id, idempotency_key);

CREATE INDEX IF NOT EXISTS idx_import_resolutions_preview
    ON import_resolutions (kb_id, source_id, preview_id);

CREATE TABLE IF NOT EXISTS source_divergences (
    divergence_id TEXT PRIMARY KEY,
    resolution_id TEXT NOT NULL,
    kb_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    document_id TEXT NOT NULL,
    source_digest TEXT,
    manual_revision_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_source_divergences_path
    ON source_divergences (source_id, relative_path);
