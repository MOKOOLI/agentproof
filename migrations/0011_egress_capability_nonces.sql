-- Durable one-time consumption ledger for signed browser egress capabilities.
-- The gateway must call this store successfully before opening any outbound socket.
CREATE TABLE IF NOT EXISTS agentproof_egress_capability_nonces (
    tenant_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    nonce TEXT NOT NULL CHECK (length(nonce) BETWEEN 16 AND 256),
    capability_fingerprint CHAR(64) NOT NULL
        CHECK (capability_fingerprint ~ '^[0-9a-f]{64}$'),
    hostname TEXT NOT NULL CHECK (length(hostname) BETWEEN 1 AND 253),
    expires_at TIMESTAMPTZ NOT NULL,
    consumed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, run_id, nonce),
    FOREIGN KEY (tenant_id, run_id)
        REFERENCES agentproof_browser_runs (tenant_id, run_id)
);
CREATE INDEX IF NOT EXISTS agentproof_egress_capability_expiry_idx
    ON agentproof_egress_capability_nonces (expires_at);

ALTER TABLE agentproof_egress_capability_nonces ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentproof_egress_capability_nonces FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON agentproof_egress_capability_nonces;
CREATE POLICY tenant_isolation ON agentproof_egress_capability_nonces
    USING (tenant_id = current_setting('agentproof.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('agentproof.tenant_id', true));

CREATE OR REPLACE FUNCTION agentproof_reject_egress_nonce_mutation()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'egress capability nonce records are immutable';
END;
$$;
DROP TRIGGER IF EXISTS agentproof_egress_capability_nonces_immutable
    ON agentproof_egress_capability_nonces;
CREATE TRIGGER agentproof_egress_capability_nonces_immutable
    BEFORE UPDATE OR DELETE ON agentproof_egress_capability_nonces
    FOR EACH ROW EXECUTE FUNCTION agentproof_reject_egress_nonce_mutation();
