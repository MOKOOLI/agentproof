-- Immutable, tenant-scoped workflow recovery checkpoints.
-- Store compact cursors/digests only; never browser cookies, credentials, or raw page bodies.

CREATE TABLE IF NOT EXISTS agentproof_workflow_checkpoints (
    tenant_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    sequence BIGINT NOT NULL CHECK (sequence > 0),
    checkpoint_key TEXT NOT NULL CHECK (checkpoint_key ~ '^[a-z][a-z0-9_.-]{0,95}$'),
    state JSONB NOT NULL CHECK (octet_length(state::text) <= 65536),
    state_digest CHAR(64) NOT NULL CHECK (state_digest ~ '^[0-9a-f]{64}$'),
    idempotency_key TEXT NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 200),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, run_id, sequence),
    UNIQUE (tenant_id, run_id, idempotency_key),
    FOREIGN KEY (tenant_id, run_id)
        REFERENCES agentproof_browser_runs (tenant_id, run_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS agentproof_workflow_checkpoints_latest_idx
    ON agentproof_workflow_checkpoints (tenant_id, run_id, sequence DESC);

ALTER TABLE agentproof_workflow_checkpoints ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentproof_workflow_checkpoints FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON agentproof_workflow_checkpoints;
CREATE POLICY tenant_isolation ON agentproof_workflow_checkpoints
    USING (tenant_id = current_setting('agentproof.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('agentproof.tenant_id', true));


-- Enforce append-only semantics at the database boundary, not just in the API.
CREATE OR REPLACE FUNCTION agentproof_reject_workflow_checkpoint_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'workflow checkpoints are append-only'
        USING ERRCODE = '55000';
END;
$$;

DROP TRIGGER IF EXISTS agentproof_workflow_checkpoints_immutable
    ON agentproof_workflow_checkpoints;
CREATE TRIGGER agentproof_workflow_checkpoints_immutable
    BEFORE UPDATE OR DELETE ON agentproof_workflow_checkpoints
    FOR EACH ROW
    EXECUTE FUNCTION agentproof_reject_workflow_checkpoint_mutation();
