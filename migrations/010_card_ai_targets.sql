-- ============================================================================
-- 010: per-card AI targets. A card picks its worker, its model, the PR target
--      branch, or a folder on the worker instead of a GitHub repo; Fleet
--      reports its servers and the models an account can use.
-- ============================================================================
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS ai_node VARCHAR(100) NULL;   -- worker (Fleet server) name; NULL = any
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS ai_model VARCHAR(200) NULL;  -- "provider/model"; NULL = the account's order
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS github_target_branch VARCHAR(255) NULL; -- PR base; NULL = base branch
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS local_path TEXT NULL;        -- folder on the worker (no GitHub)

-- What Fleet last reported for a workspace: its servers and the models it can call.
CREATE TABLE IF NOT EXISTS agent_inventory (
    workspace_id BIGINT PRIMARY KEY REFERENCES workspaces(id) ON DELETE CASCADE,
    nodes JSONB NOT NULL DEFAULT '[]'::jsonb,
    models JSONB NOT NULL DEFAULT '[]'::jsonb,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);
