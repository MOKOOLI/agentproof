-- One-time approval consumption and transactional resume outbox.
-- Dispatch is intentionally not wired until the queue supports attempt fencing.
CREATE TABLE IF NOT EXISTS agentproof_browser_resume_attempts (
    tenant_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    approval_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    request_digest CHAR(64) NOT NULL CHECK (request_digest ~ '^[0-9a-f]{64}$'),
    step_index INTEGER NOT NULL CHECK (step_index >= 0),
    action TEXT NOT NULL,
    resource TEXT NOT NULL,
    plan_digest CHAR(64) NOT NULL CHECK (plan_digest ~ '^[0-9a-f]{64}$'),
    manifest_digest CHAR(64) NOT NULL CHECK (manifest_digest ~ '^[0-9a-f]{64}$'),
    policy_revision CHAR(64) NOT NULL CHECK (policy_revision ~ '^[0-9a-f]{64}$'),
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'claimed', 'completed', 'failed')),
    resumed_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, attempt_id),
    UNIQUE (tenant_id, approval_id),
    FOREIGN KEY (tenant_id, approval_id)
        REFERENCES agentproof_browser_approvals (tenant_id, approval_id),
    FOREIGN KEY (tenant_id, run_id)
        REFERENCES agentproof_browser_runs (tenant_id, run_id)
);

CREATE TABLE IF NOT EXISTS agentproof_browser_resume_outbox (
    tenant_id TEXT NOT NULL,
    outbox_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'delivered', 'dead')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    available_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, outbox_id),
    UNIQUE (tenant_id, attempt_id),
    FOREIGN KEY (tenant_id, attempt_id)
        REFERENCES agentproof_browser_resume_attempts (tenant_id, attempt_id)
);

CREATE INDEX IF NOT EXISTS agentproof_resume_outbox_pending_idx
    ON agentproof_browser_resume_outbox (available_at, created_at, outbox_id)
    WHERE status = 'pending';

ALTER TABLE agentproof_browser_resume_attempts ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentproof_browser_resume_attempts FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON agentproof_browser_resume_attempts;
CREATE POLICY tenant_isolation ON agentproof_browser_resume_attempts
    USING (tenant_id = current_setting('agentproof.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('agentproof.tenant_id', true));

ALTER TABLE agentproof_browser_resume_outbox ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentproof_browser_resume_outbox FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON agentproof_browser_resume_outbox;
CREATE POLICY tenant_isolation ON agentproof_browser_resume_outbox
    USING (tenant_id = current_setting('agentproof.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('agentproof.tenant_id', true));
