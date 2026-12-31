-- Durable tenant/user-scoped fixed-window API rate limits.
CREATE TABLE IF NOT EXISTS agentproof_api_rate_limits (
    tenant_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    bucket TEXT NOT NULL CHECK (bucket ~ '^[a-z][a-z0-9_.-]{0,63}$'),
    window_started_at TIMESTAMPTZ NOT NULL,
    request_count INTEGER NOT NULL CHECK (request_count > 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, user_id, bucket, window_started_at)
);

CREATE INDEX IF NOT EXISTS idx_agentproof_api_rate_limits_tenant_updated
    ON agentproof_api_rate_limits(tenant_id, updated_at);

ALTER TABLE agentproof_api_rate_limits ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentproof_api_rate_limits FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS agentproof_api_rate_limits_tenant_isolation
    ON agentproof_api_rate_limits;
CREATE POLICY agentproof_api_rate_limits_tenant_isolation
    ON agentproof_api_rate_limits
    USING (tenant_id = current_setting('agentproof.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('agentproof.tenant_id', true));
