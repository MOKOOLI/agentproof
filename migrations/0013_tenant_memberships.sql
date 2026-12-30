-- Trusted control-plane membership records used by the OIDC subject resolver.
-- This table is intentionally not tenant-RLS scoped: authentication must resolve
-- a subject's membership before a tenant context exists. Restrict this table to
-- the dedicated authentication/control-plane DB role with deployment GRANTs.

CREATE TABLE IF NOT EXISTS agentproof_tenant_memberships (
    issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 2048),
    subject TEXT NOT NULL CHECK (length(subject) BETWEEN 1 AND 512),
    tenant_id TEXT NOT NULL CHECK (length(tenant_id) BETWEEN 1 AND 128),
    user_id TEXT NOT NULL CHECK (length(user_id) BETWEEN 1 AND 512),
    publisher_id TEXT,
    roles TEXT[] NOT NULL CHECK (
        cardinality(roles) BETWEEN 1 AND 16
        AND roles <@ ARRAY[
            'member', 'viewer', 'publisher', 'operator',
            'tenant_admin', 'platform_admin'
        ]::TEXT[]
    ),
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'revoked')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    revoked_at TIMESTAMPTZ,
    PRIMARY KEY (issuer, subject, tenant_id),
    CHECK (
        (status = 'active' AND revoked_at IS NULL)
        OR (status = 'revoked' AND revoked_at IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS agentproof_membership_subject_active_idx
    ON agentproof_tenant_memberships (issuer, subject, tenant_id)
    WHERE status = 'active';

CREATE INDEX IF NOT EXISTS agentproof_membership_tenant_active_idx
    ON agentproof_tenant_memberships (tenant_id, user_id)
    WHERE status = 'active';

COMMENT ON TABLE agentproof_tenant_memberships IS
    'Trusted OIDC subject-to-tenant membership mapping; protect with dedicated DB grants.';
COMMENT ON COLUMN agentproof_tenant_memberships.user_id IS
    'Must equal the OIDC subject while OIDCAuthenticator enforces subject binding.';
