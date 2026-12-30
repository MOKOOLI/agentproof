-- Permit a resume attempt to finish in a paused state when a later
-- continuation instruction requires a fresh human approval.
ALTER TABLE agentproof_browser_resume_attempts
    DROP CONSTRAINT IF EXISTS agentproof_browser_resume_attempts_status_check;

ALTER TABLE agentproof_browser_resume_attempts
    ADD CONSTRAINT agentproof_browser_resume_attempts_status_check
    CHECK (status IN ('queued', 'claimed', 'completed', 'failed', 'paused'));
