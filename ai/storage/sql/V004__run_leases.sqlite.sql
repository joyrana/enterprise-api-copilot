-- Exclusive right to change a run, across processes; an expired lease marks a dead owner.
ALTER TABLE runtime_runs ADD COLUMN lease_owner TEXT;
ALTER TABLE runtime_runs ADD COLUMN lease_until REAL;
CREATE INDEX IF NOT EXISTS runtime_runs_status_lease ON runtime_runs (status, lease_until);
