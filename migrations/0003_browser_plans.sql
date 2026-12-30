-- Immutable tenant-scoped browser plans. Plans are references, not executable code.
CREATE TABLE IF NOT EXISTS agentproof_browser_plans (
    tenant_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    manifest_digest CHAR(64) NOT NULL CHECK (manifest_digest ~ '^[0-9a-f]{64}$'),
    plan_digest CHAR(64) NOT NULL CHECK (plan_digest ~ '^[0-9a-f]{64}$'),
    plan_json JSONB NOT NULL CHECK (jsonb_typeof(plan_json) = 'array'),
    created_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, run_id),
    FOREIGN KEY (tenant_id, run_id)
        REFERENCES agentproof_browser_runs (tenant_id, run_id) ON DELETE CASCADE
);

ALTER TABLE agentproof_browser_plans ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentproof_browser_plans FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON agentproof_browser_plans;
CREATE POLICY tenant_isolation ON agentproof_browser_plans
    USING (tenant_id = current_setting('agentproof.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('agentproof.tenant_id', true));

CREATE OR REPLACE FUNCTION agentproof_reject_browser_plan_mutation()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'browser plans are immutable';
END;
$$;
DROP TRIGGER IF EXISTS agentproof_browser_plans_immutable ON agentproof_browser_plans;
CREATE TRIGGER agentproof_browser_plans_immutable
    BEFORE UPDATE OR DELETE ON agentproof_browser_plans
    FOR EACH ROW EXECUTE FUNCTION agentproof_reject_browser_plan_mutation();
