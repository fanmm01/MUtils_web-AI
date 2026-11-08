-- P3-A1 multi-turn history: a completed answer records the segment it belongs
-- to. Segments are derived from the resolved scope content (not the random
-- prepared-selection id), so a later turn in the same scope can carry history.

ALTER TABLE answers ADD COLUMN segment_id TEXT;
