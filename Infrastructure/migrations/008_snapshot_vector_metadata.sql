-- P3: vector snapshots need the immutable index ref and full embedding
-- fingerprint. Keyword-only snapshots keep both columns NULL.
ALTER TABLE snapshots ADD COLUMN vector_index_ref TEXT;
ALTER TABLE snapshots ADD COLUMN embedding_fingerprint TEXT;
