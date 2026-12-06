-- ============================================================================
-- 005: AI asks the user (human-in-the-loop), quota waits, scoped worker tokens
-- ============================================================================

-- A run can stop to ask the user something (status WAITING_USER). The user's
-- next comment on the card starts a new run that continues from the question.
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS question TEXT NULL;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS resumed_from BIGINT NULL REFERENCES agent_runs(id) ON DELETE SET NULL;

-- When every model is rate-limited the run goes back to QUEUED and is not
-- claimable before not_before (status shown on the card: WAITING_QUOTA).
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS not_before TIMESTAMP WITH TIME ZONE NULL;

-- Worker tokens: may only call the worker protocol (/api/agent/claim and
-- /api/agent/runs/*), unlike users.api_key which has full user rights.
CREATE TABLE IF NOT EXISTS worker_tokens (
    id BIGSERIAL PRIMARY KEY,
    workspace_id BIGINT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name VARCHAR(100) NOT NULL,
    token_hash CHAR(64) NOT NULL UNIQUE,
    token_prefix VARCHAR(16) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_used_at TIMESTAMP WITH TIME ZONE NULL,
    revoked_at TIMESTAMP WITH TIME ZONE NULL
);
CREATE INDEX IF NOT EXISTS idx_worker_tokens_ws ON worker_tokens(workspace_id);
