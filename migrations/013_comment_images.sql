-- ============================================================================
-- 013: images pasted in comments are attachments of kind 'COMMENT'; the card's
--      media shows only kind 'CARD'. Comment text refers to them as att:<id>.
-- ============================================================================
ALTER TABLE attachments ADD COLUMN IF NOT EXISTS kind VARCHAR(10) NOT NULL DEFAULT 'CARD';
