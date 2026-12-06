-- ============================================================================
-- 007: Several GitHub accounts per user; each repo remembers which account
--      reaches it, so the worker gets the right token.
-- ============================================================================
ALTER TABLE github_accounts ADD COLUMN IF NOT EXISTS id BIGSERIAL;
ALTER TABLE github_accounts DROP CONSTRAINT IF EXISTS github_accounts_pkey;
ALTER TABLE github_accounts ADD PRIMARY KEY (id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_github_accounts_user_github ON github_accounts(user_id, github_id);
CREATE INDEX IF NOT EXISTS idx_github_accounts_user ON github_accounts(user_id);

ALTER TABLE github_repos ADD COLUMN IF NOT EXISTS account_id BIGINT NULL
    REFERENCES github_accounts(id) ON DELETE SET NULL;
