-- Write ledger: the intent to write is recorded before the request is sent, so a lost response
-- or a crash leaves evidence that the action may have happened.
CREATE TABLE IF NOT EXISTS runtime_writes (
    tenant_id   TEXT NOT NULL,
    idem_key    TEXT NOT NULL,
    action_hash TEXT NOT NULL,
    run_id      TEXT,
    status      TEXT NOT NULL CHECK (status IN ('IN_PROGRESS','UNKNOWN','DONE','CLOSED')),
    lease_until DOUBLE PRECISION NOT NULL,
    updated_at  DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (tenant_id, idem_key)
);
CREATE INDEX IF NOT EXISTS runtime_writes_action ON runtime_writes (tenant_id, action_hash, status);

-- Runs can now end a segment with an unknown write outcome.
ALTER TABLE runtime_runs DROP CONSTRAINT IF EXISTS runtime_runs_status_check;
ALTER TABLE runtime_runs ADD CONSTRAINT runtime_runs_status_check CHECK (status IN ('RUNNING','AWAITING_APPROVAL','NEEDS_CLARIFICATION','COMPLETED','REJECTED','FAILED','OUTCOME_UNKNOWN'));
