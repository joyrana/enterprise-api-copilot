-- Runs are visible to their requester and to approvers, so listing filters by requester.
ALTER TABLE runtime_runs ADD COLUMN requested_by TEXT NOT NULL DEFAULT '';
UPDATE runtime_runs SET requested_by = state_json::json -> 'principal' ->> 'subject';
CREATE INDEX IF NOT EXISTS runtime_runs_requester ON runtime_runs (tenant_id, requested_by, created_at DESC);

-- One row per skill invocation (arguments redacted). Append-only: retention never deletes it.
CREATE TABLE IF NOT EXISTS runtime_audit (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    occurred_at DOUBLE PRECISION NOT NULL,
    tenant_id   TEXT NOT NULL,
    subject     TEXT NOT NULL,
    run_id      TEXT,
    skill_id    TEXT NOT NULL,
    outcome     TEXT NOT NULL,
    event_json  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS runtime_audit_tenant ON runtime_audit (tenant_id, occurred_at DESC);
CREATE INDEX IF NOT EXISTS runtime_audit_run ON runtime_audit (tenant_id, run_id, occurred_at DESC);
