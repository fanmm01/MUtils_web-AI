-- P3-A1 model runtime inventory, immutable inference profile revisions,
-- install previews/verification/bindings and per-call audit state.

CREATE TABLE IF NOT EXISTS model_discoveries (
    report_id TEXT PRIMARY KEY,
    host_id TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    report TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runtime_statuses (
    target_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    observed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS model_refs (
    model_id TEXT PRIMARY KEY,
    runtime_target_id TEXT NOT NULL,
    exact_tag TEXT NOT NULL,
    model_ref TEXT NOT NULL,
    observed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_model_refs_target_tag
    ON model_refs (runtime_target_id, exact_tag);

CREATE TABLE IF NOT EXISTS inference_profiles (
    profile_id TEXT NOT NULL,
    revision TEXT NOT NULL,
    disabled INTEGER NOT NULL DEFAULT 0,
    profile TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, revision)
);

CREATE TABLE IF NOT EXISTS install_previews (
    preview_id TEXT PRIMARY KEY,
    principal_id TEXT NOT NULL,
    target_id TEXT NOT NULL,
    model_ref TEXT NOT NULL,
    preview_hash TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    preview TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS model_verifications (
    model_id TEXT NOT NULL,
    target_id TEXT NOT NULL,
    runtime_version TEXT,
    verified_at TEXT NOT NULL,
    result TEXT NOT NULL,
    PRIMARY KEY (model_id, target_id, verified_at)
);

CREATE TABLE IF NOT EXISTS inference_bindings (
    binding_id TEXT PRIMARY KEY,
    owner_kind TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    binding TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_inference_bindings_owner
    ON inference_bindings (owner_kind, owner_id);

CREATE TABLE IF NOT EXISTS model_calls (
    call_id TEXT PRIMARY KEY,
    owner_kind TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    role TEXT NOT NULL,
    step INTEGER NOT NULL,
    state TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    diagnostic TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_model_call_step
    ON model_calls (owner_kind, owner_id, role, step);

CREATE INDEX IF NOT EXISTS idx_model_calls_owner
    ON model_calls (owner_kind, owner_id, state);
