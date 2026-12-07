-- ============================================================================
-- 008: One account, one board. A workspace has exactly one member (its owner)
--      and an account belongs to exactly one workspace: no teams, no invites,
--      and accounts are never merged into one board.
--      Existing duplicates are reported and left alone instead of failing startup.
-- ============================================================================
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM workspace_members GROUP BY workspace_id HAVING COUNT(*) > 1) THEN
        RAISE WARNING '008: a workspace has more than one member; one-member rule not enforced';
    ELSE
        CREATE UNIQUE INDEX IF NOT EXISTS uq_workspace_members_one_member ON workspace_members(workspace_id);
    END IF;
    IF EXISTS (SELECT 1 FROM workspace_members GROUP BY user_id HAVING COUNT(*) > 1) THEN
        RAISE WARNING '008: an account is in more than one workspace; one-workspace rule not enforced';
    ELSE
        CREATE UNIQUE INDEX IF NOT EXISTS uq_workspace_members_one_workspace ON workspace_members(user_id);
    END IF;
END $$;
