-- Global worker admission state shared by all worker processes.
-- This is platform control data, not tenant-owned data. Runtime credentials
-- must receive explicit SELECT/UPDATE/INSERT grants outside this migration.
CREATE TABLE IF NOT EXISTS agentproof_worker_control (
    control_id SMALLINT PRIMARY KEY CHECK (control_id = 1),
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    epoch BIGINT NOT NULL DEFAULT 1 CHECK (epoch > 0),
    reason TEXT,
    updated_by TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO agentproof_worker_control (
    control_id, enabled, epoch, reason, updated_by
) VALUES (1, TRUE, 1, 'initial state', 'system')
ON CONFLICT (control_id) DO NOTHING;

CREATE TABLE IF NOT EXISTS agentproof_worker_control_events (
    event_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    control_id SMALLINT NOT NULL DEFAULT 1 CHECK (control_id = 1),
    epoch BIGINT NOT NULL CHECK (epoch > 0),
    enabled BOOLEAN NOT NULL,
    reason TEXT,
    actor_id TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_agentproof_worker_control_events_created
    ON agentproof_worker_control_events(created_at DESC);

INSERT INTO agentproof_worker_control_events (
    control_id, epoch, enabled, reason, actor_id
)
SELECT control.control_id, control.epoch, control.enabled,
       control.reason, control.updated_by
FROM agentproof_worker_control AS control
WHERE NOT EXISTS (
    SELECT 1 FROM agentproof_worker_control_events AS event
    WHERE event.control_id = control.control_id
      AND event.epoch = control.epoch
);

-- Prevent ordinary application roles from rewriting or deleting audit history.
CREATE OR REPLACE FUNCTION agentproof_reject_worker_control_event_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'worker control audit events are immutable';
END;
$$;

DROP TRIGGER IF EXISTS agentproof_worker_control_events_immutable
    ON agentproof_worker_control_events;
CREATE TRIGGER agentproof_worker_control_events_immutable
    BEFORE UPDATE OR DELETE ON agentproof_worker_control_events
    FOR EACH ROW EXECUTE FUNCTION agentproof_reject_worker_control_event_mutation();
