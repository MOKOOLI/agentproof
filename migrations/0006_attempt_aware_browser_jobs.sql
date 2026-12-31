-- Add attempt identity to queue jobs so resume attempts are not conflated
-- with the original run-enqueue job.
ALTER TABLE agentproof_browser_jobs
    ADD COLUMN IF NOT EXISTS job_kind TEXT NOT NULL DEFAULT 'run';
ALTER TABLE agentproof_browser_jobs
    ADD COLUMN IF NOT EXISTS attempt_id TEXT;

ALTER TABLE agentproof_browser_jobs
    DROP CONSTRAINT IF EXISTS agentproof_browser_jobs_tenant_id_run_id_key;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'agentproof_browser_jobs_kind_attempt_check'
          AND conrelid = 'agentproof_browser_jobs'::regclass
    ) THEN
        ALTER TABLE agentproof_browser_jobs
            ADD CONSTRAINT agentproof_browser_jobs_kind_attempt_check
            CHECK (
                job_kind IN ('run', 'resume')
                AND (
                    (job_kind = 'run' AND attempt_id IS NULL)
                    OR (job_kind = 'resume' AND attempt_id IS NOT NULL)
                )
            );
    END IF;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS agentproof_browser_jobs_run_unique_idx
    ON agentproof_browser_jobs (tenant_id, run_id)
    WHERE job_kind = 'run';
CREATE UNIQUE INDEX IF NOT EXISTS agentproof_browser_jobs_resume_unique_idx
    ON agentproof_browser_jobs (tenant_id, attempt_id)
    WHERE job_kind = 'resume';

CREATE INDEX IF NOT EXISTS agentproof_browser_jobs_claim_kind_idx
    ON agentproof_browser_jobs (job_kind, available_at, created_at)
    WHERE status = 'pending';
