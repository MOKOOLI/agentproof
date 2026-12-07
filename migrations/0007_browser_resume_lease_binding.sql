-- Bind a resume attempt to the exact active queue lease.
-- This is claim/fencing groundwork only; it does not enable browser execution.
ALTER TABLE agentproof_browser_resume_attempts
    ADD COLUMN IF NOT EXISTS lease_owner TEXT;
ALTER TABLE agentproof_browser_resume_attempts
    ADD COLUMN IF NOT EXISTS lease_token TEXT;
ALTER TABLE agentproof_browser_resume_attempts
    ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS agentproof_browser_resume_lease_idx
    ON agentproof_browser_resume_attempts (lease_expires_at)
    WHERE status = 'claimed';
