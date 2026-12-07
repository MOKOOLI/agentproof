-- Immutable, one-time consumption record for an approved browser action.
-- This is an at-most-once authorization claim, not an execution receipt.
CREATE TABLE IF NOT EXISTS agentproof_browser_resume_execution_grants (
    tenant_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    step_index INTEGER NOT NULL CHECK (step_index >= 0),
    action TEXT NOT NULL CHECK (action IN ('browser.navigate', 'browser.read')),
    resource TEXT NOT NULL,
    plan_digest CHAR(64) NOT NULL CHECK (plan_digest ~ '^[0-9a-f]{64}$'),
    manifest_digest CHAR(64) NOT NULL CHECK (manifest_digest ~ '^[0-9a-f]{64}$'),
    policy_revision CHAR(64) NOT NULL CHECK (policy_revision ~ '^[0-9a-f]{64}$'),
    approval_digest CHAR(64) NOT NULL CHECK (approval_digest ~ '^[0-9a-f]{64}$'),
    checkpoint_digest CHAR(64) NOT NULL CHECK (checkpoint_digest ~ '^[0-9a-f]{64}$'),
    lease_owner TEXT NOT NULL,
    lease_token TEXT NOT NULL,
    consumed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, attempt_id),
    FOREIGN KEY (tenant_id, attempt_id)
        REFERENCES agentproof_browser_resume_attempts (tenant_id, attempt_id)
        ON DELETE CASCADE,
    FOREIGN KEY (tenant_id, run_id)
        REFERENCES agentproof_browser_runs (tenant_id, run_id)
);

ALTER TABLE agentproof_browser_resume_execution_grants ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentproof_browser_resume_execution_grants FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON agentproof_browser_resume_execution_grants;
CREATE POLICY tenant_isolation ON agentproof_browser_resume_execution_grants
    USING (tenant_id = current_setting('agentproof.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('agentproof.tenant_id', true));

CREATE OR REPLACE FUNCTION agentproof_reject_browser_resume_execution_grant_mutation()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'browser resume execution grants are immutable';
END;
$$;
DROP TRIGGER IF EXISTS agentproof_browser_resume_execution_grants_immutable
    ON agentproof_browser_resume_execution_grants;
CREATE TRIGGER agentproof_browser_resume_execution_grants_immutable
    BEFORE UPDATE OR DELETE ON agentproof_browser_resume_execution_grants
    FOR EACH ROW EXECUTE FUNCTION agentproof_reject_browser_resume_execution_grant_mutation();
