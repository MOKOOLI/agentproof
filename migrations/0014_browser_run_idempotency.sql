-- Tenant/user-scoped idempotency for authenticated browser run creation.
-- API only: the worker never reads or mutates this request-deduplication ledger.

CREATE TABLE IF NOT EXISTS agentproof_browser_idempotency_keys (
    tenant_id TEXT NOT NULL CHECK (length(tenant_id) BETWEEN 1 AND 128),
    user_id TEXT NOT NULL CHECK (length(user_id) BETWEEN 1 AND 512),
    idempotency_key TEXT NOT NULL CHECK (
        length(idempotency_key) BETWEEN 8 AND 128
        AND idempotency_key ~ '^[A-Za-z0-9._~-]+$'
    ),
    request_digest TEXT NOT NULL CHECK (request_digest ~ '^[0-9a-f]{64}$'),
    run_id TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() + INTERVAL '24 hours'),
    PRIMARY KEY (tenant_id, user_id, idempotency_key),
    CONSTRAINT agentproof_browser_idempotency_run_fk
        FOREIGN KEY (tenant_id, run_id)
        REFERENCES agentproof_browser_runs (tenant_id, run_id)
        ON DELETE CASCADE
        DEFERRABLE INITIALLY DEFERRED,
    CHECK (expires_at > created_at)
);

CREATE INDEX IF NOT EXISTS agentproof_browser_idempotency_expiry_idx
    ON agentproof_browser_idempotency_keys (expires_at);

ALTER TABLE agentproof_browser_idempotency_keys ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentproof_browser_idempotency_keys FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS agentproof_browser_idempotency_tenant_scope
    ON agentproof_browser_idempotency_keys;
CREATE POLICY agentproof_browser_idempotency_tenant_scope
    ON agentproof_browser_idempotency_keys
    USING (
        tenant_id = current_setting('agentproof.tenant_id', true)
    )
    WITH CHECK (
        tenant_id = current_setting('agentproof.tenant_id', true)
    );

COMMENT ON TABLE agentproof_browser_idempotency_keys IS
    '24-hour tenant/user-scoped request deduplication for atomic browser run creation.';
COMMENT ON COLUMN agentproof_browser_idempotency_keys.request_digest IS
    'SHA-256 of canonical authenticated run request including manifest and plan digests.';
