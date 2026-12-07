-- Persist immutable, plan-bound resume cursors.
-- Cursor rows are evidence only; no worker is enabled by this migration.
CREATE TABLE IF NOT EXISTS agentproof_browser_resume_cursors (
    tenant_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    step_index INTEGER NOT NULL CHECK (step_index >= 0),
    action TEXT NOT NULL CHECK (action IN ('browser.navigate', 'browser.read')),
    resource TEXT NOT NULL,
    bootstrap_url TEXT,
    plan_digest CHAR(64) NOT NULL CHECK (plan_digest ~ '^[0-9a-f]{64}$'),
    manifest_digest CHAR(64) NOT NULL CHECK (manifest_digest ~ '^[0-9a-f]{64}$'),
    policy_revision CHAR(64) NOT NULL CHECK (policy_revision ~ '^[0-9a-f]{64}$'),
    checkpoint_digest CHAR(64) NOT NULL CHECK (checkpoint_digest ~ '^[0-9a-f]{64}$'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, attempt_id),
    FOREIGN KEY (tenant_id, attempt_id)
        REFERENCES agentproof_browser_resume_attempts (tenant_id, attempt_id)
        ON DELETE CASCADE,
    FOREIGN KEY (tenant_id, run_id)
        REFERENCES agentproof_browser_runs (tenant_id, run_id),
    CHECK (
        bootstrap_url IS NULL OR
        (bootstrap_url LIKE 'https://%' AND length(bootstrap_url) <= 8192)
    ),
    CHECK (length(resource) BETWEEN 1 AND 253)
);

ALTER TABLE agentproof_browser_resume_cursors ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentproof_browser_resume_cursors FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON agentproof_browser_resume_cursors;
CREATE POLICY tenant_isolation ON agentproof_browser_resume_cursors
    USING (tenant_id = current_setting('agentproof.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('agentproof.tenant_id', true));

CREATE OR REPLACE FUNCTION agentproof_reject_browser_resume_cursor_mutation()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'browser resume cursors are immutable';
END;
$$;
DROP TRIGGER IF EXISTS agentproof_browser_resume_cursors_immutable
    ON agentproof_browser_resume_cursors;
CREATE TRIGGER agentproof_browser_resume_cursors_immutable
    BEFORE UPDATE OR DELETE ON agentproof_browser_resume_cursors
    FOR EACH ROW EXECUTE FUNCTION agentproof_reject_browser_resume_cursor_mutation();
