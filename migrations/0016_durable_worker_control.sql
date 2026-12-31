-- Durable platform-wide worker admission control.
-- This is a trusted control-plane table, deliberately not tenant-scoped.
-- Grant SELECT to worker runtime roles; reserve writes for platform control.
CREATE TABLE IF NOT EXISTS agentproof_worker_control (
    control_id SMALLINT PRIMARY KEY CHECK (control_id = 1),
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    epoch BIGINT NOT NULL DEFAULT 1 CHECK (epoch > 0),
    reason TEXT CHECK (reason IS NULL OR length(reason) <= 500),
    updated_by TEXT NOT NULL CHECK (length(updated_by) BETWEEN 1 AND 256),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
INSERT INTO agentproof_worker_control
    (control_id, enabled, epoch, reason, updated_by)
VALUES (1, TRUE, 1, 'initial_state', 'migration')
ON CONFLICT (control_id) DO NOTHING;
CREATE TABLE IF NOT EXISTS agentproof_worker_control_events (
    event_id TEXT PRIMARY KEY,
    epoch BIGINT NOT NULL CHECK (epoch > 0),
    enabled BOOLEAN NOT NULL,
    reason TEXT CHECK (reason IS NULL OR length(reason) <= 500),
    actor TEXT NOT NULL CHECK (length(actor) BETWEEN 1 AND 256),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS agentproof_worker_control_events_epoch_idx
    ON agentproof_worker_control_events (epoch DESC, created_at DESC);
CREATE OR REPLACE FUNCTION agentproof_reject_worker_control_event_mutation()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'worker control events are append-only';
END;
$$;
DROP TRIGGER IF EXISTS agentproof_worker_control_events_immutable
    ON agentproof_worker_control_events;
CREATE TRIGGER agentproof_worker_control_events_immutable
    BEFORE UPDATE OR DELETE ON agentproof_worker_control_events
    FOR EACH ROW EXECUTE FUNCTION agentproof_reject_worker_control_event_mutation();
COMMENT ON TABLE agentproof_worker_control IS
    'Singleton durable worker admission state; not tenant-scoped.';
COMMENT ON TABLE agentproof_worker_control_events IS
    'Append-only audit history for platform-wide worker admission changes.';
