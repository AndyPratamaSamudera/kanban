-- ============================================================================
-- 002: AI Worker Queue (multi-server, free AI providers via Aider)
-- ============================================================================

-- Board columns can trigger AI runs when a card is moved into them
ALTER TABLE board_columns ADD COLUMN IF NOT EXISTS ai_trigger BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE board_columns ADD COLUMN IF NOT EXISTS ai_done_column_id BIGINT NULL REFERENCES board_columns(id) ON DELETE SET NULL;

-- Default: "In Progress" triggers AI, finished runs go to "Code Review"
UPDATE board_columns SET ai_trigger = TRUE WHERE LOWER(name) = 'in progress';
UPDATE board_columns bc
   SET ai_done_column_id = cr.id
  FROM board_columns cr
 WHERE LOWER(bc.name) = 'in progress'
   AND cr.board_id = bc.board_id
   AND LOWER(cr.name) = 'code review'
   AND bc.ai_done_column_id IS NULL;

-- GitHub repos store an encrypted token (fine-grained PAT: Contents + Pull requests RW)
ALTER TABLE github_repos ADD COLUMN IF NOT EXISTS token_encrypted TEXT NULL;
ALTER TABLE github_repos ADD COLUMN IF NOT EXISTS test_command VARCHAR(255) NULL;

-- Agent run queue fields
ALTER TABLE agent_runs ALTER COLUMN provider SET DEFAULT 'pending';
ALTER TABLE agent_runs ALTER COLUMN model SET DEFAULT 'pending';
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS workspace_id BIGINT NULL REFERENCES workspaces(id) ON DELETE CASCADE;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS repo_id BIGINT NULL REFERENCES github_repos(id) ON DELETE SET NULL;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS instruction TEXT NULL;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS last_comment_id BIGINT NULL;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS worker_id VARCHAR(100) NULL;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS claimed_at TIMESTAMP WITH TIME ZONE NULL;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMP WITH TIME ZONE NULL;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS attempt INT NOT NULL DEFAULT 0;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS created_by BIGINT NULL REFERENCES users(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_agent_runs_queue ON agent_runs(status, started_at);
CREATE INDEX IF NOT EXISTS idx_agent_runs_task ON agent_runs(task_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_agent_logs_run ON agent_logs(agent_run_id, id);

-- Registry of worker servers (for "which servers are online" in UI)
CREATE TABLE IF NOT EXISTS agent_workers (
    id BIGSERIAL PRIMARY KEY,
    workspace_id BIGINT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    name VARCHAR(100) NOT NULL,
    hostname VARCHAR(255) NULL,
    providers JSONB NOT NULL DEFAULT '[]'::jsonb,
    status VARCHAR(20) NOT NULL DEFAULT 'IDLE',
    current_run_id BIGINT NULL,
    last_seen_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (workspace_id, name)
);
