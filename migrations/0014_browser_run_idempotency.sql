-- Durable idempotency ledger for tenant-scoped browser run creation.
-- A reservation and its run/plan/outbox must be committed in one transaction.
-- The API must hash canonical validated request content, never raw header values.

CREATE TABLE IF NOT EXISTS agentproof_browser_idempotency (
    tenant_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    key_digest CHAR(64) NOT NULL CHECK (key_digest ~ '^[0-9a-f]{64}$'),
    request_digest CHAR(64) NOT NULL CHECK (request_digest ~ '^[0-9a-f]{64}$'),
    run_id TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant_id, user_id, key_digest),
    UNIQUE (tenant_id, run_id),
    FOREIGN KEY (tenant_id, run_id)
        REFERENCES agentproof_browser_runs (tenant_id, run_id) ON DELETE CASCADE,
    CHECK (expires_at > created_at)
);

CREATE INDEX IF NOT EXISTS agentproof_browser_idempotency_expiry_idx
    ON agentproof_browser_idempotency (expires_at);

ALTER TABLE agentproof_browser_idempotency ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentproof_browser_idempotency FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON agentproof_browser_idempotency;
CREATE POLICY tenant_isolation ON agentproof_browser_idempotency
    USING (tenant_id = current_setting('agentproof.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('agentproof.tenant_id', true));

COMMENT ON TABLE agentproof_browser_idempotency IS
    'Tenant/user-scoped idempotency records. Application code must serialize claims for a key and create the run, plan, outbox and ledger row atomically.';
COMMENT ON COLUMN agentproof_browser_idempotency.key_digest IS
    'SHA-256 digest of the client idempotency key; raw keys are never persisted.';
COMMENT ON COLUMN agentproof_browser_idempotency.request_digest IS
    'SHA-256 digest of canonical validated request content; mismatches must return HTTP 409.';
