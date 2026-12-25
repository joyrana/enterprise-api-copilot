-- Counters behind the shared limits. period is the window's number (minute or day since 1970).
CREATE TABLE IF NOT EXISTS runtime_usage (
    tenant_id  TEXT NOT NULL,
    kind       TEXT NOT NULL,
    period     INTEGER NOT NULL,
    amount     INTEGER NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (tenant_id, kind, period)
);
CREATE INDEX IF NOT EXISTS runtime_usage_updated ON runtime_usage (updated_at);
