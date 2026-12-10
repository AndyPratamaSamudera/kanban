-- ============================================================================
-- 011: card previews. Fleet runs the card's branch (or folder) on its server
--      as a preview app; the card keeps its URL and state. Runs of
--      kind = 'preview' start it (instruction '') or stop it ('stop').
-- ============================================================================
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS preview_url VARCHAR(512) NULL;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS preview_status VARCHAR(20) NULL; -- QUEUED | STARTING | LIVE | STOPPING | FAILED | NULL (none)
