-- ============================================================================
-- 014: one session per sign-in, so an account can be signed in on several
--      browsers and devices at once. Signing in used to overwrite
--      users.access_token and sign every other browser out. Only a SHA-256
--      hash of the token is stored. users.access_token stays valid for
--      sign-ins made before this migration.
-- ============================================================================
CREATE TABLE IF NOT EXISTS user_sessions (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash CHAR(64) NOT NULL UNIQUE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMP WITH TIME ZONE NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_user_sessions_user ON user_sessions(user_id);
