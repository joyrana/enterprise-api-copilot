-- Write ledger: the intent to write is recorded before the request is sent, so a lost response
-- or a crash leaves evidence that the action may have happened.
CREATE TABLE IF NOT EXISTS runtime_writes (
    tenant_id   TEXT NOT NULL,
    idem_key    TEXT NOT NULL,
    action_hash TEXT NOT NULL,
    run_id      TEXT,
    status      TEXT NOT NULL CHECK (status IN ('IN_PROGRESS','UNKNOWN','DONE','CLOSED')),
    lease_until REAL NOT NULL,
    updated_at  REAL NOT NULL,
    PRIMARY KEY (tenant_id, idem_key)
);
CREATE INDEX IF NOT EXISTS runtime_writes_action ON runtime_writes (tenant_id, action_hash, status);
