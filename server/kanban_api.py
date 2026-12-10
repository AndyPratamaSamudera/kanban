#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Kanban business logic & API handlers for PostgreSQL.
Provides:
- Jira-style task management (task keys, priorities, acceptance criteria)
- Granular, transactional operations (no destructive drops!)
- Subtasks, comments, labels, attachments (local disk or Beacon Frames, see storage.py)
- Real-time broadcasts via Beacon WebSocket relay
"""

import json
import os
import uuid
from datetime import datetime, timezone

from server import storage
from server.beacon import broadcast_event
from server.db import execute, get_conn, query, transaction


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def get_user_workspace(user_id):
    """Get active workspace for user, or create one if none exists."""
    ws = query(
        """SELECT w.id, w.name, w.slug, wm.role
           FROM workspaces w
           JOIN workspace_members wm ON wm.workspace_id = w.id
           WHERE wm.user_id = %s
           ORDER BY w.id ASC LIMIT 1;""",
        (user_id,),
        one=True,
    )
    if not ws:
        # Auto-create if missing
        ws = query(
            """INSERT INTO workspaces (name, slug, owner_id)
               VALUES (%s, %s, %s) RETURNING id, name, slug;""",
            ("Personal Workspace", f"ws-{user_id}-{uuid.uuid4().hex[:6]}", user_id),
            one=True,
            commit=True,
        )
        execute(
            """INSERT INTO workspace_members (workspace_id, user_id, role)
               VALUES (%s, %s, 'owner');""",
            (ws["id"], user_id),
        )
        # Create default project and board
        proj = query(
            """INSERT INTO projects (workspace_id, name, key, description)
               VALUES (%s, 'My Project', 'KAN', 'Default Project') RETURNING id;""",
            (ws["id"],),
            one=True,
            commit=True,
        )
        board = query(
            """INSERT INTO boards (workspace_id, project_id, name, position)
               VALUES (%s, %s, 'Main Board', 0) RETURNING id;""",
            (ws["id"], proj["id"]),
            one=True,
            commit=True,
        )
        cols = [
            ("Backlog", "backlog"),
            ("To Do", "to_do"),
            ("In Progress", "in_progress"),
            ("Code Review", "review"),
            ("UI Review", "review"),
            ("Functional Test", "review"),
            ("Done", "done"),
        ]
        for idx, (col_name, cat) in enumerate(cols):
            execute(
                """INSERT INTO board_columns (board_id, name, position, category)
                   VALUES (%s, %s, %s, %s);""",
                (board["id"], col_name, idx, cat),
            )
        from server.agent_api import apply_ai_column_defaults

        apply_ai_column_defaults(board["id"])
    return ws


def get_board_full(board_id, workspace_id):
    """Fetch complete board with columns and all nested tasks & metadata."""
    board = query(
        "SELECT id, workspace_id, project_id, name, position FROM boards WHERE id = %s AND workspace_id = %s;",
        (board_id, workspace_id),
        one=True,
    )
    if not board:
        return None

    columns = query(
        """SELECT id, board_id, name, position, category, ai_trigger, ai_done_column_id
           FROM board_columns
           WHERE board_id = %s
           ORDER BY position ASC;""",
        (board_id,),
    )

    col_ids = [c["id"] for c in columns]
    tasks_by_col = {cid: [] for cid in col_ids}

    if col_ids:
        # Fetch tasks in bulk
        tasks = query(
            """SELECT t.id, t.workspace_id, t.project_id, t.board_id, t.column_id,
                      t.task_number, t.task_key, t.title, t.description, t.acceptance_criteria,
                      t.priority, t.position, t.due_date, t.assignee_id, t.creator_id,
                      t.ai_agent_id, t.ai_status, t.github_repo, t.github_branch, t.github_base_branch,
                      t.github_pr_number, t.github_pr_url, t.deploy_url, t.plan_parent_id,
                      t.created_at, t.updated_at,
                      u.name AS assignee_name, u.image AS assignee_image
               FROM tasks t
               LEFT JOIN users u ON u.id = t.assignee_id
               WHERE t.column_id = ANY(%s)
               ORDER BY t.position ASC, t.id ASC;""",
            (col_ids,),
        )

        task_ids = [t["id"] for t in tasks]

        # Bulk fetch subtasks
        subtasks_by_task = {tid: [] for tid in task_ids}
        if task_ids:
            subtasks = query(
                """SELECT id, task_id, title, is_completed, position
                   FROM subtasks
                   WHERE task_id = ANY(%s)
                   ORDER BY position ASC;""",
                (task_ids,),
            )
            for st in subtasks:
                subtasks_by_task[st["task_id"]].append(st)

        # Bulk fetch attachments
        attachments_by_task = {tid: [] for tid in task_ids}
        if task_ids:
            att_rows = query(
                """SELECT id, task_id, name, storage_type, url_or_key, mime_type, file_size, position
                   FROM attachments
                   WHERE task_id = ANY(%s) AND kind = 'CARD'
                   ORDER BY position ASC;""",
                (task_ids,),
            )
            for a in att_rows:
                attachments_by_task[a["task_id"]].append(storage.with_url(a))

        # Bulk fetch labels
        labels_by_task = {tid: [] for tid in task_ids}
        if task_ids:
            tl_rows = query(
                """SELECT tl.task_id, l.id, l.name, l.color
                   FROM task_labels tl
                   JOIN labels l ON l.id = tl.label_id
                   WHERE tl.task_id = ANY(%s);""",
                (task_ids,),
            )
            for r in tl_rows:
                labels_by_task[r["task_id"]].append({
                    "id": r["id"],
                    "name": r["name"],
                    "color": r["color"],
                })

        # Assemble tasks into columns
        for t in tasks:
            tid = t["id"]
            t["subtasks"] = subtasks_by_task.get(tid, [])
            t["attachments"] = attachments_by_task.get(tid, [])
            t["labels"] = labels_by_task.get(tid, [])
            # Alias for backward compatibility with UI
            t["desc"] = t["description"] or ""
            t["due"] = t["due_date"].isoformat() if t["due_date"] else None
            tasks_by_col[t["column_id"]].append(t)

    for c in columns:
        c["cards"] = tasks_by_col.get(c["id"], [])

    board["columns"] = columns
    return board


def get_full_state(user):
    """Retrieve full board state for user's active workspace."""
    ws = get_user_workspace(user["id"])
    ws_id = ws["id"]

    boards = query(
        """SELECT id, workspace_id, project_id, name, position
           FROM boards
           WHERE workspace_id = %s
           ORDER BY position ASC;""",
        (ws_id,),
    )

    full_boards = []
    for b in boards:
        fb = get_board_full(b["id"], ws_id)
        if fb:
            full_boards.append(fb)

    active_id = full_boards[0]["id"] if full_boards else None
    return {
        "user": user,
        "workspace": ws,
        "boards": full_boards,
        "activeId": active_id,
    }


def move_task(user, body):
    """
    Granular, atomic task move across columns or reorder inside the same column.
    Broadcasts event to Beacon WebSocket relay.
    """
    task_id = body.get("task_id") or body.get("card_id")
    target_column_id = body.get("column_id") or body.get("to_column_id")
    new_position = int(body.get("position", 0))

    if not task_id or not target_column_id:
        raise ApiError(400, "task_id and column_id are required")

    ws = get_user_workspace(user["id"])
    task = query(
        "SELECT * FROM tasks WHERE id = %s AND workspace_id = %s;",
        (task_id, ws["id"]),
        one=True,
    )
    if not task:
        raise ApiError(404, "Task not found")

    target_col = query(
        """SELECT bc.id, bc.board_id, bc.name FROM board_columns bc
           JOIN boards b ON b.id = bc.board_id
           WHERE bc.id = %s AND b.workspace_id = %s;""",
        (target_column_id, ws["id"]),
        one=True,
    )
    if not target_col:
        raise ApiError(404, "Target column not found")
    from_col = query("SELECT id, name FROM board_columns WHERE id = %s;", (task["column_id"],), one=True)
    column_changed = str(task["column_id"]) != str(target_column_id)

    with transaction() as cur:
        # Move task to new column & position
        cur.execute(
            """UPDATE tasks
               SET column_id = %s, position = %s, updated_at = NOW()
               WHERE id = %s;""",
            (target_column_id, new_position, task_id),
        )
        # Re-index positions in target column
        cur.execute(
            """WITH ordered AS (
                   SELECT id, ROW_NUMBER() OVER (ORDER BY position ASC, updated_at DESC) - 1 AS new_pos
                   FROM tasks
                   WHERE column_id = %s
               )
               UPDATE tasks t
               SET position = ordered.new_pos
               FROM ordered
               WHERE t.id = ordered.id;""",
            (target_column_id,),
        )
        # History (shown in the card's comments): only a change of column, with
        # the column names as they were at the time.
        if column_changed:
            cur.execute(
                """INSERT INTO activity_logs (task_id, user_id, action, details)
                   VALUES (%s, %s, 'MOVED', %s::jsonb);""",
                (task_id, user["id"], json.dumps({
                    "from_column_id": task["column_id"], "from_column": (from_col or {}).get("name"),
                    "to_column_id": int(target_column_id), "to_column": target_col["name"],
                })),
            )

    # Broadcast real-time update to Beacon
    broadcast_event(
        room_id=f"board_{target_col['board_id']}",
        event_type="TASK_MOVED",
        payload={
            "task_id": task_id,
            "column_id": target_column_id,
            "position": new_position,
            "user_id": user["id"],
        },
    )

    if column_changed:  # an open card shows the move in its comments
        broadcast_event(room_id=f"board_{target_col['board_id']}", event_type="COMMENT_ADDED",
                        payload={"task_id": task_id})

    # Jira-style automation: moving into an AI trigger column queues an AI run
    from server.agent_api import maybe_trigger_on_move

    ai_run = maybe_trigger_on_move(user, task_id, task["column_id"], target_column_id)
    if str(task["column_id"]) != str(target_column_id):
        from server.agent_api import maybe_start_dependents

        maybe_start_dependents(user, task_id)

    return {"message": "Task moved", "task_id": task_id, "ai_run": ai_run}


def create_task(user, body):
    """Create a new task with sequential task key (e.g. KAN-42)."""
    ws = get_user_workspace(user["id"])
    column_id = body.get("column_id")
    title = str(body.get("title", "")).strip()
    if not title or not column_id:
        raise ApiError(400, "Task title and column_id are required")

    col = query(
        """SELECT bc.id, bc.board_id, b.project_id
           FROM board_columns bc
           JOIN boards b ON b.id = bc.board_id
           WHERE bc.id = %s AND b.workspace_id = %s;""",
        (column_id, ws["id"]),
        one=True,
    )
    if not col:
        raise ApiError(400, "Invalid column_id")

    # Get project key
    proj_id = col["project_id"]
    proj_key = "KAN"
    if proj_id:
        proj = query("SELECT key FROM projects WHERE id = %s;", (proj_id,), one=True)
        if proj:
            proj_key = proj["key"]

    desc = str(body.get("description", body.get("desc", "")) or "")
    ac = str(body.get("acceptance_criteria", "") or "")
    priority = body.get("priority", "MEDIUM")
    if priority not in ("LOW", "MEDIUM", "HIGH", "URGENT"):
        priority = "MEDIUM"

    with transaction() as cur:
        # Generate next sequential task_number for this workspace
        cur.execute(
            "SELECT COALESCE(MAX(task_number), 0) + 1 AS nxt FROM tasks WHERE workspace_id = %s;",
            (ws["id"],),
        )
        task_num = cur.fetchone()["nxt"]
        task_key = f"{proj_key}-{task_num}"

        cur.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM tasks WHERE column_id = %s;",
            (column_id,),
        )
        pos = cur.fetchone()["p"]

        cur.execute(
            """INSERT INTO tasks
               (workspace_id, project_id, board_id, column_id, task_number, task_key,
                title, description, acceptance_criteria, priority, position, creator_id)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
               RETURNING id;""",
            (
                ws["id"],
                proj_id,
                col["board_id"],
                column_id,
                task_num,
                task_key,
                title,
                desc,
                ac,
                priority,
                pos,
                user["id"],
            ),
        )
        task_id = cur.fetchone()["id"]

        # Insert subtasks if provided
        for idx, st_title in enumerate(body.get("subtasks", [])):
            if str(st_title).strip():
                cur.execute(
                    """INSERT INTO subtasks (task_id, title, position)
                       VALUES (%s, %s, %s);""",
                    (task_id, str(st_title).strip(), idx),
                )

        # Log creation
        cur.execute(
            """INSERT INTO activity_logs (task_id, user_id, action, details)
               VALUES (%s, %s, 'CREATED', %s::jsonb);""",
            (task_id, user["id"], json.dumps({"title": title, "task_key": task_key})),
        )

    # Broadcast creation to Beacon
    broadcast_event(
        room_id=f"board_{col['board_id']}",
        event_type="TASK_CREATED",
        payload={"task_id": task_id, "task_key": task_key, "column_id": column_id},
    )

    task_data = get_task_detail(user, task_id)
    return {"message": "Task created", "task": task_data}


def get_task_detail(user, task_id):
    """Retrieve complete task detail with subtasks, attachments, comments, logs."""
    ws = get_user_workspace(user["id"])
    task = query(
        """SELECT t.*, u.name AS assignee_name, u.image AS assignee_image,
                  c.name AS creator_name, bc.name AS column_name
           FROM tasks t
           LEFT JOIN users u ON u.id = t.assignee_id
           LEFT JOIN users c ON c.id = t.creator_id
           LEFT JOIN board_columns bc ON bc.id = t.column_id
           WHERE t.id = %s AND t.workspace_id = %s;""",
        (task_id, ws["id"]),
        one=True,
    )
    if not task:
        raise ApiError(404, "Task not found")

    task["subtasks"] = query(
        "SELECT id, title, is_completed, position FROM subtasks WHERE task_id = %s ORDER BY position ASC;",
        (task_id,),
    )
    task["attachments"] = [
        storage.with_url(a)
        for a in query(
            "SELECT id, name, storage_type, url_or_key, mime_type, file_size, position, created_at FROM attachments WHERE task_id = %s AND kind = 'CARD' ORDER BY position ASC;",
            (task_id,),
        )
    ]
    task["comments"] = query(
        """SELECT c.id, c.content, c.author_type, c.created_at, c.user_id, u.name AS user_name, u.image AS user_image
           FROM comments c
           LEFT JOIN users u ON u.id = c.user_id
           WHERE c.task_id = %s
           ORDER BY c.created_at ASC;""",
        (task_id,),
    )
    task.update(comment_extras(task_id))
    from server.sources import list_sources

    task["sources"] = list_sources(task_id, task)
    task["labels"] = query(
        """SELECT l.id, l.name, l.color
           FROM task_labels tl
           JOIN labels l ON l.id = tl.label_id
           WHERE tl.task_id = %s;""",
        (task_id,),
    )
    from server.agent_api import task_plan_links

    task.update(task_plan_links(task_id))
    # UI aliases
    task["desc"] = task["description"] or ""
    task["due"] = task["due_date"].isoformat() if task["due_date"] else None
    return task


def update_task(user, task_id, body):
    """Update task fields (title, desc, AC, priority, due_date, etc.)."""
    ws = get_user_workspace(user["id"])
    task = query(
        "SELECT id, board_id FROM tasks WHERE id = %s AND workspace_id = %s;",
        (task_id, ws["id"]),
        one=True,
    )
    if not task:
        raise ApiError(404, "Task not found")

    updates = []
    params = []

    if "title" in body:
        updates.append("title = %s")
        params.append(str(body["title"]).strip())
    if "description" in body or "desc" in body:
        desc = body.get("description", body.get("desc"))
        updates.append("description = %s")
        params.append(str(desc) if desc is not None else None)
    if "acceptance_criteria" in body:
        updates.append("acceptance_criteria = %s")
        params.append(str(body["acceptance_criteria"]) if body["acceptance_criteria"] is not None else None)
    if "priority" in body and body["priority"] in ("LOW", "MEDIUM", "HIGH", "URGENT"):
        updates.append("priority = %s")
        params.append(body["priority"])
    if "due_date" in body or "due" in body:
        due = body.get("due_date", body.get("due"))
        updates.append("due_date = %s")
        params.append(due if due else None)
    if "ai_status" in body:
        updates.append("ai_status = %s")
        params.append(body["ai_status"])
    if "github_branch" in body:
        updates.append("github_branch = %s")
        params.append(body["github_branch"])
    if "github_repo" in body:
        updates.append("github_repo = %s")
        params.append(str(body["github_repo"]).strip() or None if body["github_repo"] else None)
    if "github_base_branch" in body:
        updates.append("github_base_branch = %s")
        params.append(str(body["github_base_branch"]).strip() or None if body["github_base_branch"] else None)
    if "github_pr_url" in body:
        updates.append("github_pr_url = %s")
        params.append(body["github_pr_url"])
    # Per-card AI targets (AI tab): empty string clears a field.
    for field, limit in (("ai_node", 100), ("ai_model", 200), ("github_target_branch", 255), ("local_path", 1024)):
        if field in body:
            val = str(body[field] or "").strip()[:limit]
            updates.append(f"{field} = %s")
            params.append(val or None)

    if body.get("github_account_id") and body.get("github_repo"):
        from server.agent_api import link_repo_account

        link_repo_account(
            ws["id"], str(body["github_repo"]).strip(), body["github_account_id"], body.get("github_base_branch")
        )

    if updates:
        updates.append("updated_at = NOW()")
        params.append(task_id)
        execute(
            f"UPDATE tasks SET {', '.join(updates)} WHERE id = %s;",
            params,
        )

    from server import sources

    if "sources" in body:
        # The AI tab's list of repositories and folders (replaces the card's own fields).
        sources.save_sources(user, ws["id"], task, body["sources"])
    elif any(k in body for k in ("github_repo", "local_path", "github_base_branch", "github_target_branch", "github_branch")):
        sources.legacy_to_source(task_id)

    # Broadcast update to Beacon
    broadcast_event(
        room_id=f"board_{task['board_id']}",
        event_type="TASK_UPDATED",
        payload={"task_id": task_id},
    )

    return {"message": "Task updated", "task": get_task_detail(user, task_id)}


def delete_task(user, task_id):
    """Delete a task and broadcast event."""
    ws = get_user_workspace(user["id"])
    task = query(
        "SELECT id, board_id FROM tasks WHERE id = %s AND workspace_id = %s;",
        (task_id, ws["id"]),
        one=True,
    )
    if not task:
        raise ApiError(404, "Task not found")

    attachments = query("SELECT id, storage_type, url_or_key FROM attachments WHERE task_id = %s;", (task_id,))
    execute("DELETE FROM tasks WHERE id = %s;", (task_id,))  # attachment rows go with it (ON DELETE CASCADE)
    for att in attachments:
        storage.delete(att)
    storage.delete_task_folder(task_id)

    broadcast_event(
        room_id=f"board_{task['board_id']}",
        event_type="TASK_DELETED",
        payload={"task_id": task_id},
    )

    return {"message": "Task deleted"}


# ----------------------------------------------------------------------------
# Subtasks, Comments, Attachments
# ----------------------------------------------------------------------------
def add_subtask(user, task_id, title):
    ws = get_user_workspace(user["id"])
    task = query("SELECT id FROM tasks WHERE id = %s AND workspace_id = %s;", (task_id, ws["id"]), one=True)
    if not task:
        raise ApiError(404, "Task not found")

    pos = query("SELECT COALESCE(MAX(position), -1) + 1 AS p FROM subtasks WHERE task_id = %s;", (task_id,), one=True)["p"]
    st_id = query(
        """INSERT INTO subtasks (task_id, title, position)
           VALUES (%s, %s, %s) RETURNING id;""",
        (task_id, title.strip(), pos),
        one=True,
        commit=True,
    )["id"]
    return query("SELECT * FROM subtasks WHERE id = %s;", (st_id,), one=True)


def _own_subtask(user, subtask_id):
    """A subtask on a card in the user's own workspace; another account's is not found."""
    ws = get_user_workspace(user["id"])
    st = query(
        """SELECT s.id FROM subtasks s JOIN tasks t ON t.id = s.task_id
           WHERE s.id = %s AND t.workspace_id = %s;""",
        (subtask_id, ws["id"]),
        one=True,
    )
    if not st:
        raise ApiError(404, "Subtask not found")
    return st


def toggle_subtask(user, subtask_id, is_completed):
    _own_subtask(user, subtask_id)
    execute("UPDATE subtasks SET is_completed = %s, updated_at = NOW() WHERE id = %s;", (is_completed, subtask_id))
    return query("SELECT * FROM subtasks WHERE id = %s;", (subtask_id,), one=True)


def delete_subtask(user, subtask_id):
    _own_subtask(user, subtask_id)
    execute("DELETE FROM subtasks WHERE id = %s;", (subtask_id,))
    return {"message": "Subtask deleted"}


def add_comment(user, task_id, content):
    ws = get_user_workspace(user["id"])
    task = query("SELECT id FROM tasks WHERE id = %s AND workspace_id = %s;", (task_id, ws["id"]), one=True)
    if not task:
        raise ApiError(404, "Task not found")

    cid = query(
        """INSERT INTO comments (task_id, user_id, author_type, content)
           VALUES (%s, %s, 'USER', %s) RETURNING id;""",
        (task_id, user["id"], content.strip()),
        one=True,
        commit=True,
    )["id"]
    board = query("SELECT board_id FROM tasks WHERE id = %s;", (task_id,), one=True)
    if board:
        broadcast_event(room_id=f"board_{board['board_id']}", event_type="COMMENT_ADDED",
                        payload={"task_id": task_id, "comment_id": cid})
    try:  # answering an AI question resumes the run
        from server import agent_api

        agent_api.maybe_resume_on_comment(user, task_id, cid)
    except Exception as e:  # never fail the comment itself
        print(f"[agent] resume on comment failed for task {task_id}: {e}")
    return query(
        """SELECT c.id, c.content, c.author_type, c.created_at, c.user_id, u.name AS user_name, u.image AS user_image
           FROM comments c
           LEFT JOIN users u ON u.id = c.user_id
           WHERE c.id = %s;""",
        (cid,),
        one=True,
    )


def comment_extras(task_id):
    """What the comments view needs next to the comments: the card's moves
    (shown as dividers) and the images comments refer to (att:<id> → URL)."""
    activity = query(
        """SELECT a.id, a.created_at, a.details, u.name AS user_name
           FROM activity_logs a LEFT JOIN users u ON u.id = a.user_id
           WHERE a.task_id = %s AND a.action = 'MOVED'
           ORDER BY a.created_at ASC;""",
        (task_id,),
    ) or []
    moves = []
    for a in activity:
        d = a.get("details") or {}
        if isinstance(d, str):
            try:
                d = json.loads(d)
            except ValueError:
                d = {}
        if d.get("from_column_id") is not None and str(d.get("from_column_id")) == str(d.get("to_column_id")):
            continue
        to_name = d.get("to_column")
        if not to_name and d.get("to_column_id"):
            col = query("SELECT name FROM board_columns WHERE id = %s;", (d["to_column_id"],), one=True)
            to_name = col and col["name"]
        if not to_name:
            continue
        moves.append({"id": a["id"], "created_at": a["created_at"], "user_name": a.get("user_name"),
                      "from_column": d.get("from_column"), "to_column": to_name})
    files = {}
    for att in query(
        "SELECT id, name, storage_type, url_or_key, mime_type FROM attachments WHERE task_id = %s AND kind = 'COMMENT';",
        (task_id,),
    ) or []:
        att = storage.with_url(att)
        files[str(att["id"])] = {"url": att.get("file_url") or att["url_or_key"], "name": att["name"]}
    return {"activity": moves, "files": files}


def add_attachment_record(user, task_id, name, storage_type, url_or_key, mime_type=None, file_size=None, kind="CARD"):
    ws = get_user_workspace(user["id"])
    task = query("SELECT id FROM tasks WHERE id = %s AND workspace_id = %s;", (task_id, ws["id"]), one=True)
    if not task:
        raise ApiError(404, "Task not found")

    pos = query("SELECT COALESCE(MAX(position), -1) + 1 AS p FROM attachments WHERE task_id = %s;", (task_id,), one=True)["p"]
    att_id = query(
        """INSERT INTO attachments
           (task_id, name, storage_type, url_or_key, mime_type, file_size, position, uploaded_by, kind)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
           RETURNING id;""",
        (task_id, name, storage_type, url_or_key, mime_type, file_size, pos, user["id"],
         "COMMENT" if kind == "COMMENT" else "CARD"),
        one=True,
        commit=True,
    )["id"]
    return storage.with_url(query("SELECT * FROM attachments WHERE id = %s;", (att_id,), one=True))
