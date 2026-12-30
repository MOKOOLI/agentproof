-- PostgreSQL browser control-plane schema.
-- Apply once per database before enabling distributed browser workers.
-- Tenant isolation is enforced in PostgreSQL as defense in depth; application
-- identity must still be resolved by the trusted authentication layer.

CREATE TABLE IF NOT EXISTS agentproof_browser_runs (
    tenant_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    created_by TEXT NOT NULL,
    agent_slug TEXT NOT NULL,
    agent_version TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('queued', 'running', 'awaiting_approval', 'succeeded', 'failed', 'cancelled')
    ),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    max_actions INTEGER NOT NULL CHECK (max_actions BETWEEN 1 AND 10000),
    max_duration_seconds INTEGER NOT NULL CHECK (max_duration_seconds BETWEEN 1 AND 86400),
    max_page_chars INTEGER NOT NULL CHECK (max_page_chars BETWEEN 1 AND 100000),
    actions_used INTEGER NOT NULL DEFAULT 0 CHECK (actions_used >= 0),
    cancel_requested BOOLEAN NOT NULL DEFAULT FALSE,
    error TEXT CHECK (error IS NULL OR length(error) <= 2000),
    PRIMARY KEY (tenant_id, run_id)
);

CREATE INDEX IF NOT EXISTS agentproof_runs_tenant_created_idx
    ON agentproof_browser_runs (tenant_id, created_at DESC, run_id DESC);

CREATE TABLE IF NOT EXISTS agentproof_browser_run_events (
    tenant_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    sequence BIGINT NOT NULL CHECK (sequence > 0),
    event_type TEXT NOT NULL CHECK (event_type ~ '^[a-z][a-z0-9_.-]{0,63}$'),
    payload JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, run_id, sequence),
    FOREIGN KEY (tenant_id, run_id)
        REFERENCES agentproof_browser_runs (tenant_id, run_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS agentproof_browser_approvals (
    tenant_id TEXT NOT NULL,
    approval_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    step_index INTEGER NOT NULL CHECK (step_index >= 0),
    action TEXT NOT NULL,
    resource TEXT NOT NULL,
    request_digest CHAR(64) NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'denied')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    decided_at TIMESTAMPTZ,
    decided_by TEXT,
    reason TEXT CHECK (reason IS NULL OR length(reason) <= 1000),
    PRIMARY KEY (tenant_id, approval_id),
    UNIQUE (tenant_id, run_id, request_digest),
    FOREIGN KEY (tenant_id, run_id)
        REFERENCES agentproof_browser_runs (tenant_id, run_id) ON DELETE CASCADE,
    CHECK (
        (status = 'pending' AND decided_at IS NULL AND decided_by IS NULL)
        OR
        (status IN ('approved', 'denied') AND decided_at IS NOT NULL AND decided_by IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS agentproof_approvals_run_idx
    ON agentproof_browser_approvals (tenant_id, run_id, created_at, approval_id);

-- Transactional outbox: run creation and this row must be committed together.
-- The dispatcher publishes only tenant/run references to the leased job queue.
CREATE TABLE IF NOT EXISTS agentproof_browser_outbox (
    outbox_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    event_type TEXT NOT NULL CHECK (event_type = 'browser.run.requested'),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'leased', 'delivered', 'dead')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    available_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    lease_owner TEXT,
    lease_token TEXT,
    lease_expires_at TIMESTAMPTZ,
    last_error TEXT CHECK (last_error IS NULL OR length(last_error) <= 500),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (tenant_id, run_id),
    FOREIGN KEY (tenant_id, run_id)
        REFERENCES agentproof_browser_runs (tenant_id, run_id) ON DELETE CASCADE,
    CHECK (
        (status = 'leased' AND lease_owner IS NOT NULL
         AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
        OR
        (status <> 'leased' AND lease_owner IS NULL
         AND lease_token IS NULL AND lease_expires_at IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS agentproof_outbox_pending_idx
    ON agentproof_browser_outbox (available_at, created_at, outbox_id)
    WHERE status = 'pending';

-- Shared worker queue. It is intentionally not tenant-RLS scoped: trusted workers
-- claim jobs across tenants, while the queue contains only tenant/run references.
-- Runtime roles receive DML privileges through deployment grants; this migration
-- owns schema creation so application credentials never need CREATE/ALTER.
CREATE TABLE IF NOT EXISTS agentproof_browser_jobs (
    job_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('pending', 'leased', 'succeeded', 'dead')
    ),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts INTEGER NOT NULL CHECK (max_attempts > 0),
    available_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    lease_owner TEXT,
    lease_token TEXT,
    lease_expires_at TIMESTAMPTZ,
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (tenant_id, run_id),
    CHECK (
        (status = 'leased' AND lease_owner IS NOT NULL
         AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
        OR
        (status <> 'leased' AND lease_owner IS NULL
         AND lease_token IS NULL AND lease_expires_at IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS agentproof_browser_jobs_claim_idx
    ON agentproof_browser_jobs (available_at, created_at)
    WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS agentproof_browser_jobs_lease_idx
    ON agentproof_browser_jobs (lease_expires_at)
    WHERE status = 'leased';

-- RLS policies use a transaction-local tenant context set by trusted server code.
-- FORCE ensures table owners are subject to policies as well.
DO $$
DECLARE
    table_name TEXT;
BEGIN
    FOREACH table_name IN ARRAY ARRAY[
        'agentproof_browser_runs',
        'agentproof_browser_run_events',
        'agentproof_browser_approvals',
        'agentproof_browser_outbox'
    ]
    LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', table_name);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', table_name);
        EXECUTE format('DROP POLICY IF EXISTS tenant_isolation ON %I', table_name);
        EXECUTE format(
            'CREATE POLICY tenant_isolation ON %I USING '
            || '(tenant_id = current_setting(''agentproof.tenant_id'', true)) '
            || 'WITH CHECK (tenant_id = current_setting(''agentproof.tenant_id'', true))',
            table_name
        );
    END LOOP;
END $$;
