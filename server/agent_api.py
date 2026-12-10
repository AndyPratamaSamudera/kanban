#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AI Agent queue & GitHub integration.

Flow (Jira-like):
  1. User writes a comment on a card (optionally prefixed with "@ai").
  2. User moves the card into a column with ai_trigger = TRUE (default: "In Progress").
  3. move_task() calls maybe_trigger_on_move() -> an agent_runs row is QUEUED.
  4. Any number of workers (worker/worker.py, on any server) poll POST /api/agent/claim.
     Postgres "FOR UPDATE SKIP LOCKED" guarantees each run is claimed by exactly one worker.
  5. Worker clones repo, runs Aider with a free model, pushes a branch and opens a PR,
     streaming logs back via /api/agent/runs/<id>/log.
  6. Worker calls /complete (or /fail): we post an AI comment, update the card and move it
     to the column's ai_done_column_id (default: "Code Review").
"""

import base64
import hashlib
import json
import os
import re

from server.auth_api import ApiError
from server.beacon import broadcast_event
from server.db import execute, query, transaction

STALE_MINUTES = int(os.environ.get("AGENT_STALE_MINUTES", "10"))
MAX_ATTEMPTS = int(os.environ.get("AGENT_MAX_ATTEMPTS", "3"))
ACTIVE_STATUSES = ("QUEUED", "RUNNING")


# ----------------------------------------------------------------------------
# Token encryption (Fernet key derived from server secret)
# ----------------------------------------------------------------------------
def _fernet():
    from cryptography.fernet import Fernet

    secret = os.environ.get("AGENT_SECRET_KEY") or os.environ.get("JWT_SECRET")
    if not secret:
        raise ApiError(500, "JWT_SECRET / AGENT_SECRET_KEY is not set in .env")
    key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode("utf-8")).digest())
    return Fernet(key)


def encrypt_token(token):
    return _fernet().encrypt(token.encode("utf-8")).decode("ascii")


def decrypt_token(blob):
    if not blob:
        return None
    return _fernet().decrypt(blob.encode("ascii")).decode("utf-8")


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------
def _workspace(user):
    from server.kanban_api import get_user_workspace

    return get_user_workspace(user["id"])


_ATT_IMG = re.compile(r"!\[([^\]]*)\]\(att:\d+\)")


def _ai_text(content):
    """Comment text for the AI: images pasted in comments become [image: name]."""
    return _ATT_IMG.sub(lambda m: f"[image: {m.group(1) or 'image'}]", content or "")


def _slug(text, maxlen=40):
    s = re.sub(r"[^a-zA-Z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:maxlen].strip("-") or "task"


def _broadcast(board_id, event_type, payload):
    broadcast_event(room_id=f"board_{board_id}", event_type=event_type, payload=payload)


def _set_task_ai_status(task_id, board_id, status, extra_sql="", extra_params=()):
    execute(
        f"UPDATE tasks SET ai_status = %s{extra_sql}, updated_at = NOW() WHERE id = %s;",
        (status, *extra_params, task_id),
    )
    _broadcast(board_id, "AI_STATUS", {"task_id": task_id, "ai_status": status})


def _add_ai_comment(task_id, content, board_id=None):
    row = query(
        "INSERT INTO comments (task_id, user_id, author_type, content) VALUES (%s, NULL, 'AI', %s) RETURNING id;",
        (task_id, content),
        one=True,
        commit=True,
    )
    if board_id is not None:
        _broadcast(board_id, "COMMENT_ADDED", {"task_id": task_id, "comment_id": row["id"]})
    return row["id"]


def apply_ai_column_defaults(board_id):
    """Mark 'In Progress' as AI trigger and route finished runs to 'Code Review'."""
    execute(
        "UPDATE board_columns SET ai_trigger = TRUE WHERE board_id = %s AND LOWER(name) = 'in progress';",
        (board_id,),
    )
    execute(
        """UPDATE board_columns bc SET ai_done_column_id = cr.id
             FROM board_columns cr
            WHERE bc.board_id = %s AND LOWER(bc.name) = 'in progress'
              AND cr.board_id = bc.board_id AND LOWER(cr.name) = 'code review'
              AND bc.ai_done_column_id IS NULL;""",
        (board_id,),
    )


# ----------------------------------------------------------------------------
# GitHub repos
# ----------------------------------------------------------------------------
def _public_repo(r):
    return {
        "id": r["id"],
        "full_name": f"{r['owner']}/{r['name']}",
        "owner": r["owner"],
        "name": r["name"],
        "default_branch": r["default_branch"],
        "test_command": r.get("test_command"),
        "has_token": bool(r.get("token_encrypted")),
        "account_id": r.get("account_id"),
        "created_at": r["created_at"],
    }


def list_repos(user):
    ws = _workspace(user)
    rows = query("SELECT * FROM github_repos WHERE workspace_id = %s ORDER BY id;", (ws["id"],))
    return {"repos": [_public_repo(r) for r in rows]}


def add_repo(user, body):
    ws = _workspace(user)
    full = str(body.get("full_name", "")).strip()
    full = re.sub(r"^https?://github\.com/", "", full).removesuffix(".git").strip("/")
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", full):
        raise ApiError(400, "Repo must be in owner/name format")
    owner, name = full.split("/", 1)
    token = str(body.get("token", "")).strip()
    default_branch = str(body.get("default_branch") or "main").strip()
    test_command = (str(body.get("test_command") or "").strip()) or None

    account_id = _workspace_account(body.get("account_id"), ws["id"])

    enc = encrypt_token(token) if token else None
    row = query(
        """INSERT INTO github_repos (workspace_id, owner, name, default_branch, token_encrypted, test_command, account_id)
           VALUES (%s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (workspace_id, owner, name) DO UPDATE
             SET default_branch = EXCLUDED.default_branch,
                 test_command = EXCLUDED.test_command,
                 token_encrypted = COALESCE(EXCLUDED.token_encrypted, github_repos.token_encrypted),
                 account_id = COALESCE(EXCLUDED.account_id, github_repos.account_id)
           RETURNING *;""",
        (ws["id"], owner, name, default_branch, enc, test_command, account_id),
        one=True,
        commit=True,
    )
    return {"repo": _public_repo(row)}


def _workspace_account(account_id, ws_id):
    """Validated github_accounts.id belonging to this workspace, or None."""
    if not account_id:
        return None
    from server import github_oauth

    try:
        account_id = int(account_id)
    except (TypeError, ValueError):
        raise ApiError(400, "Invalid account_id")
    if not github_oauth.account_in_workspace(account_id, ws_id):
        raise ApiError(400, "GitHub account not found in this workspace")
    return account_id


def link_repo_account(ws_id, full_name, account_id, default_branch=None):
    """Remember which GitHub account reaches a repo picked on a card (registers the repo if new)."""
    account_id = _workspace_account(account_id, ws_id)
    owner, _, name = (full_name or "").partition("/")
    if not (account_id and owner and name):
        return
    execute(
        """INSERT INTO github_repos (workspace_id, owner, name, default_branch, account_id)
           VALUES (%s, %s, %s, %s, %s)
           ON CONFLICT (workspace_id, owner, name) DO UPDATE SET account_id = EXCLUDED.account_id;""",
        (ws_id, owner, name, default_branch or "main", account_id),
    )


def delete_repo(user, repo_id):
    ws = _workspace(user)
    execute("DELETE FROM github_repos WHERE id = %s AND workspace_id = %s;", (repo_id, ws["id"]))
    return {"message": "Repo deleted"}


def _resolve_repo(task, ws_id):
    """Find github_repos row for a task. Falls back to the only repo in the workspace."""
    if task.get("github_repo"):
        owner, _, name = task["github_repo"].partition("/")
        row = query(
            "SELECT * FROM github_repos WHERE workspace_id = %s AND owner = %s AND name = %s;",
            (ws_id, owner, name),
            one=True,
        )
        if row or not (owner and name):
            return row
        # Repo picked straight from the GitHub account: register it on first use.
        from server import github_oauth

        if not github_oauth.workspace_has_account(ws_id):
            return None
        return query(
            """INSERT INTO github_repos (workspace_id, owner, name, default_branch)
               VALUES (%s, %s, %s, %s)
               ON CONFLICT (workspace_id, owner, name) DO UPDATE SET owner = EXCLUDED.owner
               RETURNING *;""",
            (ws_id, owner, name, task.get("github_base_branch") or "main"),
            one=True,
            commit=True,
        )
    rows = query("SELECT * FROM github_repos WHERE workspace_id = %s;", (ws_id,))
    if len(rows) == 1:
        r = rows[0]
        execute("UPDATE tasks SET github_repo = %s WHERE id = %s;", (f"{r['owner']}/{r['name']}", task["id"]))
        return r
    return None


def _source_repo(src, task, ws_id):
    """The github_repos row of one GitHub source of a card."""
    return _resolve_repo({"id": task["id"], "github_repo": src.get("github_repo"),
                          "github_base_branch": src.get("base_branch")}, ws_id)


def _repo_token(repo, created_by, ws_id):
    """The token that reaches a repo: its own, else the owning GitHub account's."""
    if not repo:
        return None
    if repo.get("token_encrypted"):
        return decrypt_token(repo["token_encrypted"])
    from server import github_oauth

    return github_oauth.account_token_for(created_by, ws_id, owner=repo["owner"], account_id=repo.get("account_id"))


def _task_sources(task):
    from server.sources import list_sources

    return list_sources(task["id"], task)


# ----------------------------------------------------------------------------
# Column settings
# ----------------------------------------------------------------------------
def update_column_ai(user, column_id, body):
    ws = _workspace(user)
    col = query(
        """SELECT bc.id, bc.board_id FROM board_columns bc
           JOIN boards b ON b.id = bc.board_id
           WHERE bc.id = %s AND b.workspace_id = %s;""",
        (column_id, ws["id"]),
        one=True,
    )
    if not col:
        raise ApiError(404, "Column not found")
    if "ai_trigger" in body:
        execute("UPDATE board_columns SET ai_trigger = %s WHERE id = %s;", (bool(body["ai_trigger"]), column_id))
    if "ai_done_column_id" in body:
        done = body["ai_done_column_id"] or None
        execute("UPDATE board_columns SET ai_done_column_id = %s WHERE id = %s;", (done, column_id))
    _broadcast(col["board_id"], "TASK_UPDATED", {"column_id": column_id})
    return {"message": "Columns updated"}


# ----------------------------------------------------------------------------
# Enqueue
# ----------------------------------------------------------------------------
def _collect_instruction(task_id):
    """New USER comments since the last run. If any start with '@ai', only those are used."""
    last = query(
        "SELECT last_comment_id FROM agent_runs WHERE task_id = %s AND last_comment_id IS NOT NULL ORDER BY id DESC LIMIT 1;",
        (task_id,),
        one=True,
    )
    since = last["last_comment_id"] if last else 0
    rows = query(
        """SELECT id, content FROM comments
           WHERE task_id = %s AND author_type = 'USER' AND id > %s
           ORDER BY id ASC;""",
        (task_id, since),
    )
    if not rows:
        return "", since
    tagged = [r for r in rows if r["content"].lstrip().lower().startswith("@ai")]
    use = tagged or rows
    text = "\n\n".join(re.sub(r"^\s*@ai\b[:\s]*", "", _ai_text(r["content"]), flags=re.I).strip() for r in use)
    return text, rows[-1]["id"]


def enqueue_agent_run(user, task_id, raise_errors=True, instruction_override=None, resumed_from=None, kind=None):
    ws = _workspace(user)
    task = query("SELECT * FROM tasks WHERE id = %s AND workspace_id = %s;", (task_id, ws["id"]), one=True)
    if not task:
        raise ApiError(404, "Task not found")

    def fail(status, msg):
        if raise_errors:
            raise ApiError(status, msg)
        return None

    if kind is None:
        # Answering a planner's question continues the plan, not a code run.
        prev = query("SELECT kind FROM agent_runs WHERE id = %s;", (resumed_from,), one=True) if resumed_from else None
        kind = prev["kind"] if prev else "code"
    from server import github_oauth

    has_account = github_oauth.workspace_has_account(ws["id"])
    if kind == "plan":
        # The planner may create the repo itself, with the GitHub account's token.
        repo = _resolve_repo(task, ws["id"]) if task.get("github_repo") else None
        if not has_account and not (repo and repo.get("token_encrypted")):
            return fail(400, "AI planning needs Login with GitHub (to create a new repo)")
    elif task.get("local_path"):
        # A folder on one worker instead of GitHub: no repo, no token, no PR.
        if not task.get("ai_node"):
            return fail(400, "Pick the worker that has this folder")
        repo = None
    else:
        repo = _resolve_repo(task, ws["id"])
        if not repo:
            return fail(400, "Pick a repository or a folder on a worker first")
        if not repo.get("token_encrypted") and not has_account:
            return fail(400, f"Repo {repo['owner']}/{repo['name']} has no GitHub token (add a token or use Login with GitHub)")

    if kind == "code":
        srcs = _task_sources(task)
        if len(srcs) > 1:
            # Every repository and folder of the card must be reachable.
            for src in srcs:
                if src["kind"] == "FOLDER":
                    if not task.get("ai_node"):
                        return fail(400, "Pick the worker that has the folders")
                    continue
                r = _source_repo(src, task, ws["id"])
                if not r:
                    return fail(400, f"Repository {src.get('github_repo')} is not reachable: connect its GitHub account")
                if not r.get("token_encrypted") and not has_account:
                    return fail(400, f"Repo {r['owner']}/{r['name']} has no GitHub token (add a token or use Login with GitHub)")
                repo = repo or r

    instruction, last_comment_id = _collect_instruction(task_id)
    if instruction_override is not None:
        instruction = instruction_override

    with transaction() as cur:
        # Lock task row so two quick moves can't create two runs
        cur.execute("SELECT id FROM tasks WHERE id = %s FOR UPDATE;", (task_id,))
        cur.execute(
            "SELECT id FROM agent_runs WHERE task_id = %s AND status IN %s LIMIT 1;",
            (task_id, ACTIVE_STATUSES),
        )
        if cur.fetchone():
            return fail(409, "AI is already working on this task")
        cur.execute(
            """INSERT INTO agent_runs (task_id, workspace_id, repo_id, status, instruction,
                                       last_comment_id, created_by, provider, model, resumed_from, kind)
               VALUES (%s, %s, %s, 'QUEUED', %s, %s, %s, 'pending', 'pending', %s, %s)
               RETURNING id;""",
            (task_id, ws["id"], repo["id"] if repo else None, instruction, last_comment_id, user["id"],
             resumed_from, kind),
        )
        run_id = cur.fetchone()["id"]
        # A question left unanswered is replaced by this run (answered or re-triggered).
        cur.execute(
            "UPDATE agent_runs SET status = %s WHERE task_id = %s AND status = 'WAITING_USER' AND id <> %s;",
            ("ANSWERED" if resumed_from else "SUPERSEDED", task_id, run_id),
        )
        cur.execute(
            "UPDATE tasks SET ai_status = 'QUEUED', ai_agent_id = %s, updated_at = NOW() WHERE id = %s;",
            (str(run_id), task_id),
        )
        cur.execute(
            """INSERT INTO activity_logs (task_id, user_id, action, details)
               VALUES (%s, %s, 'AI_QUEUED', %s::jsonb);""",
            (task_id, user["id"], json.dumps({"run_id": run_id})),
        )

    _broadcast(task["board_id"], "AI_STATUS", {"task_id": task_id, "ai_status": "QUEUED", "run_id": run_id})
    return {"run_id": run_id, "status": "QUEUED", "kind": kind}


def maybe_trigger_on_move(user, task_id, from_column_id, to_column_id):
    """Called by move_task(). Silently ignores cards that are not AI-ready."""
    if str(from_column_id) == str(to_column_id):
        return None
    col = query("SELECT ai_trigger FROM board_columns WHERE id = %s;", (to_column_id,), one=True)
    if not col or not col["ai_trigger"]:
        return None
    try:
        return enqueue_agent_run(user, task_id, raise_errors=False)
    except Exception as e:  # never break the move itself
        print(f"[agent] enqueue failed for task {task_id}: {e}")
        return None


# ----------------------------------------------------------------------------
# Reads for UI
# ----------------------------------------------------------------------------
def list_task_runs(user, task_id):
    ws = _workspace(user)
    runs = query(
        """SELECT id, status, provider, model, worker_id, branch_name, pr_number, pr_url,
                  instruction, summary, error_message, attempt, question, not_before, resumed_from,
                  kind, merged, deploy_url, deploy_status,
                  started_at, claimed_at, finished_at
           FROM agent_runs WHERE task_id = %s AND workspace_id = %s
           ORDER BY id DESC LIMIT 10;""",
        (task_id, ws["id"]),
    )
    if runs:
        runs[0]["logs"] = query(
            """SELECT id, level, message, created_at FROM (
                   SELECT * FROM agent_logs WHERE agent_run_id = %s ORDER BY id DESC LIMIT 300
               ) l ORDER BY id ASC;""",
            (runs[0]["id"],),
        )
    return {"runs": runs}


def _clip(v, n):
    return str(v or "")[:n]


def report_inventory(user, body):
    """Fleet reports its servers and the models the account can use (every ~30 s)."""
    ws = _workspace(user)
    nodes = []
    for n in (body.get("nodes") or [])[:50]:
        if not isinstance(n, dict) or not n.get("name"):
            continue
        nodes.append({
            "name": _clip(n.get("name"), 100),
            "online": bool(n.get("online")),
            "working": bool(n.get("working")),
            "task_key": _clip(n.get("task_key"), 50),
            "os": _clip(n.get("os"), 30),
            "arch": _clip(n.get("arch"), 30),
            "cpus": int(n.get("cpus") or 0),
            "folders_root": _clip(n.get("folders_root"), 512),
        })
    models = []
    for m in (body.get("models") or [])[:300]:
        if isinstance(m, dict) and m.get("id"):
            models.append({"id": _clip(m.get("id"), 200), "label": _clip(m.get("label") or m.get("id"), 200)})
    execute(
        """INSERT INTO agent_inventory (workspace_id, nodes, models, updated_at)
           VALUES (%s, %s::jsonb, %s::jsonb, NOW())
           ON CONFLICT (workspace_id) DO UPDATE
             SET nodes = EXCLUDED.nodes, models = EXCLUDED.models, updated_at = NOW();""",
        (ws["id"], json.dumps(nodes), json.dumps(models)),
    )
    return {"ok": True}


def get_inventory(user):
    """Workers and models for the card's AI tab: Fleet servers plus standalone workers."""
    ws = _workspace(user)
    row = query(
        """SELECT nodes, models, (updated_at > NOW() - INTERVAL '2 minutes') AS fresh
           FROM agent_inventory WHERE workspace_id = %s;""",
        (ws["id"],),
        one=True,
    )
    nodes, models = [], []
    if row:
        models = row["models"] or []
        for n in row["nodes"] or []:
            if not row["fresh"]:  # Fleet stopped reporting: nothing is known to be online
                n = {**n, "online": False, "working": False, "task_key": ""}
            nodes.append({**n, "kind": "fleet"})
    # worker/worker.py instances (not Fleet itself, whose servers are listed above)
    for w in query(
        """SELECT name, hostname, providers, status, (last_seen_at > NOW() - INTERVAL '2 minutes') AS online
           FROM agent_workers WHERE workspace_id = %s AND name <> 'fleet' ORDER BY name;""",
        (ws["id"],),
    ):
        nodes.append({"name": w["name"], "online": bool(w["online"]), "working": w["status"] == "RUNNING",
                      "task_key": "", "kind": "worker"})
        for prov in w.get("providers") or []:
            if isinstance(prov, str) and not any(m["id"] == prov for m in models):
                models.append({"id": prov, "label": prov})
    return {"nodes": nodes, "models": models}


def list_workers(user):
    ws = _workspace(user)
    rows = query(
        """SELECT name, hostname, providers, status, current_run_id, last_seen_at,
                  (last_seen_at > NOW() - INTERVAL '2 minutes') AS online
           FROM agent_workers WHERE workspace_id = %s ORDER BY last_seen_at DESC;""",
        (ws["id"],),
    )
    return {"workers": rows}


# ----------------------------------------------------------------------------
# Worker protocol
# ----------------------------------------------------------------------------
def _upsert_worker(ws_id, body, status, run_id=None):
    name = str(body.get("worker") or "worker")[:100]
    execute(
        """INSERT INTO agent_workers (workspace_id, name, hostname, providers, status, current_run_id, last_seen_at)
           VALUES (%s, %s, %s, %s::jsonb, %s, %s, NOW())
           ON CONFLICT (workspace_id, name) DO UPDATE
             SET hostname = EXCLUDED.hostname, providers = EXCLUDED.providers,
                 status = EXCLUDED.status, current_run_id = EXCLUDED.current_run_id,
                 last_seen_at = NOW();""",
        (ws_id, name, str(body.get("hostname") or "")[:255], json.dumps(body.get("providers") or []), status, run_id),
    )
    return name


def _reap_stale(ws_id):
    """Requeue runs whose worker stopped sending heartbeats; fail after MAX_ATTEMPTS."""
    stale = query(
        f"""UPDATE agent_runs SET
                status = CASE WHEN attempt >= %s THEN 'FAILED' ELSE 'QUEUED' END,
                error_message = CASE WHEN attempt >= %s THEN 'Worker stopped responding' ELSE error_message END,
                finished_at = CASE WHEN attempt >= %s THEN NOW() ELSE NULL END,
                worker_id = NULL
            WHERE workspace_id = %s AND status = 'RUNNING'
              AND heartbeat_at < NOW() - INTERVAL '{STALE_MINUTES} minutes'
            RETURNING id, task_id, status, kind, source_id;""",
        (MAX_ATTEMPTS, MAX_ATTEMPTS, MAX_ATTEMPTS, ws_id),
        commit=True,
    ) or []
    for r in stale:
        if r.get("kind") == "preview":  # the card's AI status is not the preview's
            st = "FAILED" if r["status"] == "FAILED" else "QUEUED"
            if r.get("source_id"):
                execute("UPDATE task_sources SET preview_status = %s WHERE id = %s;", (st, r["source_id"]))
                _sync_card_preview(r["task_id"])
            else:
                execute("UPDATE tasks SET preview_status = %s WHERE id = %s;", (st, r["task_id"]))
            continue
        t = query("SELECT board_id FROM tasks WHERE id = %s;", (r["task_id"],), one=True)
        if t:
            _set_task_ai_status(r["task_id"], t["board_id"], r["status"])


def claim_run(user, body):
    ws = _workspace(user)
    _reap_stale(ws["id"])
    worker = _upsert_worker(ws["id"], body, "IDLE")
    # Older workers (worker/worker.py) only know code runs; Fleet sends kinds=["code","plan"].
    kinds = [str(k) for k in (body.get("kinds") or ["code"]) if str(k) in ("code", "plan", "preview")] or ["code"]

    run = query(
        """UPDATE agent_runs SET status = 'RUNNING', worker_id = %s, claimed_at = NOW(),
                  heartbeat_at = NOW(), attempt = attempt + 1
           WHERE id = (
               SELECT id FROM agent_runs
               WHERE status = 'QUEUED' AND workspace_id = %s
                 AND (not_before IS NULL OR not_before <= NOW())
                 AND kind = ANY(%s)
               ORDER BY started_at ASC, id ASC
               FOR UPDATE SKIP LOCKED
               LIMIT 1
           )
           RETURNING *;""",
        (worker, ws["id"], kinds),
        one=True,
        commit=True,
    )
    if not run:
        return {"run": None}

    _upsert_worker(ws["id"], body, "RUNNING", run["id"])
    task = query("SELECT * FROM tasks WHERE id = %s;", (run["task_id"],), one=True)
    source_dir = ""
    if task and run.get("source_id"):
        # A preview of one source of a card with several: that source is the "repo".
        from server.sources import list_sources

        src = next((x for x in list_sources(task["id"]) if x["id"] == run["source_id"]), None)
        if src:
            folder = src["kind"] == "FOLDER"
            task = {**task, "local_path": src.get("local_path") if folder else None,
                    "github_repo": None if folder else src.get("github_repo"),
                    "github_base_branch": src.get("base_branch"), "github_target_branch": src.get("target_branch"),
                    "github_branch": None if folder else src.get("branch")}
            source_dir = src["dir"]
    repo = query("SELECT * FROM github_repos WHERE id = %s;", (run["repo_id"],), one=True)
    token = None
    if repo:
        token = _repo_token(repo, run.get("created_by"), ws["id"])
    elif run.get("kind") == "plan":
        from server import github_oauth

        token = github_oauth.account_token_for(run.get("created_by"), ws["id"])
    local = bool(task and not repo and run.get("kind") != "plan" and task.get("local_path"))
    if not task or (not local and ((not repo and run.get("kind") != "plan") or not token)):
        reason = "No GitHub token (neither on the repo nor a GitHub account)" if task and (repo or run.get("kind") == "plan") else "Task or repo is gone"
        execute(
            "UPDATE agent_runs SET status = 'FAILED', error_message = %s, finished_at = NOW() WHERE id = %s;",
            (reason, run["id"]),
        )
        if task:
            _set_task_ai_status(task["id"], task["board_id"], "FAILED")
        _upsert_worker(ws["id"], body, "IDLE")
        return {"run": None}

    subtasks = query(
        "SELECT title, is_completed FROM subtasks WHERE task_id = %s ORDER BY position;", (task["id"],)
    )
    history = query(
        """SELECT author_type, content FROM comments WHERE task_id = %s ORDER BY id DESC LIMIT 10;""",
        (task["id"],),
    )
    kind = run.get("kind") or "code"
    if kind == "preview":
        # The card's work branch (or its base); the AI status is left alone.
        branch = task.get("github_branch") or task.get("github_base_branch") or (repo["default_branch"] if repo else "")
        stopping = (run.get("instruction") or "") == "stop"
        if run.get("source_id"):
            execute("UPDATE task_sources SET preview_status = %s WHERE id = %s;", ("STOPPING" if stopping else "STARTING", run["source_id"]))
            _sync_card_preview(task["id"])
        else:
            execute("UPDATE tasks SET preview_status = %s WHERE id = %s;", ("STOPPING" if stopping else "STARTING", task["id"]))
        _broadcast(task["board_id"], "TASK_UPDATED", {"task_id": task["id"]})
    elif kind == "plan":
        branch = ""
        _set_task_ai_status(task["id"], task["board_id"], "RUNNING")
    elif task.get("local_path") and not repo:
        # A folder on the worker: the AI commits there, on whatever branch it has.
        branch = ""
        _set_task_ai_status(task["id"], task["board_id"], "RUNNING", ", github_branch = NULL, github_pr_url = NULL, github_pr_number = NULL")
    else:
        branch = task.get("github_branch") or f"ai/{task['task_key']}-{_slug(task['title'])}"
        execute("UPDATE agent_runs SET branch_name = %s WHERE id = %s;", (branch, run["id"]))
        _set_task_ai_status(task["id"], task["board_id"], "RUNNING", ", github_branch = %s", (branch,))

    sources_payload = []
    srcs = _task_sources(task) if kind == "code" else []
    if len(srcs) > 1:
        # Several repositories and folders: each with its own branch and token.
        default_branch = f"ai/{task['task_key']}-{_slug(task['title'])}"
        for src in srcs:
            if src["kind"] == "FOLDER":
                sources_payload.append({"id": src["id"], "kind": "folder", "dir": src["dir"], "local_path": src["local_path"]})
                continue
            r = _source_repo(src, task, ws["id"])
            tok = _repo_token(r, run.get("created_by"), ws["id"])
            if not r or not tok:
                reason = f"No GitHub token for {src.get('github_repo')} (neither on the repo nor a GitHub account)"
                execute("UPDATE agent_runs SET status = 'FAILED', error_message = %s, finished_at = NOW() WHERE id = %s;",
                        (reason, run["id"]))
                _set_task_ai_status(task["id"], task["board_id"], "FAILED")
                _add_ai_comment(task["id"], f"🤖 {reason}.")
                _upsert_worker(ws["id"], body, "IDLE")
                return {"run": None}
            b = src.get("branch") or default_branch
            execute("UPDATE task_sources SET branch = %s WHERE id = %s;", (b, src["id"]))
            sources_payload.append({
                "id": src["id"], "kind": "github", "dir": src["dir"], "owner": r["owner"], "name": r["name"],
                "default_branch": src.get("base_branch") or r.get("default_branch") or "main",
                "target_branch": src.get("target_branch") or "", "branch": b, "token": tok,
                "test_command": r.get("test_command"),
            })

    return {
        "run": {
            "sources": sources_payload,
            "source_dir": source_dir,
            "id": run["id"],
            "kind": kind,
            "attempt": run["attempt"],
            "instruction": run["instruction"] or "",
            "branch": branch,
            "model": task.get("ai_model") or "",
            "task": {
                "id": task["id"],
                "key": task["task_key"],
                "title": task["title"],
                "description": task["description"] or "",
                "acceptance_criteria": task["acceptance_criteria"] or "",
                "subtasks": subtasks,
                "recent_comments": [{**h, "content": _ai_text(h["content"])} for h in reversed(history)],
                "pr_number": task.get("github_pr_number"),
                "fleet_meta": task.get("fleet_meta") or {},
                "ai_node": task.get("ai_node") or "",
            },
            "repo": {
                "owner": repo["owner"] if repo else "",
                "name": repo["name"] if repo else "",
                "default_branch": task.get("github_base_branch") or (repo["default_branch"] if repo else "main"),
                "test_command": repo.get("test_command") if repo else None,
                "token": token,
                "target_branch": task.get("github_target_branch") or "",
                "local_path": (task.get("local_path") or "") if local else "",
            },
        }
    }


def _owned_run(user, run_id, body):
    ws = _workspace(user)
    run = query(
        """SELECT r.*, t.board_id FROM agent_runs r JOIN tasks t ON t.id = r.task_id
           WHERE r.id = %s AND r.workspace_id = %s;""",
        (run_id, ws["id"]),
        one=True,
    )
    if not run:
        raise ApiError(404, "Run not found")
    worker = str(body.get("worker") or "")
    if run["status"] != "RUNNING" or (worker and run["worker_id"] != worker):
        # Run was reaped and given to another worker: tell this worker to stop.
        raise ApiError(409, "This run no longer belongs to this worker")
    return ws, run


def append_logs(user, run_id, body):
    _, run = _owned_run(user, run_id, body)
    lines = body.get("lines") or []
    if isinstance(lines, str):
        lines = [lines]
    lines = [str(l)[:4000] for l in lines][:200]
    level = str(body.get("level") or "INFO")[:20]
    if lines:
        with transaction() as cur:
            for l in lines:
                cur.execute(
                    "INSERT INTO agent_logs (agent_run_id, level, message) VALUES (%s, %s, %s);",
                    (run_id, level, l),
                )
            cur.execute("UPDATE agent_runs SET heartbeat_at = NOW() WHERE id = %s;", (run_id,))
        _broadcast(run["board_id"], "AGENT_LOG", {
            "task_id": run["task_id"], "run_id": run_id, "level": level, "lines": lines[-50:],
        })
    return {"ok": True}


def heartbeat(user, run_id, body):
    ws, run = _owned_run(user, run_id, body)
    execute("UPDATE agent_runs SET heartbeat_at = NOW() WHERE id = %s;", (run_id,))
    _upsert_worker(ws["id"], body, "RUNNING", run_id)
    return {"ok": True}


def complete_run(user, run_id, body):
    ws, run = _owned_run(user, run_id, body)
    if run.get("kind") == "preview":
        return _complete_preview(ws, run, body)
    provider = str(body.get("provider") or "unknown")[:50]
    model = str(body.get("model") or "unknown")[:100]
    summary = str(body.get("summary") or "")[:20000]
    changed = bool(body.get("changed", True))
    pr_url = body.get("pr_url")
    pr_number = body.get("pr_number")
    branch = body.get("branch") or run["branch_name"]

    merged = bool(body.get("merged")) and changed
    deploy_url = (str(body.get("deploy_url") or "").strip()[:512]) or None
    deploy_status = (str(body.get("deploy_status") or "").strip()[:30]) or None  # ok | failed | skipped

    final_status = ("MERGED" if merged else "SUCCEEDED") if changed else "NO_CHANGES"
    execute(
        """UPDATE agent_runs SET status = %s, provider = %s, model = %s, summary = %s,
                  pr_url = %s, pr_number = %s, branch_name = %s, merged = %s,
                  deploy_url = %s, deploy_status = %s, finished_at = NOW()
           WHERE id = %s;""",
        (final_status, provider, model, summary, pr_url, pr_number, branch, merged,
         deploy_url, deploy_status, run_id),
    )
    _upsert_worker(ws["id"], body, "IDLE")
    if body.get("node"):
        # Remember the server that wrote the code: previews run there.
        execute(
            """UPDATE tasks SET fleet_meta = COALESCE(fleet_meta, '{}'::jsonb) || jsonb_build_object('node', %s::text)
               WHERE id = %s;""",
            (str(body["node"])[:100], run["task_id"]),
        )

    done_sources = body.get("sources") if isinstance(body.get("sources"), list) else []
    if merged:
        _finish_merged(user, run, model, body, summary, pr_url, pr_number, deploy_url, deploy_status)
    elif changed:
        local_path = str(body.get("local_path") or "").strip()
        if done_sources:
            lines = _record_sources(run["task_id"], done_sources)
            any_pr = any(d.get("pr_url") for d in done_sources)
            if any_pr:
                _set_task_ai_status(run["task_id"], run["board_id"], "PR_CREATED",
                                    ", github_branch = %s, github_pr_url = %s, github_pr_number = %s",
                                    (branch or None, pr_url, pr_number))
            else:
                _set_task_ai_status(run["task_id"], run["board_id"], "COMMITTED")
        elif local_path:
            _set_task_ai_status(run["task_id"], run["board_id"], "COMMITTED",
                                ", github_branch = NULL, github_pr_url = NULL, github_pr_number = NULL")
        else:
            _set_task_ai_status(
                run["task_id"], run["board_id"], "PR_CREATED",
                ", github_branch = %s, github_pr_url = %s, github_pr_number = %s",
                (branch, pr_url, pr_number),
            )
        node = str(body.get("node") or body.get("worker") or "worker")[:100]
        msg = f"🤖 Done ({model} on {node}).\n"
        if done_sources:
            msg += "\n".join(lines) + "\n"
        else:
            if pr_url:
                msg += f"Pull Request: {pr_url}\n"
            if local_path:
                msg += f"Changes committed in {local_path} on {node}.\n"
            elif branch:
                msg += f"Branch: {branch}\n"
        if summary:
            msg += f"\n{summary[-3000:]}"
        _add_ai_comment(run["task_id"], msg)

        col = query(
            """SELECT bc.ai_done_column_id FROM tasks t JOIN board_columns bc ON bc.id = t.column_id
               WHERE t.id = %s;""",
            (run["task_id"],),
            one=True,
        )
        if col and col["ai_done_column_id"]:
            from server.kanban_api import move_task

            move_task(user, {"task_id": run["task_id"], "column_id": col["ai_done_column_id"], "position": 0})
    else:
        _set_task_ai_status(run["task_id"], run["board_id"], "NO_CHANGES")
        _add_ai_comment(
            run["task_id"],
            f"🤖 {model} made no code changes. Try a more specific instruction "
            f"(file names + expected behaviour), then move the card to In Progress again.\n\n{summary[-2000:]}",
        )
    _broadcast(run["board_id"], "TASK_UPDATED", {"task_id": run["task_id"]})
    return {"ok": True, "status": final_status}


def _record_sources(task_id, done):
    """Store what a multi-source run did in each source; lines for the comment."""
    from server.sources import list_sources

    by_id = {str(x["id"]): x for x in list_sources(task_id)}
    lines = []
    for d in done:
        src = by_id.get(str(d.get("id")))
        if not src:
            continue
        label = src.get("github_repo") or src.get("local_path")
        if not d.get("changed"):
            lines.append(f"- {label}: no changes")
        elif d.get("pr_url"):
            execute("UPDATE task_sources SET branch = COALESCE(%s, branch), pr_url = %s, pr_number = %s WHERE id = %s;",
                    (d.get("branch") or None, str(d["pr_url"])[:512], d.get("pr_number"), src["id"]))
            lines.append(f"- {label}: {d['pr_url']}")
        elif d.get("local_path") or src["kind"] == "FOLDER":
            execute("UPDATE task_sources SET committed_at = NOW() WHERE id = %s;", (src["id"],))
            lines.append(f"- {label}: committed in the folder")
        else:
            lines.append(f"- {label}: {d.get('error') or 'changed'}")
    return lines


def _complete_preview(ws, run, body):
    """A preview started (deploy_status ok + url), failed, or was stopped."""
    status = str(body.get("deploy_status") or "")
    url = (str(body.get("deploy_url") or "").strip()[:512]) or None
    detail = str(body.get("summary") or "")[:4000]
    node = str(body.get("node") or body.get("worker") or "worker")[:100]
    final = "SUCCEEDED" if status in ("ok", "stopped") else "FAILED"
    execute(
        """UPDATE agent_runs SET status = %s, summary = %s, deploy_url = %s, deploy_status = %s,
                  error_message = %s, finished_at = NOW() WHERE id = %s;""",
        (final, detail, url, status or None, None if final == "SUCCEEDED" else (detail or "Preview failed"), run["id"]),
    )
    _upsert_worker(ws["id"], body, "IDLE")
    if run.get("source_id"):
        return _complete_source_preview(run, status, url, detail, node, final)
    if status == "stopped":
        execute("UPDATE tasks SET preview_status = NULL, preview_url = NULL WHERE id = %s;", (run["task_id"],))
        _add_ai_comment(run["task_id"], f"Preview stopped on {node}.")
    elif status == "ok":
        execute("UPDATE tasks SET preview_status = 'LIVE', preview_url = %s WHERE id = %s;", (url, run["task_id"]))
        _add_ai_comment(run["task_id"], f"Preview running on {node}: {url or '(no port in .fleet/deploy.json)'}")
    else:
        execute("UPDATE tasks SET preview_status = 'FAILED' WHERE id = %s;", (run["task_id"],))
        _add_ai_comment(run["task_id"], f"Preview failed on {node}.\n\n{detail[-2000:]}")
    _broadcast(run["board_id"], "TASK_UPDATED", {"task_id": run["task_id"]})
    return {"ok": True, "status": final}


def _complete_source_preview(run, status, url, detail, node, final):
    """One source's preview of a card with several; the card shows the first link."""
    src = query("SELECT github_repo, local_path FROM task_sources WHERE id = %s;", (run["source_id"],), one=True) or {}
    label = src.get("github_repo") or src.get("local_path") or "source"
    if status == "stopped":
        execute("UPDATE task_sources SET preview_status = NULL, preview_url = NULL WHERE id = %s;", (run["source_id"],))
        _add_ai_comment(run["task_id"], f"Preview of {label} stopped on {node}.")
    elif status == "ok":
        execute("UPDATE task_sources SET preview_status = 'LIVE', preview_url = %s WHERE id = %s;", (url, run["source_id"]))
        _add_ai_comment(run["task_id"], f"Preview of {label} running on {node}: {url or '(no port in .fleet/deploy.json)'}")
    else:
        execute("UPDATE task_sources SET preview_status = 'FAILED' WHERE id = %s;", (run["source_id"],))
        _add_ai_comment(run["task_id"], f"Preview of {label} failed on {node}.\n\n{detail[-2000:]}")
    _sync_card_preview(run["task_id"])
    _broadcast(run["board_id"], "TASK_UPDATED", {"task_id": run["task_id"]})
    return {"ok": True, "status": final}


def _sync_card_preview(task_id):
    """The card's preview badge sums up its sources: live if any runs."""
    rows = query("SELECT preview_status, preview_url FROM task_sources WHERE task_id = %s ORDER BY position, id;", (task_id,)) or []
    states = [r["preview_status"] for r in rows if r["preview_status"]]
    live = next((r for r in rows if r["preview_status"] == "LIVE"), None)
    if live:
        st, url = "LIVE", live["preview_url"]
    elif any(x in ("QUEUED", "STARTING", "STOPPING") for x in states):
        st, url = next(x for x in states if x in ("QUEUED", "STARTING", "STOPPING")), None
    elif states:
        st, url = "FAILED", None
    else:
        st, url = None, None
    execute("UPDATE tasks SET preview_status = %s, preview_url = %s WHERE id = %s;", (st, url, task_id))


def enqueue_preview_run(user, task_id, stop=False):
    """'Deploy preview' / 'Stop' on a card: Fleet runs it on the card's server."""
    ws = _workspace(user)
    task = query("SELECT * FROM tasks WHERE id = %s AND workspace_id = %s;", (task_id, ws["id"]), one=True)
    if not task:
        raise ApiError(404, "Task not found")
    srcs = _task_sources(task)
    if len(srcs) > 1:
        return _enqueue_source_previews(user, ws, task, srcs, stop)
    repo = None
    if task.get("local_path"):
        if not task.get("ai_node"):
            raise ApiError(400, "Pick the worker that has this folder")
    else:
        repo = _resolve_repo(task, ws["id"]) if task.get("github_repo") else None
        if not repo:
            raise ApiError(400, "Pick a repository or a folder on a worker first")
        if not stop and not task.get("github_branch"):
            raise ApiError(400, "Build with AI first: the preview runs the card's branch")
    with transaction() as cur:
        cur.execute("SELECT id FROM tasks WHERE id = %s FOR UPDATE;", (task_id,))
        cur.execute(
            "SELECT id FROM agent_runs WHERE task_id = %s AND kind = 'preview' AND status IN %s LIMIT 1;",
            (task_id, ACTIVE_STATUSES),
        )
        if cur.fetchone():
            raise ApiError(409, "A preview is already starting or stopping")
        cur.execute(
            """INSERT INTO agent_runs (task_id, workspace_id, repo_id, status, instruction, created_by,
                                       provider, model, kind)
               VALUES (%s, %s, %s, 'QUEUED', %s, %s, 'fleet', 'preview', 'preview') RETURNING id;""",
            (task_id, ws["id"], repo["id"] if repo else None, "stop" if stop else "", user["id"]),
        )
        run_id = cur.fetchone()["id"]
        cur.execute("UPDATE tasks SET preview_status = 'QUEUED', updated_at = NOW() WHERE id = %s;", (task_id,))
    _broadcast(task["board_id"], "TASK_UPDATED", {"task_id": task_id})
    return {"ok": True, "run_id": run_id}


def _enqueue_source_previews(user, ws, task, srcs, stop):
    """Deploy (or stop) a preview of every source that can run: each folder,
    and each repository the AI has built a branch in."""
    task_id = task["id"]
    picked, skipped = [], []
    for src in srcs:
        label = src.get("github_repo") or src.get("local_path")
        if stop:
            if src.get("preview_status") in ("LIVE", "FAILED"):
                picked.append((src, None))
            continue
        if src["kind"] == "FOLDER":
            if not task.get("ai_node"):
                raise ApiError(400, "Pick the worker that has the folders")
            picked.append((src, None))
            continue
        if not src.get("branch"):
            skipped.append(label)
            continue
        repo = _source_repo(src, task, ws["id"])
        if not repo:
            skipped.append(label)
            continue
        picked.append((src, repo))
    if not picked:
        raise ApiError(400, "No preview is running" if stop else "Build with AI first: a preview runs the branch the AI made")
    with transaction() as cur:
        cur.execute("SELECT id FROM tasks WHERE id = %s FOR UPDATE;", (task_id,))
        cur.execute(
            "SELECT source_id FROM agent_runs WHERE task_id = %s AND kind = 'preview' AND status IN %s;",
            (task_id, ACTIVE_STATUSES),
        )
        busy = {r["source_id"] for r in cur.fetchall()}
        run_ids = []
        for src, repo in picked:
            if src["id"] in busy:
                continue
            cur.execute(
                """INSERT INTO agent_runs (task_id, workspace_id, repo_id, status, instruction, created_by,
                                           provider, model, kind, source_id)
                   VALUES (%s, %s, %s, 'QUEUED', %s, %s, 'fleet', 'preview', 'preview', %s) RETURNING id;""",
                (task_id, ws["id"], repo["id"] if repo else None, "stop" if stop else "", user["id"], src["id"]),
            )
            run_ids.append(cur.fetchone()["id"])
            cur.execute("UPDATE task_sources SET preview_status = %s WHERE id = %s;",
                        ("STOPPING" if stop else "QUEUED", src["id"]))
        if not run_ids:
            raise ApiError(409, "Previews are already starting or stopping")
    _sync_card_preview(task_id)
    _broadcast(task["board_id"], "TASK_UPDATED", {"task_id": task_id})
    out = {"ok": True, "run_ids": run_ids}
    if skipped:
        out["skipped"] = skipped
    return out


def _finish_merged(user, run, model, body, summary, pr_url, pr_number, deploy_url, deploy_status):
    """PR merged by the worker (tests + AI review passed), maybe deployed."""
    deploy_failed = deploy_status == "failed"
    status = "DEPLOY_FAILED" if deploy_failed else ("DEPLOYED" if deploy_status == "ok" else "MERGED")
    # The branch is gone after the merge: a later run starts a fresh one.
    _set_task_ai_status(
        run["task_id"], run["board_id"], status,
        ", github_branch = NULL, github_pr_url = %s, github_pr_number = %s, deploy_url = COALESCE(%s, deploy_url)",
        (pr_url, pr_number, deploy_url),
    )
    lines = [f"PR merged automatically ({model} via {body.get('worker') or 'worker'}): tests passed and the AI review approved."]
    if pr_url:
        lines.append(f"Pull Request: {pr_url}")
    if deploy_status == "ok":
        lines.append(f"Deploy succeeded{': ' + deploy_url if deploy_url else ''}.")
    elif deploy_failed:
        lines.append("Deploy failed the health check and was rolled back to the previous version. The card stays in Code Review; "
                     "add a comment, then move it to In Progress to fix it.")
    if summary:
        lines.append("\n" + summary[-3000:])
    _add_ai_comment(run["task_id"], "\n".join(lines), run["board_id"])

    from server.kanban_api import move_task

    target = None
    if not deploy_failed:
        target = _column_by_category(run["board_id"], "done")
    if not target:
        col = query(
            """SELECT bc.ai_done_column_id FROM tasks t JOIN board_columns bc ON bc.id = t.column_id
               WHERE t.id = %s;""",
            (run["task_id"],),
            one=True,
        )
        target = col["ai_done_column_id"] if col else None
    if target:
        move_task(user, {"task_id": run["task_id"], "column_id": target, "position": 0})
    elif not deploy_failed:
        maybe_start_dependents(user, run["task_id"])


def fail_run(user, run_id, body):
    ws, run = _owned_run(user, run_id, body)
    error = str(body.get("error") or "Unknown error")[:8000]
    execute(
        "UPDATE agent_runs SET status = 'FAILED', error_message = %s, finished_at = NOW() WHERE id = %s;",
        (error, run_id),
    )
    _upsert_worker(ws["id"], body, "IDLE")
    if run.get("kind") == "preview":
        execute("UPDATE tasks SET preview_status = 'FAILED' WHERE id = %s;", (run["task_id"],))
        _add_ai_comment(run["task_id"], f"Preview failed: {error[-2000:]}")
        _broadcast(run["board_id"], "TASK_UPDATED", {"task_id": run["task_id"]})
        return {"ok": True}
    _set_task_ai_status(run["task_id"], run["board_id"], "FAILED")
    _add_ai_comment(run["task_id"], f"🤖 Failed: {error[-2000:]}")
    _broadcast(run["board_id"], "TASK_UPDATED", {"task_id": run["task_id"]})
    return {"ok": True}


# ----------------------------------------------------------------------------
# Human-in-the-loop: the AI asks, the user answers with a comment
# ----------------------------------------------------------------------------
def ask_run(user, run_id, body):
    """Worker stops to ask the user. Partial work is already pushed to the branch."""
    ws, run = _owned_run(user, run_id, body)
    question = str(body.get("question") or "").strip()[:4000]
    if not question:
        raise ApiError(400, "question is required")
    summary = str(body.get("summary") or "")[:20000]
    model = str(body.get("model") or "unknown")[:100]
    provider = str(body.get("provider") or "unknown")[:50]
    execute(
        """UPDATE agent_runs SET status = 'WAITING_USER', question = %s, summary = %s,
                  provider = %s, model = %s, finished_at = NOW()
           WHERE id = %s;""",
        (question, summary, provider, model, run_id),
    )
    _upsert_worker(ws["id"], body, "IDLE")
    _set_task_ai_status(run["task_id"], run["board_id"], "WAITING_USER")
    msg = f"AI needs an answer before it can continue:\n\n{question}\n\nReply with a comment on this card. AI continues on its own once you answer."
    if summary.strip():
        msg += f"\n\nProgress so far:\n{summary[-2000:]}"
    _add_ai_comment(run["task_id"], msg, run["board_id"])
    _broadcast(run["board_id"], "TASK_UPDATED", {"task_id": run["task_id"]})
    return {"ok": True, "status": "WAITING_USER"}


def comment_run(user, run_id, body):
    """Progress note from the worker, posted as an AI comment."""
    _, run = _owned_run(user, run_id, body)
    content = str(body.get("content") or "").strip()[:8000]
    if not content:
        raise ApiError(400, "content is required")
    cid = _add_ai_comment(run["task_id"], content, run["board_id"])
    return {"ok": True, "comment_id": cid}


def wait_quota_run(user, run_id, body):
    """Every model is rate-limited: requeue the run, claimable again after retry_after_seconds."""
    ws, run = _owned_run(user, run_id, body)
    try:
        secs = int(body.get("retry_after_seconds") or 300)
    except (TypeError, ValueError):
        secs = 300
    secs = max(60, min(secs, 86400))
    message = str(body.get("message") or "")[:2000]
    prev = query("SELECT ai_status FROM tasks WHERE id = %s;", (run["task_id"],), one=True)
    execute(
        """UPDATE agent_runs SET status = 'QUEUED', worker_id = NULL, heartbeat_at = NULL,
                  not_before = NOW() + make_interval(secs => %s),
                  attempt = GREATEST(attempt - 1, 0)
           WHERE id = %s;""",
        (secs, run_id),
    )
    _upsert_worker(ws["id"], body, "IDLE")
    _set_task_ai_status(run["task_id"], run["board_id"], "WAITING_QUOTA")
    if not prev or prev["ai_status"] != "WAITING_QUOTA":  # don't repeat the note every retry
        mins = max(1, round(secs / 60))
        note = f"All AI models are rate-limited or out of quota. The task is queued again and retries in about {mins} minutes."
        if message:
            note += f"\n\n{message}"
        _add_ai_comment(run["task_id"], note, run["board_id"])
    return {"ok": True, "status": "QUEUED", "retry_after_seconds": secs}


def maybe_resume_on_comment(user, task_id, comment_id):
    """A user comment on a card whose latest run is WAITING_USER answers the question."""
    run = query(
        """SELECT id, status, question, instruction FROM agent_runs
           WHERE task_id = %s ORDER BY id DESC LIMIT 1;""",
        (task_id,),
        one=True,
    )
    if not run or run["status"] != "WAITING_USER":
        return None
    answer = query("SELECT content FROM comments WHERE id = %s;", (comment_id,), one=True)
    text = re.sub(r"^\s*@ai\b[:\s]*", "", _ai_text((answer or {}).get("content")), flags=re.I).strip()
    parts = []
    if (run["instruction"] or "").strip():
        parts.append(run["instruction"].strip())
    parts.append(f"You asked earlier: {run['question']}\nUser answer: {text}\n"
                 "Continue the work on the existing branch using this answer.")
    return enqueue_agent_run(user, task_id, raise_errors=False,
                             instruction_override="\n\n".join(parts), resumed_from=run["id"])


# ----------------------------------------------------------------------------
# Worker tokens (scoped to the worker protocol)
# ----------------------------------------------------------------------------
def list_worker_tokens(user):
    ws = _workspace(user)
    rows = query(
        """SELECT id, name, token_prefix, created_at, last_used_at FROM worker_tokens
           WHERE workspace_id = %s AND revoked_at IS NULL ORDER BY id DESC;""",
        (ws["id"],),
    )
    return {"tokens": rows}


def create_worker_token(user, body):
    import secrets

    ws = _workspace(user)
    name = str(body.get("name") or "").strip()[:100] or "worker"
    token = "kwt_" + secrets.token_hex(24)
    row = query(
        """INSERT INTO worker_tokens (workspace_id, user_id, name, token_hash, token_prefix)
           VALUES (%s, %s, %s, %s, %s) RETURNING id, name, token_prefix, created_at;""",
        (ws["id"], user["id"], name, hashlib.sha256(token.encode("utf-8")).hexdigest(), token[:12]),
        one=True,
        commit=True,
    )
    return {**row, "token": token}  # plaintext shown once


def revoke_worker_token(user, token_id):
    ws = _workspace(user)
    row = query(
        """UPDATE worker_tokens SET revoked_at = NOW()
           WHERE id = %s AND workspace_id = %s AND revoked_at IS NULL RETURNING id;""",
        (token_id, ws["id"]),
        one=True,
        commit=True,
    )
    if not row:
        raise ApiError(404, "Worker token not found")
    return {"ok": True}


# ----------------------------------------------------------------------------
# Planner: a card becomes a project broken into child cards with dependencies
# ----------------------------------------------------------------------------
MAX_PLAN_TASKS = 30
DONE_AI_STATUSES = ("MERGED", "DEPLOYED")


def _column_by_category(board_id, category):
    row = query(
        "SELECT id FROM board_columns WHERE board_id = %s AND category = %s ORDER BY position ASC LIMIT 1;",
        (board_id, category),
        one=True,
    )
    return row["id"] if row else None


def _task_is_done(task_id):
    row = query(
        """SELECT t.ai_status, bc.category FROM tasks t JOIN board_columns bc ON bc.id = t.column_id
           WHERE t.id = %s;""",
        (task_id,),
        one=True,
    )
    return bool(row) and (row["category"] == "done" or row["ai_status"] in DONE_AI_STATUSES)


def enqueue_plan_run(user, task_id):
    """'Plan with AI' on a card."""
    return enqueue_agent_run(user, task_id, kind="plan")


def create_project(user, body):
    """Fleet (dashboard/CLI) starts a project: a new card that is planned right away."""
    from server.kanban_api import create_task

    ws = _workspace(user)
    title = str(body.get("title") or "").strip()[:255]
    if not title:
        raise ApiError(400, "title is required")
    board_id = body.get("board_id")
    board = query(
        """SELECT id FROM boards WHERE workspace_id = %s AND (%s::bigint IS NULL OR id = %s::bigint)
           ORDER BY id ASC LIMIT 1;""",
        (ws["id"], board_id, board_id),
        one=True,
    )
    if not board:
        raise ApiError(400, "Board not found")
    column_id = _column_by_category(board["id"], "to_do") or query(
        "SELECT id FROM board_columns WHERE board_id = %s ORDER BY position ASC LIMIT 1;", (board["id"],), one=True
    )["id"]
    created = create_task(user, {
        "column_id": column_id,
        "title": title,
        "description": str(body.get("description") or ""),
        "priority": body.get("priority") or "MEDIUM",
    })
    task_id = created.get("task_id") or created.get("id") or (created.get("task") or {}).get("id")
    repo = str(body.get("repo") or "").strip()
    if repo:
        execute("UPDATE tasks SET github_repo = %s WHERE id = %s;", (repo, task_id))
        from server.sources import legacy_to_source

        legacy_to_source(task_id)
    if body.get("kind") == "code":  # a single task (e.g. Fleet cron): code run on an existing repo
        if not repo:
            raise ApiError(400, "A code task needs a repo (owner/name)")
        run = enqueue_agent_run(user, task_id, kind="code")
    else:
        run = enqueue_plan_run(user, task_id)
    task = query("SELECT task_key FROM tasks WHERE id = %s;", (task_id,), one=True)
    return {"task_id": task_id, "task_key": task["task_key"], "board_id": board["id"], "run_id": run["run_id"]}


def _validate_plan(items):
    if not isinstance(items, list) or not items:
        raise ApiError(400, "tasks must contain at least one card")
    if len(items) > MAX_PLAN_TASKS:
        raise ApiError(400, f"At most {MAX_PLAN_TASKS} cards per plan")
    refs = {}
    for i, it in enumerate(items):
        if not isinstance(it, dict) or not str(it.get("title") or "").strip():
            raise ApiError(400, f"Card {i + 1} has no title")
        ref = str(it.get("ref") or i + 1)
        if ref in refs:
            raise ApiError(400, f"Duplicate ref: {ref}")
        refs[ref] = it
    deps = {}
    for ref, it in refs.items():
        d = [str(x) for x in (it.get("depends_on") or [])]
        for x in d:
            if x not in refs or x == ref:
                raise ApiError(400, f"Card {ref} depends on an unknown ref: {x}")
        deps[ref] = d
    # Reject cycles (Kahn's algorithm).
    indeg = {r: len(d) for r, d in deps.items()}
    ready = [r for r, n in indeg.items() if n == 0]
    seen = 0
    while ready:
        r = ready.pop()
        seen += 1
        for other, d in deps.items():
            if r in d:
                indeg[other] -= 1
                if indeg[other] == 0:
                    ready.append(other)
    if seen != len(deps):
        raise ApiError(400, "Card dependencies form a cycle")
    return refs, deps


def submit_plan(user, run_id, body):
    """Worker delivers a plan: register the repo, create child cards, start the ready ones."""
    from server.kanban_api import create_task

    ws, run = _owned_run(user, run_id, body)
    if run.get("kind") != "plan":
        raise ApiError(400, "This run is not a planning run")
    refs, deps = _validate_plan(body.get("tasks"))
    parent = query("SELECT * FROM tasks WHERE id = %s;", (run["task_id"],), one=True)

    repo_full = str(body.get("repo") or "").strip()
    if repo_full:
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo_full):
            raise ApiError(400, "repo must be in owner/name format")
        owner, name = repo_full.split("/", 1)
        branch = str(body.get("default_branch") or "main").strip()[:100]
        test_command = (str(body.get("test_command") or "").strip()[:500]) or None
        repo_row = query(
            """INSERT INTO github_repos (workspace_id, owner, name, default_branch, test_command)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (workspace_id, owner, name) DO UPDATE
                 SET test_command = COALESCE(EXCLUDED.test_command, github_repos.test_command)
               RETURNING id;""",
            (ws["id"], owner, name, branch, test_command),
            one=True,
            commit=True,
        )
        execute("UPDATE tasks SET github_repo = %s WHERE id = %s;", (repo_full, parent["id"]))
        execute("UPDATE agent_runs SET repo_id = %s WHERE id = %s;", (repo_row["id"], run_id))
    else:
        repo_full = parent.get("github_repo")
    if not repo_full:
        raise ApiError(400, "The plan needs a repo (fill in repo or link the card to a repo)")

    meta = body.get("fleet_meta") if isinstance(body.get("fleet_meta"), dict) else {}
    column_id = _column_by_category(parent["board_id"], "to_do") or parent["column_id"]
    ids = {}
    for ref, it in refs.items():
        priority = str(it.get("priority") or "MEDIUM").upper()
        created = create_task(user, {
            "column_id": column_id,
            "title": str(it["title"]).strip()[:255],
            "description": str(it.get("description") or "")[:20000],
            "acceptance_criteria": str(it.get("acceptance_criteria") or "")[:10000],
            "priority": priority,
            "subtasks": [str(x)[:255] for x in (it.get("subtasks") or [])][:20],
        })
        tid = created.get("task_id") or created.get("id") or (created.get("task") or {}).get("id")
        ids[ref] = tid
        execute(
            """UPDATE tasks SET github_repo = %s, github_base_branch = %s, plan_parent_id = %s,
                      fleet_meta = %s::jsonb, ai_status = %s WHERE id = %s;""",
            (repo_full, parent.get("github_base_branch"), parent["id"], json.dumps(meta),
             "BLOCKED" if deps[ref] else "IDLE", tid),
        )
        from server.sources import legacy_to_source

        legacy_to_source(tid)
    with transaction() as cur:
        for ref, d in deps.items():
            for x in d:
                cur.execute(
                    "INSERT INTO task_dependencies (task_id, depends_on_id) VALUES (%s, %s) ON CONFLICT DO NOTHING;",
                    (ids[ref], ids[x]),
                )

    summary = str(body.get("summary") or "")[:20000]
    model = str(body.get("model") or "unknown")[:100]
    execute(
        """UPDATE agent_runs SET status = 'PLANNED', summary = %s, provider = %s, model = %s, finished_at = NOW()
           WHERE id = %s;""",
        (summary, str(body.get("provider") or "unknown")[:50], model, run_id),
    )
    _upsert_worker(ws["id"], body, "IDLE")
    _set_task_ai_status(parent["id"], parent["board_id"], "PLANNED")

    keys = {r["id"]: r["task_key"] for r in query("SELECT id, task_key FROM tasks WHERE id = ANY(%s);", (list(ids.values()),))}
    lines = [f"Plan created ({model}). Repo: {repo_full}" + (f", node: {meta['node']}" if meta.get("node") else "")]
    if summary.strip():
        lines.append("\n" + summary.strip())
    lines.append("\nKartu:")
    for ref, tid in ids.items():
        after = ", ".join(keys[ids[x]] for x in deps[ref])
        lines.append(f"- {keys[tid]} {refs[ref]['title']}" + (f" (after {after})" if after else ""))
    lines.append("\nCards without dependencies start now; the rest start on their own when the cards they depend on are done.")
    _add_ai_comment(parent["id"], "\n".join(lines), parent["board_id"])
    _broadcast(parent["board_id"], "TASK_UPDATED", {"task_id": parent["id"]})

    for ref, tid in ids.items():
        if not deps[ref]:
            _start_task(user, tid)
    return {"ok": True, "status": "PLANNED", "tasks": {ref: {"id": tid, "key": keys[tid]} for ref, tid in ids.items()}}


def _start_task(user, task_id):
    """Hand a ready card to the AI: move it to the board's AI trigger column (which queues
    the run), or queue directly when the board has none."""
    from server.kanban_api import move_task

    task = query("SELECT id, board_id, column_id FROM tasks WHERE id = %s;", (task_id,), one=True)
    if not task:
        return None
    trigger = query(
        "SELECT id FROM board_columns WHERE board_id = %s AND ai_trigger = TRUE ORDER BY position ASC LIMIT 1;",
        (task["board_id"],),
        one=True,
    )
    execute("UPDATE tasks SET ai_status = 'IDLE' WHERE id = %s AND ai_status = 'BLOCKED';", (task_id,))
    if trigger and str(trigger["id"]) != str(task["column_id"]):
        return move_task(user, {"task_id": task_id, "column_id": trigger["id"], "position": 0}).get("ai_run")
    try:
        return enqueue_agent_run(user, task_id, raise_errors=False)
    except Exception as e:
        print(f"[agent] start task {task_id} failed: {e}")
        return None


def maybe_start_dependents(user, task_id):
    """Called when a card may have become done: start cards whose dependencies are all done."""
    if not _task_is_done(task_id):
        return
    waiting = query(
        """SELECT t.id FROM task_dependencies d JOIN tasks t ON t.id = d.task_id
           WHERE d.depends_on_id = %s AND t.ai_status = 'BLOCKED';""",
        (task_id,),
    )
    for w in waiting:
        deps = query("SELECT depends_on_id FROM task_dependencies WHERE task_id = %s;", (w["id"],))
        if all(_task_is_done(d["depends_on_id"]) for d in deps):
            _start_task(user, w["id"])


def task_plan_links(task_id):
    """Dependencies and planned child cards, for the card detail."""
    deps = query(
        """SELECT t.id, t.task_key, t.title, t.ai_status, bc.category
           FROM task_dependencies d JOIN tasks t ON t.id = d.depends_on_id
           JOIN board_columns bc ON bc.id = t.column_id
           WHERE d.task_id = %s ORDER BY t.id;""",
        (task_id,),
    )
    children = query(
        """SELECT t.id, t.task_key, t.title, t.ai_status, t.deploy_url, bc.category
           FROM tasks t JOIN board_columns bc ON bc.id = t.column_id
           WHERE t.plan_parent_id = %s ORDER BY t.id;""",
        (task_id,),
    )
    for r in deps + children:
        r["done"] = r.pop("category") == "done" or r["ai_status"] in DONE_AI_STATUSES
    return {"depends_on": deps, "plan_children": children}


# ----------------------------------------------------------------------------
# Answers from outside Kanban (Convera, Telegram, Discord via Fleet)
# ----------------------------------------------------------------------------
def answer_from_channel(user, body):
    """A user answered the AI's question in a chat app: post it as the user's comment
    on the card, which resumes the waiting run like a comment typed in Kanban."""
    ws = _workspace(user)
    key = str(body.get("task_key") or "").strip().upper()
    text = str(body.get("text") or "").strip()[:8000]
    source = re.sub(r"[^\w .-]", "", str(body.get("source") or "chat"))[:30] or "chat"
    if not key or not text:
        raise ApiError(400, "task_key and text are required")
    task = query("SELECT id, board_id FROM tasks WHERE workspace_id = %s AND task_key = %s;", (ws["id"], key), one=True)
    if not task:
        raise ApiError(404, f"Card {key} not found")
    row = query(
        "INSERT INTO comments (task_id, user_id, author_type, content) VALUES (%s, %s, 'USER', %s) RETURNING id;",
        (task["id"], user["id"], f"{text}\n\n(answered via {source})"),
        one=True,
        commit=True,
    )
    _broadcast(task["board_id"], "COMMENT_ADDED", {"task_id": task["id"], "comment_id": row["id"]})
    run = maybe_resume_on_comment(user, task["id"], row["id"])
    return {"ok": True, "task_id": task["id"], "resumed": bool(run), "run_id": (run or {}).get("run_id")}
