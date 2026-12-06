#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Kanban Platform MCP Server (DB-Backed via PostgreSQL + Beacon).
Implements the Model Context Protocol (MCP) JSON-RPC 2.0 stdio handshake.
Provides AI assistants with direct tools to read and modify boards, columns, and tasks.
"""

import json
import os
import sys

from server.beacon import broadcast_event
from server.db import execute, init_pool, query
from server.kanban_api import create_task, get_user_workspace, move_task, update_task

PROTOCOL_VERSION = "2024-11-05"


def get_mcp_user():
    api_key = os.environ.get("KANBAN_API_KEY") or os.environ.get("FLOWBOARD_API_KEY")
    if api_key:
        user = query(
            "SELECT id, name, email FROM users WHERE api_key = %s;",
            (api_key,),
            one=True,
        )
        if user:
            return user
    # Fallback to default user (ocean)
    user = query("SELECT id, name, email FROM users ORDER BY id ASC LIMIT 1;", one=True)
    if not user:
        raise RuntimeError("No user found in database.")
    return user


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------
def tool_list_boards():
    user = get_mcp_user()
    ws = get_user_workspace(user["id"])
    boards = query(
        """SELECT b.id, b.name,
                  COUNT(DISTINCT bc.id) AS columns,
                  COUNT(DISTINCT t.id) AS cards
           FROM boards b
           LEFT JOIN board_columns bc ON bc.board_id = b.id
           LEFT JOIN tasks t ON t.board_id = b.id
           WHERE b.workspace_id = %s
           GROUP BY b.id, b.name
           ORDER BY b.position ASC;""",
        (ws["id"],),
    )
    return {"boards": boards}


def tool_create_board(name):
    user = get_mcp_user()
    ws = get_user_workspace(user["id"])
    pos = query(
        "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM boards WHERE workspace_id = %s;",
        (ws["id"],),
        one=True,
    )["p"]
    bid = query(
        "INSERT INTO boards (workspace_id, name, position) VALUES (%s, %s, %s) RETURNING id;",
        (ws["id"], name.strip(), pos),
        one=True,
        commit=True,
    )["id"]
    cols = ["Backlog", "To Do", "In Progress", "Code Review", "UI Review", "Functional Test", "Done"]
    for i, col in enumerate(cols):
        execute("INSERT INTO board_columns (board_id, name, position) VALUES (%s, %s, %s);", (bid, col, i))
    return {"id": bid, "name": name}


def tool_delete_board(board_id):
    user = get_mcp_user()
    ws = get_user_workspace(user["id"])
    execute("DELETE FROM boards WHERE id = %s AND workspace_id = %s;", (int(board_id), ws["id"]))
    return {"deleted": board_id}


def tool_list_columns(board_id):
    cols = query(
        """SELECT bc.id, bc.name, bc.category, COUNT(t.id) AS cards
           FROM board_columns bc
           LEFT JOIN tasks t ON t.column_id = bc.id
           WHERE bc.board_id = %s
           GROUP BY bc.id, bc.name, bc.category, bc.position
           ORDER BY bc.position ASC;""",
        (int(board_id),),
    )
    return {"columns": cols}


def tool_add_column(board_id, name):
    pos = query(
        "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM board_columns WHERE board_id = %s;",
        (int(board_id),),
        one=True,
    )["p"]
    cid = query(
        "INSERT INTO board_columns (board_id, name, position) VALUES (%s, %s, %s) RETURNING id;",
        (int(board_id), name.strip(), pos),
        one=True,
        commit=True,
    )["id"]
    return {"id": cid, "name": name}


def tool_list_cards(column_id):
    tasks = query(
        """SELECT t.id, t.task_key, t.title, t.description, t.priority, t.ai_status,
                  t.github_branch, t.github_pr_url, t.updated_at
           FROM tasks t
           WHERE t.column_id = %s
           ORDER BY t.position ASC;""",
        (int(column_id),),
    )
    return {"cards": tasks}


def tool_add_card(column_id, title, desc="", acceptance_criteria="", priority="MEDIUM"):
    user = get_mcp_user()
    res = create_task(user, {
        "column_id": int(column_id),
        "title": title,
        "description": desc,
        "acceptance_criteria": acceptance_criteria,
        "priority": priority,
    })
    return {"id": res["task"]["id"], "task_key": res["task"]["task_key"], "title": title}


def tool_update_card(card_id, title=None, desc=None, acceptance_criteria=None, priority=None, ai_status=None):
    user = get_mcp_user()
    payload = {}
    if title is not None:
        payload["title"] = title
    if desc is not None:
        payload["description"] = desc
    if acceptance_criteria is not None:
        payload["acceptance_criteria"] = acceptance_criteria
    if priority is not None:
        payload["priority"] = priority
    if ai_status is not None:
        payload["ai_status"] = ai_status
    res = update_task(user, int(card_id), payload)
    return {"task": res["task"]}


def tool_move_card(card_id, column_id, position=0):
    user = get_mcp_user()
    res = move_task(user, {
        "task_id": int(card_id),
        "column_id": int(column_id),
        "position": int(position),
    })
    return res


def tool_delete_card(card_id):
    user = get_mcp_user()
    execute("DELETE FROM tasks WHERE id = %s;", (int(card_id),))
    return {"deleted": card_id}


# ---------------------------------------------------------------------------
# MCP tool registry
# ---------------------------------------------------------------------------
TOOLS = [
    {
        "name": "flowboard_list_boards",
        "description": "List all Kanban boards with column and card counts.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "flowboard_create_board",
        "description": "Create a new Kanban board with Jira-style workflow columns.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Board name"}},
            "required": ["name"],
        },
    },
    {
        "name": "flowboard_delete_board",
        "description": "Delete a board and all its columns/cards by board id.",
        "inputSchema": {
            "type": "object",
            "properties": {"boardId": {"type": "string"}},
            "required": ["boardId"],
        },
    },
    {
        "name": "flowboard_list_columns",
        "description": "List columns of a board (ids, names, categories, card counts).",
        "inputSchema": {
            "type": "object",
            "properties": {"boardId": {"type": "string"}},
            "required": ["boardId"],
        },
    },
    {
        "name": "flowboard_add_column",
        "description": "Add a new column to a board.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "boardId": {"type": "string"},
                "name": {"type": "string"},
            },
            "required": ["boardId", "name"],
        },
    },
    {
        "name": "flowboard_list_cards",
        "description": "List cards in a column with task keys, priorities, and descriptions.",
        "inputSchema": {
            "type": "object",
            "properties": {"columnId": {"type": "string"}},
            "required": ["columnId"],
        },
    },
    {
        "name": "flowboard_add_card",
        "description": "Add a new task card with key generation, priority, and acceptance criteria.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "columnId": {"type": "string"},
                "title": {"type": "string"},
                "desc": {"type": "string", "description": "Optional description"},
                "acceptanceCriteria": {"type": "string", "description": "Optional acceptance criteria"},
                "priority": {"type": "string", "enum": ["LOW", "MEDIUM", "HIGH", "URGENT"]},
            },
            "required": ["columnId", "title"],
        },
    },
    {
        "name": "flowboard_update_card",
        "description": "Update card title, description, acceptance criteria, priority, or AI status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cardId": {"type": "string"},
                "title": {"type": "string"},
                "desc": {"type": "string"},
                "acceptanceCriteria": {"type": "string"},
                "priority": {"type": "string", "enum": ["LOW", "MEDIUM", "HIGH", "URGENT"]},
                "aiStatus": {"type": "string", "enum": ["IDLE", "QUEUED", "RUNNING", "COMPLETED", "FAILED"]},
            },
            "required": ["cardId"],
        },
    },
    {
        "name": "flowboard_move_card",
        "description": "Move a card to another column and position with real-time broadcast.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cardId": {"type": "string"},
                "columnId": {"type": "string"},
                "position": {"type": "integer"},
            },
            "required": ["cardId", "columnId"],
        },
    },
    {
        "name": "flowboard_delete_card",
        "description": "Delete a card by id.",
        "inputSchema": {
            "type": "object",
            "properties": {"cardId": {"type": "string"}},
            "required": ["cardId"],
        },
    },
]

DISPATCH = {
    "flowboard_list_boards": lambda a: tool_list_boards(),
    "flowboard_create_board": lambda a: tool_create_board(a["name"]),
    "flowboard_delete_board": lambda a: tool_delete_board(a["boardId"]),
    "flowboard_list_columns": lambda a: tool_list_columns(a["boardId"]),
    "flowboard_add_column": lambda a: tool_add_column(a["boardId"], a["name"]),
    "flowboard_list_cards": lambda a: tool_list_cards(a["columnId"]),
    "flowboard_add_card": lambda a: tool_add_card(
        a["columnId"],
        a["title"],
        a.get("desc", ""),
        a.get("acceptanceCriteria", ""),
        a.get("priority", "MEDIUM"),
    ),
    "flowboard_update_card": lambda a: tool_update_card(
        a["cardId"],
        a.get("title"),
        a.get("desc"),
        a.get("acceptanceCriteria"),
        a.get("priority"),
        a.get("aiStatus"),
    ),
    "flowboard_move_card": lambda a: tool_move_card(a["cardId"], a["columnId"], a.get("position", 0)),
    "flowboard_delete_card": lambda a: tool_delete_card(a["cardId"]),
}


def reply(msg_id, result):
    return json.dumps({"jsonrpc": "2.0", "id": msg_id, "result": result})


def reply_error(msg_id, code, message):
    return json.dumps({"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}})


def handle(request):
    method = request.get("method", "")
    msg_id = request.get("id")
    params = request.get("params") or {}

    if method == "initialize":
        return reply(msg_id, {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "kanban-mcp", "version": "2.0.0"},
        })

    if method == "notifications/initialized":
        return None

    if method == "tools/list":
        return reply(msg_id, {"tools": TOOLS})

    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        fn = DISPATCH.get(name)
        if fn is None:
            return reply_error(msg_id, -32602, f"unknown tool: {name}")
        try:
            result = fn(args)
        except Exception as exc:
            return reply_error(msg_id, -32602, f"tool error: {exc}")
        return reply(msg_id, {
            "content": [{"type": "text", "text": json.dumps(result, default=str, ensure_ascii=False)}]
        })

    if msg_id is None:
        return None
    return reply_error(msg_id, -32601, f"method not found: {method}")


def main():
    init_pool()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            continue
        response = handle(request)
        if response is not None:
            sys.stdout.write(response + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
