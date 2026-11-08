-- P3-A1 verification identity: a role must not stay "verified" after the model
-- digest changes, so each verification records the identity it actually tested.

ALTER TABLE model_verifications ADD COLUMN model_digest TEXT;
