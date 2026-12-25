-- Exclusive right to change a run, across processes; an expired lease marks a dead owner.
ALTER TABLE runtime_runs ADD COLUMN lease_owner TEXT;
ALTER TABLE runtime_runs ADD COLUMN lease_until DOUBLE PRECISION;
CREATE INDEX IF NOT EXISTS runtime_runs_status_lease ON runtime_runs (status, lease_until);
-- The state is always read whole. JSONB refuses strings with \u0000, which users and APIs can send.
ALTER TABLE runtime_runs ALTER COLUMN state_json TYPE TEXT;
ALTER TABLE runtime_idempotency ALTER COLUMN result_json TYPE TEXT;
