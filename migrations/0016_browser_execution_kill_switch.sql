-- Global emergency switch for browser execution. Runtime roles are read-only.
CREATE TABLE IF NOT EXISTS agentproof_control_plane_flags (
    flag_key TEXT PRIMARY KEY CHECK (flag_key = 'browser_execution_enabled'),
    enabled BOOLEAN NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by TEXT NOT NULL,
    reason TEXT NOT NULL CHECK (length(reason) BETWEEN 1 AND 1000)
);

CREATE TABLE IF NOT EXISTS agentproof_control_plane_flag_events (
    event_id UUID PRIMARY KEY,
    flag_key TEXT NOT NULL CHECK (flag_key = 'browser_execution_enabled'),
    previous_enabled BOOLEAN NOT NULL,
    enabled BOOLEAN NOT NULL,
    actor_id TEXT NOT NULL,
    reason TEXT NOT NULL CHECK (length(reason) BETWEEN 1 AND 1000),
    changed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO agentproof_control_plane_flags (
    flag_key, enabled, updated_by, reason
) VALUES (
    'browser_execution_enabled', FALSE, 'migration:0016',
    'Execution remains disabled until an operator verifies isolation and enables it.'
)
ON CONFLICT (flag_key) DO NOTHING;
