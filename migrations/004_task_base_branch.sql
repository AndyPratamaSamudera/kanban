-- ============================================================================
-- 004: Per-task base branch (picked from GitHub in the card detail)
-- ============================================================================
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS github_base_branch VARCHAR(255) NULL;
