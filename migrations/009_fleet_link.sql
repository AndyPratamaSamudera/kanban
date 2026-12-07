-- ============================================================================
-- 009: "Sign in with Kanban" for the Fleet hub. The account approves Fleet in
--      Kanban, Fleet trades the one-time code for the account's identity and,
--      on the first connect, a worker token of kind 'fleet' for its own board.
-- ============================================================================
CREATE TABLE IF NOT EXISTS fleet_auth_codes (
    id BIGSERIAL PRIMARY KEY,
    code_hash CHAR(64) NOT NULL UNIQUE,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    workspace_id BIGINT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    redirect_uri TEXT NOT NULL,
    expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
    used_at TIMESTAMP WITH TIME ZONE NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_fleet_auth_codes_expires ON fleet_auth_codes(expires_at);

-- 'manual' tokens are made by the user; 'fleet' tokens by the Fleet connect flow.
ALTER TABLE worker_tokens ADD COLUMN IF NOT EXISTS kind VARCHAR(20) NOT NULL DEFAULT 'manual';
