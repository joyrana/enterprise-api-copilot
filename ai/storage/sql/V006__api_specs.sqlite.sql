-- API descriptions a tenant published. Revisions are never changed; at most one is active.
CREATE TABLE IF NOT EXISTS runtime_api_specs (
    tenant_id    TEXT NOT NULL,
    api_id       TEXT NOT NULL,
    revision     INTEGER NOT NULL,
    title        TEXT NOT NULL,
    api_version  TEXT NOT NULL,
    operations   INTEGER NOT NULL,
    content_hash TEXT NOT NULL,
    document     TEXT NOT NULL,
    active       INTEGER NOT NULL,
    created_by   TEXT NOT NULL,
    created_at   DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (tenant_id, api_id, revision)
);
CREATE UNIQUE INDEX IF NOT EXISTS runtime_api_specs_active ON runtime_api_specs (tenant_id, api_id) WHERE active = 1;

-- Counts changes, so every process notices them cheaply; its row also serialises writers.
CREATE TABLE IF NOT EXISTS runtime_api_spec_changes (
    id      INTEGER PRIMARY KEY,
    changes INTEGER NOT NULL
);
INSERT INTO runtime_api_spec_changes (id, changes) VALUES (1, 0);
