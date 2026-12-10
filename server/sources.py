#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
A card's code sources: the GitHub repositories and worker folders one change
spans, in order. The first source is mirrored into the card's own columns
(github_repo, local_path, ...) so everything that knows only one source
(the tile, plans, older workers) keeps working.
"""

import re

from server.auth_api import ApiError
from server.db import execute, query, transaction

MAX_SOURCES = 8
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_DIR_BAD = re.compile(r"[^A-Za-z0-9._-]+")

SOURCE_COLS = """id, task_id, position, kind, github_repo, github_account_id, base_branch, target_branch,
                 branch, local_path, pr_url, pr_number, committed_at, preview_status, preview_url"""


def list_sources(task_id, task=None):
    """The card's sources in order, each with its workspace folder name (dir).
    With one source, the card's own columns are its live state (branch, PR,
    preview) because single-source runs write there."""
    rows = query(f"SELECT {SOURCE_COLS} FROM task_sources WHERE task_id = %s ORDER BY position, id;", (task_id,)) or []
    if len(rows) == 1 and task:
        s = rows[0]
        if s["kind"] == "GITHUB":
            s.update(branch=task.get("github_branch"), pr_url=task.get("github_pr_url"), pr_number=task.get("github_pr_number"))
        s.update(preview_status=task.get("preview_status"), preview_url=task.get("preview_url"))
    for s, d in zip(rows, source_dirs(rows)):
        s["dir"] = d
    return rows


def source_dirs(rows):
    """A distinct folder name per source for the run's workspace: the
    repository's name, or the folder's last part."""
    out, seen = [], set()
    for s in rows:
        if s["kind"] == "GITHUB":
            base = (s.get("github_repo") or "repo").split("/")[-1]
        else:
            base = (s.get("local_path") or "folder").rstrip("/").split("/")[-1] or "folder"
        base = _DIR_BAD.sub("-", base).strip("-.") or "src"
        name, n = base, 2
        while name.lower() in seen:
            name, n = f"{base}-{n}", n + 1
        seen.add(name.lower())
        out.append(name)
    return out


def _clean(item):
    kind = str(item.get("kind") or "").upper()
    if kind not in ("GITHUB", "FOLDER"):
        raise ApiError(400, "Each source is a GitHub repository or a folder")
    s = {"kind": kind, "id": item.get("id")}
    if kind == "GITHUB":
        repo = str(item.get("github_repo") or "").strip()
        if not _REPO_RE.match(repo):
            raise ApiError(400, "Pick a repository for every GitHub source")
        s.update(
            github_repo=repo,
            github_account_id=item.get("github_account_id") or None,
            base_branch=(str(item.get("base_branch") or "").strip()[:255] or None),
            target_branch=(str(item.get("target_branch") or "").strip()[:255] or None),
        )
        if "branch" in item:
            s["branch"] = str(item.get("branch") or "").strip()[:255] or None
    else:
        path = str(item.get("local_path") or "").strip()[:1024]
        if not path:
            raise ApiError(400, "Type a folder for every folder source")
        if ".." in path.split("/"):
            raise ApiError(400, "Use a folder name like profile or profile/web, without ..")
        s["local_path"] = path
    return s


def save_sources(user, ws_id, task, items):
    """Replace the card's sources with items (in order). A source that keeps its
    id keeps its branch, PR and preview; a removed one is deleted."""
    if not isinstance(items, list):
        raise ApiError(400, "sources must be a list")
    if len(items) > MAX_SOURCES:
        raise ApiError(400, f"A card can have at most {MAX_SOURCES} sources")
    clean = [_clean(i or {}) for i in items]
    repos = [s["github_repo"].lower() for s in clean if s["kind"] == "GITHUB"]
    if len(repos) != len(set(repos)):
        raise ApiError(400, "A repository can be added only once")
    task_id = task["id"]
    existing = {str(r["id"]): r for r in query(f"SELECT {SOURCE_COLS} FROM task_sources WHERE task_id = %s;", (task_id,)) or []}

    from server.agent_api import link_repo_account

    with transaction() as cur:
        keep = []
        for pos, s in enumerate(clean):
            old = existing.get(str(s.get("id") or ""))
            if old and old["kind"] == s["kind"]:
                same_target = (old.get("github_repo") or "").lower() == (s.get("github_repo") or "").lower() \
                    and (old.get("local_path") or "") == (s.get("local_path") or "")
                branch = s["branch"] if "branch" in s else (old["branch"] if same_target else None)
                cur.execute(
                    """UPDATE task_sources SET position = %s, github_repo = %s, github_account_id = %s,
                              base_branch = %s, target_branch = %s, branch = %s, local_path = %s,
                              pr_url = CASE WHEN %s THEN pr_url END, pr_number = CASE WHEN %s THEN pr_number END,
                              preview_status = CASE WHEN %s THEN preview_status END,
                              preview_url = CASE WHEN %s THEN preview_url END
                       WHERE id = %s;""",
                    (pos, s.get("github_repo"), s.get("github_account_id"), s.get("base_branch"), s.get("target_branch"),
                     branch, s.get("local_path"), same_target, same_target, same_target, same_target, old["id"]),
                )
                keep.append(old["id"])
            else:
                cur.execute(
                    """INSERT INTO task_sources (task_id, position, kind, github_repo, github_account_id,
                                                 base_branch, target_branch, branch, local_path)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id;""",
                    (task_id, pos, s["kind"], s.get("github_repo"), s.get("github_account_id"), s.get("base_branch"),
                     s.get("target_branch"), s.get("branch"), s.get("local_path")),
                )
                keep.append(cur.fetchone()["id"])
        cur.execute("DELETE FROM task_sources WHERE task_id = %s AND NOT (id = ANY(%s));", (task_id, keep or [0]))
    for s in clean:
        if s["kind"] == "GITHUB" and s.get("github_account_id"):
            link_repo_account(ws_id, s["github_repo"], s["github_account_id"], s.get("base_branch"))
    sync_legacy(task_id, was_single=len(existing) <= 1)
    return list_sources(task_id)


def sync_legacy(task_id, was_single=True):
    """Mirror the first source into the card's own columns. A card that only now
    gets several sources starts its per-source state from the first one."""
    rows = query(f"SELECT {SOURCE_COLS} FROM task_sources WHERE task_id = %s ORDER BY position, id;", (task_id,)) or []
    task = query("SELECT * FROM tasks WHERE id = %s;", (task_id,), one=True)
    if not task:
        return
    if not rows:
        execute(
            """UPDATE tasks SET github_repo = NULL, github_base_branch = NULL, github_target_branch = NULL,
                      local_path = NULL, updated_at = NOW() WHERE id = %s;""",
            (task_id,),
        )
        return
    first = rows[0]
    if len(rows) > 1 and was_single:
        # The card's live state (written by single-source runs) belongs to its first source.
        if first["kind"] == "GITHUB" and (first.get("github_repo") or "") == (task.get("github_repo") or ""):
            execute(
                """UPDATE task_sources SET branch = COALESCE(branch, %s), pr_url = COALESCE(pr_url, %s),
                          pr_number = COALESCE(pr_number, %s) WHERE id = %s;""",
                (task.get("github_branch"), task.get("github_pr_url"), task.get("github_pr_number"), first["id"]),
            )
    if first["kind"] == "GITHUB":
        execute(
            """UPDATE tasks SET github_repo = %s, github_base_branch = %s, github_target_branch = %s,
                      local_path = NULL,
                      github_branch = CASE WHEN github_repo IS DISTINCT FROM %s THEN %s ELSE COALESCE(%s, github_branch) END,
                      updated_at = NOW()
               WHERE id = %s;""",
            (first["github_repo"], first.get("base_branch"), first.get("target_branch"),
             first["github_repo"], first.get("branch"), first.get("branch"), task_id),
        )
    else:
        execute(
            """UPDATE tasks SET local_path = %s, github_repo = NULL, github_base_branch = NULL,
                      github_target_branch = NULL, github_branch = NULL, updated_at = NOW()
               WHERE id = %s;""",
            (first["local_path"], task_id),
        )


def legacy_to_source(task_id):
    """The card's own columns changed (an older client, the MCP server): keep a
    card with at most one source in step with them."""
    rows = query("SELECT id FROM task_sources WHERE task_id = %s ORDER BY position, id;", (task_id,)) or []
    if len(rows) > 1:
        return
    t = query("SELECT * FROM tasks WHERE id = %s;", (task_id,), one=True)
    if not t:
        return
    local = (t.get("local_path") or "").strip()
    repo = (t.get("github_repo") or "").strip()
    if not local and not repo:
        execute("DELETE FROM task_sources WHERE task_id = %s;", (task_id,))
        return
    vals = ("FOLDER", None, None, None, None, local) if local else \
        ("GITHUB", repo, t.get("github_base_branch"), t.get("github_target_branch"), t.get("github_branch"), None)
    if rows:
        execute(
            """UPDATE task_sources SET kind = %s, github_repo = %s, base_branch = %s, target_branch = %s,
                      branch = %s, local_path = %s WHERE id = %s;""",
            (*vals, rows[0]["id"]),
        )
    else:
        execute(
            """INSERT INTO task_sources (task_id, position, kind, github_repo, base_branch, target_branch, branch, local_path)
               VALUES (%s, 0, %s, %s, %s, %s, %s, %s);""",
            (task_id, *vals),
        )
