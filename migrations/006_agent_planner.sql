-- ============================================================================
-- 006: AI planner (project -> child cards with dependencies), auto-merge, deploy
-- ============================================================================

-- kind = 'code' (work on a repo, open a PR) or 'plan' (break a card into child
-- cards; may run before any repo exists: Fleet creates it).
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS kind VARCHAR(20) NOT NULL DEFAULT 'code';
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS merged BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS deploy_url VARCHAR(512) NULL;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS deploy_status VARCHAR(30) NULL;

-- Child cards made by a plan point to the card that was planned. fleet_meta
-- holds what the planner decided for Fleet (node, sandbox image...).
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS plan_parent_id BIGINT NULL REFERENCES tasks(id) ON DELETE SET NULL;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS fleet_meta JSONB NULL;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS deploy_url VARCHAR(512) NULL;

-- A card only starts (AI run) when every card it depends on is done.
CREATE TABLE IF NOT EXISTS task_dependencies (
    task_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    depends_on_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    PRIMARY KEY (task_id, depends_on_id),
    CHECK (task_id <> depends_on_id)
);
CREATE INDEX IF NOT EXISTS idx_task_deps_on ON task_dependencies(depends_on_id);
