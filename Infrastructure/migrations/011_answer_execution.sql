-- P3-A1 asynchronous answers: an accepted answer carries everything needed to
-- execute after the HTTP request returns (binding, access snapshot, revisions).
-- Background execution never re-reads a mutable session.

ALTER TABLE answers ADD COLUMN binding_id TEXT;
ALTER TABLE answers ADD COLUMN access_scope TEXT;
