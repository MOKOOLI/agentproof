-- PostgreSQL Marketplace registry.
-- Public immutable metadata/artifacts; tenant installation consent is RLS-scoped.
-- Publisher identity must be supplied by the trusted authentication layer.

CREATE TABLE IF NOT EXISTS agentproof_marketplace_versions (
    slug TEXT NOT NULL,
    version TEXT NOT NULL,
    publisher_id TEXT NOT NULL,
    manifest_json TEXT NOT NULL,
    manifest_digest CHAR(64) NOT NULL CHECK (manifest_digest ~ '^[0-9a-f]{64}$'),
    artifact_digest CHAR(64) NOT NULL CHECK (artifact_digest ~ '^[0-9a-f]{64}$'),
    artifact BYTEA NOT NULL,
    artifact_size BIGINT NOT NULL CHECK (artifact_size > 0),
    published_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (slug, version),
    CHECK (octet_length(artifact) = artifact_size)
);

CREATE INDEX IF NOT EXISTS agentproof_marketplace_publisher_idx
    ON agentproof_marketplace_versions (publisher_id, published_at DESC);

-- Published versions are immutable. Revoke mutation privileges from the
-- application role in deployment grants as well; this trigger is defense-in-depth.
CREATE OR REPLACE FUNCTION agentproof_reject_marketplace_version_mutation()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'published marketplace versions are immutable';
END;
$$;

DROP TRIGGER IF EXISTS agentproof_marketplace_versions_immutable
    ON agentproof_marketplace_versions;
CREATE TRIGGER agentproof_marketplace_versions_immutable
    BEFORE UPDATE OR DELETE ON agentproof_marketplace_versions
    FOR EACH ROW EXECUTE FUNCTION agentproof_reject_marketplace_version_mutation();

CREATE TABLE IF NOT EXISTS agentproof_marketplace_installation_consents (
    tenant_id TEXT NOT NULL,
    slug TEXT NOT NULL,
    version TEXT NOT NULL,
    manifest_digest CHAR(64) NOT NULL CHECK (manifest_digest ~ '^[0-9a-f]{64}$'),
    granted_by TEXT NOT NULL,
    granted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, slug, version),
    FOREIGN KEY (slug, version)
        REFERENCES agentproof_marketplace_versions (slug, version)
);

CREATE INDEX IF NOT EXISTS agentproof_marketplace_consent_tenant_idx
    ON agentproof_marketplace_installation_consents (tenant_id, granted_at DESC);

ALTER TABLE agentproof_marketplace_installation_consents ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentproof_marketplace_installation_consents FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation
    ON agentproof_marketplace_installation_consents;
CREATE POLICY tenant_isolation
    ON agentproof_marketplace_installation_consents
    USING (tenant_id = current_setting('agentproof.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('agentproof.tenant_id', true));

-- Published marketplace versions are intentionally discoverable to authenticated
-- marketplace users. Deployment must still restrict INSERT to the API role and
-- must never grant UPDATE/DELETE to the application role.
