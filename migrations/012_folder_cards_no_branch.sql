-- ============================================================================
-- 012: cards that run on a folder of a worker have no GitHub branch or PR.
--      Earlier runs stored a made-up ai/KEY branch and the PR_CREATED status.
-- ============================================================================
UPDATE tasks
   SET github_branch = NULL, github_pr_url = NULL, github_pr_number = NULL,
       ai_status = CASE WHEN ai_status = 'PR_CREATED' THEN 'COMMITTED' ELSE ai_status END
 WHERE local_path IS NOT NULL AND local_path <> '';
