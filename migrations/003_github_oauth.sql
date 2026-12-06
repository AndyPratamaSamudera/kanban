-- ============================================================================
-- 003: GitHub OAuth accounts ("Login with GitHub")
-- ============================================================================
CREATE TABLE IF NOT EXISTS github_accounts (
    user_id BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    workspace_id BIGINT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    github_id BIGINT NOT NULL,
    github_login VARCHAR(100) NOT NULL,
    avatar_url VARCHAR(512) NULL,
    token_encrypted TEXT NOT NULL,
    scopes VARCHAR(255) NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_github_accounts_workspace ON github_accounts(workspace_id);
