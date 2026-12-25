-- A decision is recorded before the agent acts on it, then completed with what happened. A run can
-- be decided more than once: a write with an unknown outcome is approved again to resend it.
ALTER TABLE platform_approval_decisions DROP CONSTRAINT uq_platform_decision;
ALTER TABLE platform_approval_decisions ADD COLUMN outcome VARCHAR(32) DEFAULT 'RECORDED' NOT NULL;
CREATE INDEX idx_platform_decisions_run ON platform_approval_decisions (run_id, decided_at);

-- Subjects of external identity providers can be longer than 128 characters.
ALTER TABLE platform_approval_decisions ALTER COLUMN decided_by SET DATA TYPE VARCHAR(256);
ALTER TABLE platform_audit_log ALTER COLUMN subject SET DATA TYPE VARCHAR(256);
