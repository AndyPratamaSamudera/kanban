#!/usr/bin/env python3
"""Flowboard state server — zero dependency (Python stdlib only).

Serves the static UI and a tiny JSON API over the same state file the MCP
server uses (~/.local/share/flowboard/state.json). Endpoints:

  GET  /api/state            → full state JSON
  PUT  /api/state            → replace state (from the browser UI)
  GET  /api/boards           → board list for AI clients via HTTP
  POST /api/boards           → create board  {"name": ...}
  POST /api/cards            → add card      {"columnId", "title", "desc"}
  PATCH /api/cards/<id>      → update card   {"title"?, "desc"?}
  DELETE /api/cards/<id>     → delete card

Concurrency safety: every mutating request re-reads the file and writes
atomically (tmp + os.replace), so the UI, MCP server, and any number of
curl clients never corrupt each other.
"""

import json
import os
import random
import re
import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.environ.get(
    "FLOWBOARD_STATE",
    os.path.expanduser("~/.local/share/flowboard/state.json"),
)

# ---------------------------------------------------------------------------
# State helpers
# ---------------------------------------------------------------------------

def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {"boards": []}
    except (json.JSONDecodeError, OSError):
        return {"boards": []}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2)
    os.replace(tmp, STATE_PATH)


def new_id(prefix):
    return f"{prefix}-{random.getrandbits(48):012x}"


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def find_column(state, column_id):
    for board in state.get("boards", []):
        for column in board.get("columns", []):
            if column["id"] == column_id:
                return board, column
    return None, None


def find_card(state, card_id):
    for board in state.get("boards", []):
        for column in board.get("columns", []):
            for card in column.get("cards", []):
                if card["id"] == card_id:
                    return board, column, card
    return None, None, None


def migrate(state):
    """Accept legacy UI state ({activeId, boards}) and normalize it."""
    if isinstance(state, dict) and "boards" in state:
        return state
    return {"boards": state.get("boards", []) if isinstance(state, list) else []}


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # ---- helpers ----------------------------------------------------------
    def _json(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode())
        except json.JSONDecodeError:
            return {}

    def _static(self):
        path = self.path.split("?")[0]
        if path == "/":
            path = "/index.html"
        file_path = os.path.normpath(os.path.join(ROOT, path.lstrip("/")))
        if not file_path.startswith(ROOT):  # path traversal guard
            self._json(403, {"error": "forbidden"})
            return
        if not os.path.isfile(file_path):
            self.send_error(404)
            return
        ctype = {
            ".html": "text/html", ".css": "text/css", ".js": "text/javascript",
            ".json": "application/json", ".svg": "image/svg+xml",
        }.get(os.path.splitext(file_path)[1], "application/octet-stream")
        with open(file_path, "rb") as fh:
            body = fh.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    # ---- routes -----------------------------------------------------------
    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/api/state":
            self._json(200, load_state())
        elif path == "/api/boards":
            state = load_state()
            self._json(200, {"boards": [
                {
                    "id": b["id"], "name": b["name"],
                    "columns": [
                        {"id": c["id"], "name": c["name"], "cards": [
                            {"id": t["id"], "title": t["title"],
                             "desc": t.get("desc", ""), "updatedAt": t.get("updatedAt", "")}
                            for t in c.get("cards", [])
                        ]}
                        for c in b.get("columns", [])
                    ],
                }
                for b in state.get("boards", [])
            ]})
        else:
            self._static()

    def do_PUT(self):
        if self.path.split("?")[0] == "/api/state":
            state = migrate(self._read_json())
            save_state(state)
            self._json(200, {"ok": True})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?")[0]
        body = self._read_json()

        if path == "/api/boards":
            state = load_state()
            board = {
                "id": new_id("b"), "name": body.get("name", "Untitled"),
                "columns": [
                    {"id": new_id("c"), "name": "To do", "cards": []},
                    {"id": new_id("c"), "name": "Doing", "cards": []},
                    {"id": new_id("c"), "name": "Done", "cards": []},
                ],
            }
            state.setdefault("boards", []).append(board)
            save_state(state)
            self._json(201, {"id": board["id"]})

        elif path == "/api/cards":
            state = load_state()
            _, column = find_column(state, body.get("columnId", ""))
            if column is None:
                self._json(404, {"error": "column not found"})
                return
            card = {
                "id": new_id("t"), "title": body.get("title", "Untitled"),
                "desc": body.get("desc", ""),
                "createdAt": now_iso(), "updatedAt": now_iso(),
            }
            column.setdefault("cards", []).append(card)
            save_state(state)
            self._json(201, {"id": card["id"]})
        else:
            self._json(404, {"error": "not found"})

    def do_PATCH(self):
        path = self.path.split("?")[0]
        body = self._read_json()
        match = re.fullmatch(r"/api/cards/([\w-]+)", path)
        if not match:
            self._json(404, {"error": "not found"})
            return
        state = load_state()
        _, _, card = find_card(state, match.group(1))
        if card is None:
            self._json(404, {"error": "card not found"})
            return
        if "title" in body:
            card["title"] = body["title"]
        if "desc" in body:
            card["desc"] = body["desc"]
        card["updatedAt"] = now_iso()
        save_state(state)
        self._json(200, {"ok": True})

    def do_DELETE(self):
        path = self.path.split("?")[0]
        match = re.fullmatch(r"/api/cards/([\w-]+)", path)
        if not match:
            self._json(404, {"error": "not found"})
            return
        state = load_state()
        _, column, card = find_card(state, match.group(1))
        if card is None:
            self._json(404, {"error": "card not found"})
            return
        column["cards"].remove(card)
        save_state(state)
        self._json(200, {"ok": True})

    def log_message(self, fmt, *args):
        pass  # keep the terminal quiet


def main():
    port = int(os.environ.get("FLOWBOARD_PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"Flowboard serving on http://localhost:{port} "
          f"(state: {STATE_PATH})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
