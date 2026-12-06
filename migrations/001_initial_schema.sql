-- ============================================================================
-- Migration 001: Initial Relational Schema + pgvector for Kanban Platform
-- PostgreSQL 15+ Target: database `kanban`
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS "vector";

-- ----------------------------------------------------------------------------
-- 1. Users & Authentication
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS users (
    id BIGSERIAL PRIMARY KEY,
    name VARCHAR(60) NOT NULL UNIQUE,
    email VARCHAR(255) NOT NULL UNIQUE,
    password_hash VARCHAR(255) NOT NULL,
    image VARCHAR(512) NULL,
    access_token CHAR(64) NULL UNIQUE,
    access_token_expires_at TIMESTAMP WITH TIME ZONE NULL,
    api_key CHAR(64) NULL UNIQUE,
    email_verified_at TIMESTAMP WITH TIME ZONE NULL,
    last_login_at TIMESTAMP WITH TIME ZONE NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS user_registrations (
    id BIGSERIAL PRIMARY KEY,
    name VARCHAR(60) NOT NULL,
    email VARCHAR(255) NOT NULL UNIQUE,
    password_hash VARCHAR(255) NOT NULL,
    image VARCHAR(512) NULL,
    otp_code_hash CHAR(64) NOT NULL,
    otp_expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
    otp_attempts SMALLINT NOT NULL DEFAULT 0,
    is_verified BOOLEAN NOT NULL DEFAULT FALSE,
    ip_address INET NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS user_password_reset_requests (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT REFERENCES users(id) ON DELETE SET NULL,
    email VARCHAR(255) NOT NULL,
    otp_code_hash CHAR(64) NOT NULL,
    otp_expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
    otp_attempts SMALLINT NOT NULL DEFAULT 0,
    is_used BOOLEAN NOT NULL DEFAULT FALSE,
    ip_address INET NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- ----------------------------------------------------------------------------
-- 2. Workspaces & Projects
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS workspaces (
    id BIGSERIAL PRIMARY KEY,
    name VARCHAR(120) NOT NULL,
    slug VARCHAR(60) NOT NULL UNIQUE,
    owner_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS workspace_members (
    id BIGSERIAL PRIMARY KEY,
    workspace_id BIGINT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role VARCHAR(30) NOT NULL DEFAULT 'member',
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (workspace_id, user_id)
);

CREATE TABLE IF NOT EXISTS projects (
    id BIGSERIAL PRIMARY KEY,
    workspace_id BIGINT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    name VARCHAR(120) NOT NULL,
    key VARCHAR(10) NOT NULL,
    description TEXT NULL,
    default_repo_url VARCHAR(512) NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (workspace_id, key)
);

-- ----------------------------------------------------------------------------
-- 3. Boards & Columns (Configurable Jira-like Workflow)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS boards (
    id BIGSERIAL PRIMARY KEY,
    workspace_id BIGINT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    project_id BIGINT NULL REFERENCES projects(id) ON DELETE CASCADE,
    name VARCHAR(120) NOT NULL,
    position INT NOT NULL DEFAULT 0,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS board_columns (
    id BIGSERIAL PRIMARY KEY,
    board_id BIGINT NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
    name VARCHAR(120) NOT NULL,
    position INT NOT NULL DEFAULT 0,
    category VARCHAR(30) NOT NULL DEFAULT 'to_do',
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- ----------------------------------------------------------------------------
-- 4. Tasks & Subtasks
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS tasks (
    id BIGSERIAL PRIMARY KEY,
    workspace_id BIGINT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    project_id BIGINT NULL REFERENCES projects(id) ON DELETE SET NULL,
    board_id BIGINT NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
    column_id BIGINT NOT NULL REFERENCES board_columns(id) ON DELETE RESTRICT,
    task_number INT NOT NULL,
    task_key VARCHAR(20) NOT NULL,
    title VARCHAR(255) NOT NULL,
    description TEXT NULL,
    acceptance_criteria TEXT NULL,
    priority VARCHAR(20) NOT NULL DEFAULT 'MEDIUM',
    position INT NOT NULL DEFAULT 0,
    due_date DATE NULL,
    assignee_id BIGINT NULL REFERENCES users(id) ON DELETE SET NULL,
    creator_id BIGINT NULL REFERENCES users(id) ON DELETE SET NULL,
    ai_agent_id VARCHAR(64) NULL,
    ai_status VARCHAR(20) NOT NULL DEFAULT 'IDLE',
    github_repo VARCHAR(255) NULL,
    github_branch VARCHAR(255) NULL,
    github_pr_number INT NULL,
    github_pr_url VARCHAR(512) NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (workspace_id, task_key)
);

CREATE TABLE IF NOT EXISTS subtasks (
    id BIGSERIAL PRIMARY KEY,
    task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    title VARCHAR(255) NOT NULL,
    is_completed BOOLEAN NOT NULL DEFAULT FALSE,
    position INT NOT NULL DEFAULT 0,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- ----------------------------------------------------------------------------
-- 5. Labels & Task-Label Relations
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS labels (
    id BIGSERIAL PRIMARY KEY,
    workspace_id BIGINT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    name VARCHAR(50) NOT NULL,
    color VARCHAR(20) NOT NULL DEFAULT '#6366f1',
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (workspace_id, name)
);

CREATE TABLE IF NOT EXISTS task_labels (
    task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    label_id BIGINT NOT NULL REFERENCES labels(id) ON DELETE CASCADE,
    PRIMARY KEY (task_id, label_id)
);

-- ----------------------------------------------------------------------------
-- 6. Attachments (Beacon Frames + External URLs + Local)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS attachments (
    id BIGSERIAL PRIMARY KEY,
    task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    name VARCHAR(255) NOT NULL,
    storage_type VARCHAR(30) NOT NULL DEFAULT 'BEACON_FRAMES',
    url_or_key TEXT NOT NULL,
    mime_type VARCHAR(100) NULL,
    file_size BIGINT NULL,
    position INT NOT NULL DEFAULT 0,
    uploaded_by BIGINT NULL REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- ----------------------------------------------------------------------------
-- 7. Comments & Activity Logs
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS comments (
    id BIGSERIAL PRIMARY KEY,
    task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    user_id BIGINT NULL REFERENCES users(id) ON DELETE SET NULL,
    author_type VARCHAR(20) NOT NULL DEFAULT 'USER',
    content TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS activity_logs (
    id BIGSERIAL PRIMARY KEY,
    task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    user_id BIGINT NULL REFERENCES users(id) ON DELETE SET NULL,
    action VARCHAR(50) NOT NULL,
    details JSONB NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- ----------------------------------------------------------------------------
-- 8. GitHub Integration
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS github_repos (
    id BIGSERIAL PRIMARY KEY,
    workspace_id BIGINT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    owner VARCHAR(100) NOT NULL,
    name VARCHAR(100) NOT NULL,
    default_branch VARCHAR(100) NOT NULL DEFAULT 'main',
    webhook_secret VARCHAR(255) NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (workspace_id, owner, name)
);

-- ----------------------------------------------------------------------------
-- 9. AI Providers, Agent Runs & MCP Servers
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ai_providers (
    id BIGSERIAL PRIMARY KEY,
    workspace_id BIGINT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    name VARCHAR(60) NOT NULL,
    base_url VARCHAR(255) NULL,
    api_key_encrypted TEXT NULL,
    is_default BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS agent_runs (
    id BIGSERIAL PRIMARY KEY,
    task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    provider VARCHAR(50) NOT NULL,
    model VARCHAR(100) NOT NULL,
    status VARCHAR(30) NOT NULL DEFAULT 'PENDING',
    branch_name VARCHAR(255) NULL,
    pr_number INT NULL,
    pr_url VARCHAR(512) NULL,
    error_message TEXT NULL,
    summary TEXT NULL,
    started_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TIMESTAMP WITH TIME ZONE NULL
);

CREATE TABLE IF NOT EXISTS agent_logs (
    id BIGSERIAL PRIMARY KEY,
    agent_run_id BIGINT NOT NULL REFERENCES agent_runs(id) ON DELETE CASCADE,
    level VARCHAR(20) NOT NULL DEFAULT 'INFO',
    message TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS mcp_servers (
    id BIGSERIAL PRIMARY KEY,
    workspace_id BIGINT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    name VARCHAR(100) NOT NULL,
    transport_type VARCHAR(20) NOT NULL DEFAULT 'stdio',
    config JSONB NOT NULL DEFAULT '{}'::jsonb,
    is_enabled BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- ----------------------------------------------------------------------------
-- 10. Semantic Retrieval with pgvector
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS task_embeddings (
    task_id BIGINT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
    embedding vector(1536) NULL,
    content_hash CHAR(64) NOT NULL,
    model_name VARCHAR(80) NOT NULL DEFAULT 'text-embedding-3-small',
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- ----------------------------------------------------------------------------
-- 11. Performance Indexes
-- ----------------------------------------------------------------------------
CREATE INDEX IF NOT EXISTS idx_users_access_token ON users(access_token);
CREATE INDEX IF NOT EXISTS idx_users_api_key ON users(api_key);
CREATE INDEX IF NOT EXISTS idx_workspaces_owner ON workspaces(owner_id);
CREATE INDEX IF NOT EXISTS idx_boards_workspace ON boards(workspace_id, position);
CREATE INDEX IF NOT EXISTS idx_columns_board ON board_columns(board_id, position);
CREATE INDEX IF NOT EXISTS idx_tasks_board_column ON tasks(board_id, column_id, position);
CREATE INDEX IF NOT EXISTS idx_tasks_assignee ON tasks(assignee_id);
CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_id);
CREATE INDEX IF NOT EXISTS idx_tasks_task_key ON tasks(task_key);
CREATE INDEX IF NOT EXISTS idx_subtasks_task ON subtasks(task_id, position);
CREATE INDEX IF NOT EXISTS idx_attachments_task ON attachments(task_id, position);
CREATE INDEX IF NOT EXISTS idx_comments_task ON comments(task_id, created_at);
CREATE INDEX IF NOT EXISTS idx_activity_logs_task ON activity_logs(task_id, created_at);
CREATE INDEX IF NOT EXISTS idx_agent_runs_task ON agent_runs(task_id, started_at);
CREATE INDEX IF NOT EXISTS idx_agent_logs_run ON agent_logs(agent_run_id, created_at);

-- HNSW Vector Index for Fast Cosine Similarity Retrieval
CREATE INDEX IF NOT EXISTS idx_task_embeddings_hnsw 
ON task_embeddings USING hnsw (embedding vector_cosine_ops);

-- ----------------------------------------------------------------------------
-- 12. Default Seed Data (Ocean user + Default Workspace + Jira Workflow)
-- ----------------------------------------------------------------------------
INSERT INTO users (id, name, email, password_hash, email_verified_at)
VALUES (
    1,
    'ocean',
    'ocean@local',
    'pbkdf2$120000$681df96d8950561de1daed457e9a2b16$1af045ee425c266425d0d80082d0f4631d2b1de5b63081eabfdfca4cb360667a',
    NOW()
)
ON CONFLICT (email) DO NOTHING;

INSERT INTO workspaces (id, name, slug, owner_id)
VALUES (1, 'Personal Workspace', 'personal', 1)
ON CONFLICT (slug) DO NOTHING;

INSERT INTO workspace_members (workspace_id, user_id, role)
VALUES (1, 1, 'owner')
ON CONFLICT (workspace_id, user_id) DO NOTHING;

INSERT INTO projects (id, workspace_id, name, key, description)
VALUES (1, 1, 'Main Project', 'KAN', 'Primary Kanban Project for AI and Development')
ON CONFLICT (workspace_id, key) DO NOTHING;

INSERT INTO boards (id, workspace_id, project_id, name, position)
VALUES (1, 1, 1, 'Development Board', 0)
ON CONFLICT (id) DO NOTHING;

-- Standard Jira Workflow Columns
INSERT INTO board_columns (id, board_id, name, position, category)
VALUES 
    (1, 1, 'Backlog', 0, 'backlog'),
    (2, 1, 'To Do', 1, 'to_do'),
    (3, 1, 'In Progress', 2, 'in_progress'),
    (4, 1, 'Code Review', 3, 'review'),
    (5, 1, 'UI Review', 4, 'review'),
    (6, 1, 'Functional Test', 5, 'review'),
    (7, 1, 'Done', 6, 'done')
ON CONFLICT (id) DO NOTHING;

-- Default Labels
INSERT INTO labels (workspace_id, name, color)
VALUES
    (1, 'feature', '#10b981'),
    (1, 'bug-fix', '#ef4444'),
    (1, 'ai-ready', '#8b5cf6'),
    (1, 'claude', '#f59e0b'),
    (1, 'code-review', '#06b6d4')
ON CONFLICT (workspace_id, name) DO NOTHING;

-- Sample Initial Task: KAN-1
INSERT INTO tasks (
    id, workspace_id, project_id, board_id, column_id,
    task_number, task_key, title, description, acceptance_criteria, priority, position, creator_id
)
VALUES (
    1, 1, 1, 1, 2,
    1, 'KAN-1',
    'Setup AI Coding Agent Pipeline with MCP & GitHub',
    'Set up the path for an AI agent to take tasks from the Kanban board to a GitHub repository using MCP tools.',
    '- The agent can read the acceptance criteria.\n- The agent creates a work branch automatically.\n- The agent runs the tests and opens a pull request.',
    'HIGH', 0, 1
)
ON CONFLICT (workspace_id, task_key) DO NOTHING;

-- Subtasks for KAN-1
INSERT INTO subtasks (task_id, title, is_completed, position)
VALUES
    (1, 'Connect the GitHub repository', FALSE, 0),
    (1, 'Test the MCP tool runner', FALSE, 1),
    (1, 'Verify the PR status webhook', FALSE, 2)
ON CONFLICT DO NOTHING;

-- Reset identity sequence counters to prevent id collisions on new inserts
SELECT setval('users_id_seq', (SELECT COALESCE(MAX(id), 1) FROM users));
SELECT setval('workspaces_id_seq', (SELECT COALESCE(MAX(id), 1) FROM workspaces));
SELECT setval('workspace_members_id_seq', (SELECT COALESCE(MAX(id), 1) FROM workspace_members));
SELECT setval('projects_id_seq', (SELECT COALESCE(MAX(id), 1) FROM projects));
SELECT setval('boards_id_seq', (SELECT COALESCE(MAX(id), 1) FROM boards));
SELECT setval('board_columns_id_seq', (SELECT COALESCE(MAX(id), 1) FROM board_columns));
SELECT setval('tasks_id_seq', (SELECT COALESCE(MAX(id), 1) FROM tasks));
SELECT setval('subtasks_id_seq', (SELECT COALESCE(MAX(id), 1) FROM subtasks));
SELECT setval('labels_id_seq', (SELECT COALESCE(MAX(id), 1) FROM labels));
