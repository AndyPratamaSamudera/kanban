-- ============================================================================
-- 015: a card can work on several code sources at once: GitHub repositories
--      and folders on a worker, mixed. One row per source, in order. The first
--      source is also kept in the card's own columns (github_repo, local_path,
--      ...) so single-source code paths keep working. A preview run of one
--      source names it in agent_runs.source_id.
-- ============================================================================
CREATE TABLE IF NOT EXISTS task_sources (
    id BIGSERIAL PRIMARY KEY,
    task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    position INT NOT NULL DEFAULT 0,
    kind VARCHAR(10) NOT NULL CHECK (kind IN ('GITHUB', 'FOLDER')),
    github_repo VARCHAR(255) NULL,          -- owner/name
    github_account_id BIGINT NULL,          -- the account picked for it (UI)
    base_branch VARCHAR(255) NULL,          -- source branch
    target_branch VARCHAR(255) NULL,        -- PR base; empty = base_branch
    branch VARCHAR(255) NULL,               -- work branch (typed, or set by the AI)
    local_path VARCHAR(1024) NULL,          -- FOLDER: name under the worker's folders root, or a path
    pr_url VARCHAR(512) NULL,
    pr_number INT NULL,
    committed_at TIMESTAMP WITH TIME ZONE NULL,  -- FOLDER: last AI commit
    preview_status VARCHAR(20) NULL,
    preview_url VARCHAR(512) NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_task_sources_task ON task_sources(task_id, position);

-- Every card that already has a repository or a folder gets it as its first source.
INSERT INTO task_sources (task_id, position, kind, github_repo, base_branch, target_branch, branch,
                          local_path, pr_url, pr_number, preview_status, preview_url)
SELECT t.id, 0,
       CASE WHEN COALESCE(t.local_path, '') <> '' THEN 'FOLDER' ELSE 'GITHUB' END,
       CASE WHEN COALESCE(t.local_path, '') <> '' THEN NULL ELSE t.github_repo END,
       t.github_base_branch, t.github_target_branch,
       CASE WHEN COALESCE(t.local_path, '') <> '' THEN NULL ELSE t.github_branch END,
       NULLIF(t.local_path, ''),
       t.github_pr_url, t.github_pr_number, t.preview_status, t.preview_url
FROM tasks t
WHERE (COALESCE(t.local_path, '') <> '' OR COALESCE(t.github_repo, '') <> '')
  AND NOT EXISTS (SELECT 1 FROM task_sources s WHERE s.task_id = t.id);

ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS source_id BIGINT NULL REFERENCES task_sources(id) ON DELETE SET NULL;
