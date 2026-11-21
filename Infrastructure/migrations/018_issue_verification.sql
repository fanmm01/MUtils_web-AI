ALTER TABLE issues ADD COLUMN reason TEXT NOT NULL DEFAULT '';
ALTER TABLE issues ADD COLUMN supplement_verified INTEGER NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS idx_issues_answer ON issues (answer_id);
