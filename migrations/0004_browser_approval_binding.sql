-- Bind durable browser approvals to the immutable pause checkpoint and policy snapshot.
-- Existing approvals remain readable but are intentionally ineligible for resume
-- because their additional binding fields are NULL.
ALTER TABLE agentproof_browser_approvals
    ADD COLUMN IF NOT EXISTS plan_digest CHAR(64);
ALTER TABLE agentproof_browser_approvals
    ADD COLUMN IF NOT EXISTS manifest_digest CHAR(64);
ALTER TABLE agentproof_browser_approvals
    ADD COLUMN IF NOT EXISTS policy_revision CHAR(64);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'agentproof_approval_plan_digest_format'
    ) THEN
        ALTER TABLE agentproof_browser_approvals
            ADD CONSTRAINT agentproof_approval_plan_digest_format
            CHECK (plan_digest IS NULL OR plan_digest ~ '^[0-9a-f]{64}$');
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'agentproof_approval_manifest_digest_format'
    ) THEN
        ALTER TABLE agentproof_browser_approvals
            ADD CONSTRAINT agentproof_approval_manifest_digest_format
            CHECK (manifest_digest IS NULL OR manifest_digest ~ '^[0-9a-f]{64}$');
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'agentproof_approval_policy_revision_format'
    ) THEN
        ALTER TABLE agentproof_browser_approvals
            ADD CONSTRAINT agentproof_approval_policy_revision_format
            CHECK (policy_revision IS NULL OR policy_revision ~ '^[0-9a-f]{64}$');
    END IF;
END $$;
