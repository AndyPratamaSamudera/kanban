#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Kanban Platform HTTP Server (Python standard library + PostgreSQL + Beacon).
Serves static UI and REST API.
"""

import email
import json
import os
import time
import traceback
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from server.auth_api import (
    ApiError,
    get_authenticated_user,
    handle_api_key,
    handle_login,
    handle_logout,
    handle_forgot,
    handle_register,
    handle_reset,
    handle_resend_otp,
    handle_verify,
)
from server import agent_api, fleet_api, github_oauth, storage
from server import events
from server.db import execute, init_pool, query
from server.kanban_api import ApiError as KanbanApiError
from server.kanban_api import (
    add_attachment_record,
    add_comment,
    add_subtask,
    create_task,
    delete_subtask,
    delete_task,
    get_full_state,
    get_task_detail,
    get_user_workspace,
    move_task,
    toggle_subtask,
    update_task,
)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = int(os.environ.get("PORT", "8000"))
PUBLIC_FILES = {"index.html", "app.js", "styles.css"}


def parse_json_body(handler):
    try:
        length = int(handler.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        if length > 5_000_000:
            raise ApiError(400, "Payload too large")
        handler._body_consumed = True
        raw = handler.rfile.read(length).decode("utf-8")
        return json.loads(raw)
    except ApiError:
        raise
    except Exception:
        raise ApiError(400, "Invalid JSON")


def parse_multipart(handler):
    """Parse multipart/form-data using Python stdlib email module (Python 3.13 safe)."""
    content_type = handler.headers.get("Content-Type", "")
    if not content_type.startswith("multipart/form-data"):
        raise ApiError(400, "Content-Type must be multipart/form-data")
    length = int(handler.headers.get("Content-Length") or 0)
    if length > storage.MAX_UPLOAD_BYTES + 64 * 1024:
        raise ApiError(413, f"File is larger than {storage.MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
    handler._body_consumed = True
    raw_body = handler.rfile.read(length)

    header_block = f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
    msg = email.message_from_bytes(header_block + raw_body)

    files = {}
    for part in msg.walk():
        if part.get_content_disposition() == "form-data":
            name = part.get_param("name", header="content-disposition")
            filename = part.get_filename()
            if filename:
                files[name] = {
                    "filename": filename,
                    "content_type": part.get_content_type(),
                    "data": part.get_payload(decode=True),
                }
    return files


class KanbanHandler(BaseHTTPRequestHandler):
    server_version = "KanbanPlatform/2.0"
    protocol_version = "HTTP/1.1"

    def discard_unread_body(self):
        """Drop any unread body so it does not leak into the next request (keep-alive)."""
        if getattr(self, "_body_consumed", False):
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > 5_000_000:
            self.close_connection = True
        elif length > 0:
            try:
                self.rfile.read(length)
            except Exception:
                self.close_connection = True

    def send_json(self, status, payload):
        data = json.dumps(payload, default=str).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, PUT, DELETE, OPTIONS")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def stream_events(self, user, query_str):
        """Stream a board's live updates until the browser goes away."""
        qs = urllib.parse.parse_qs(query_str)
        try:
            board_id = int((qs.get("board") or [""])[0])
        except ValueError:
            raise ApiError(400, "board is required")
        ws = get_user_workspace(user["id"])
        if not query("SELECT id FROM boards WHERE id = %s AND workspace_id = %s;", (board_id, ws["id"]), one=True):
            raise ApiError(403, "Not your board")
        sub = events.subscribe(f"board_{board_id}")
        self.close_connection = True  # the stream ends the connection
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("X-Accel-Buffering", "no")  # nginx: do not buffer
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"retry: 3000\n: connected\n\n")
            self.wfile.flush()
            while True:
                frame = sub.next(timeout=20)
                self.wfile.write(frame.encode("utf-8") if frame else b": ping\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            events.unsubscribe(sub)

    def send_redirect(self, location):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def send_static(self, filename):
        # Only the web app's own files. Everything else in BASE_DIR (.env, .git, server code) stays private.
        safe = os.path.normpath(filename).lstrip("/")
        if safe not in PUBLIC_FILES:
            return self.send_json(404, {"error": "File not found"})
        path = os.path.join(BASE_DIR, safe)
        if not os.path.isfile(path):
            return self.send_json(404, {"error": "File not found"})

        ext = os.path.splitext(path)[1].lower()
        content_type = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".ico": "image/x-icon",
        }.get(ext, "application/octet-stream")

        with open(path, "rb") as f:
            data = f.read()
        if safe == "index.html":
            # Version the assets by file time so browsers and CDNs fetch the new app.js/styles.css after a deploy
            for asset in ("app.js", "styles.css"):
                version = int(os.path.getmtime(os.path.join(BASE_DIR, asset)))
                data = data.replace(f'"{asset}"'.encode(), f'"{asset}?v={version}"'.encode())

        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, PUT, DELETE, OPTIONS")
        self.end_headers()

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_PATCH(self):
        self.route("PATCH")

    def do_PUT(self):
        self.route("PUT")

    def do_DELETE(self):
        self.route("DELETE")

    def route(self, method):
        self._body_consumed = False
        try:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            parts = [p for p in path.split("/") if p]

            if not path.startswith("/api/"):
                if path == "/":
                    return self.send_static("index.html")
                return self.send_static(path)

            self.handle_api(method, parts[1:], parsed.query)
        except (ApiError, KanbanApiError) as e:
            self.discard_unread_body()
            self.send_json(e.status, {"error": e.message})
        except BrokenPipeError:
            pass
        except Exception as e:
            print(f"[server-error] {e}")
            self.discard_unread_body()
            self.send_json(500, {"error": f"Internal server error: {str(e)}"})

    def handle_api(self, method, parts, query_str):
        section = parts[0] if parts else ""

        # 1. Public Auth
        if section == "auth":
            action = parts[1] if len(parts) > 1 else ""
            if method == "POST" and action == "register":
                body = parse_json_body(self)
                return self.send_json(200, handle_register(body, self.client_address[0]))
            if method == "POST" and action == "resend-otp":
                body = parse_json_body(self)
                return self.send_json(200, handle_resend_otp(body))
            if method == "POST" and action == "verify":
                body = parse_json_body(self)
                return self.send_json(201, handle_verify(body))
            if method == "POST" and action == "forgot":
                body = parse_json_body(self)
                return self.send_json(200, handle_forgot(body, self.client_address[0]))
            if method == "POST" and action == "reset":
                body = parse_json_body(self)
                return self.send_json(200, handle_reset(body))
            if method == "POST" and action == "login":
                body = parse_json_body(self)
                return self.send_json(200, handle_login(body))

        # GitHub OAuth callback (public: browser redirect from github.com, user bound via state)
        if section == "github" and parts[1:] == ["callback"] and method == "GET":
            try:
                location = github_oauth.callback(query_str, self.headers.get("Host", "localhost"))
            except Exception as e:
                print(f"[github-oauth] callback error: {e!r}")
                traceback.print_exc()
                location = "/?github=error"
            return self.send_redirect(location)

        # Attachment file: GET /api/attachments/<id>/file?exp&sig (public, signed URL: <img> sends no token)
        if section == "attachments" and len(parts) == 3 and parts[2] == "file" and method == "GET":
            att_id = int(parts[1])
            qs = urllib.parse.parse_qs(query_str)
            if not storage.verify(att_id, (qs.get("exp") or [""])[0], (qs.get("sig") or [""])[0]):
                raise ApiError(403, "Link expired or invalid. Reload the page")
            att = query("SELECT * FROM attachments WHERE id = %s;", (att_id,), one=True)
            if not att:
                raise ApiError(404, "Attachment not found")
            if att["storage_type"] == "EXTERNAL_URL":
                return self.send_redirect(att["url_or_key"])
            file_bytes, mime = storage.read(att)
            inline = mime.startswith("image/") or mime == "application/pdf"
            disposition = "inline" if inline else "attachment"
            ascii_name = "".join(ch if 32 <= ord(ch) < 127 and ch not in '"\\' else "_" for ch in att["name"])
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(file_bytes)))
            self.send_header("Content-Disposition", f'{disposition}; filename="{ascii_name}"')
            self.send_header("Cache-Control", "private, max-age=3600")
            # Uploaded files are untrusted: never let the browser run them as a page of this site
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; sandbox")
            self.end_headers()
            self.wfile.write(file_bytes)
            return

        # Fleet hub trades a sign-in code (authenticated by FLEET_HUB_SECRET, not a user)
        if section == "fleet" and len(parts) == 2 and parts[1] == "exchange" and method == "POST":
            return self.send_json(200, fleet_api.exchange(self.headers.get("Authorization", ""), parse_json_body(self)))

        # 3. Authenticated routes
        user = get_authenticated_user(self.headers.get("Authorization", ""))
        if user.get("scope") == "worker" and not (
            section == "agent" and len(parts) > 1 and parts[1] in ("claim", "runs", "projects", "answers", "whoami", "inventory")
        ):
            raise ApiError(403, "Worker tokens can only call worker endpoints (/api/agent/claim, /api/agent/runs/*, /api/agent/projects, /api/agent/answers, /api/agent/whoami, /api/agent/inventory)")

        # Live updates: GET /api/events?board=<id> (Server-Sent Events)
        if section == "events" and len(parts) == 1 and method == "GET":
            return self.stream_events(user, query_str)

        # Fleet link: GET /api/fleet, POST /api/fleet/codes, DELETE /api/fleet
        if section == "fleet":
            if len(parts) == 1 and method == "GET":
                return self.send_json(200, fleet_api.status(user))
            if len(parts) == 2 and parts[1] == "codes" and method == "POST":
                return self.send_json(200, fleet_api.create_code(user, parse_json_body(self)))
            if len(parts) == 1 and method == "DELETE":
                return self.send_json(200, fleet_api.disconnect(user))

        if section == "auth":
            action = parts[1] if len(parts) > 1 else ""
            if method == "POST" and action == "logout":
                return self.send_json(200, handle_logout(user, self.headers.get("Authorization", "")))
            if method == "GET" and action == "me":
                return self.send_json(200, {"user": user})
            if method == "POST" and action == "api-key":
                body = parse_json_body(self)
                return self.send_json(200, handle_api_key(user, body))

        # AI agent / GitHub integration
        if section in ("agent", "github"):
            return self.handle_agent_api(method, section, parts, user, query_str)

        # Full State API (for Kanban Board)
        if section == "state":
            if method == "GET":
                return self.send_json(200, get_full_state(user))
            if method == "PUT":
                # Non-destructive sync of boards / tasks
                return self.send_json(200, get_full_state(user))

        # Tasks API
        if section == "tasks":
            # POST /api/tasks/move
            if len(parts) == 2 and parts[1] == "move" and method == "POST":
                body = parse_json_body(self)
                return self.send_json(200, move_task(user, body))

            # POST /api/tasks
            if len(parts) == 1 and method == "POST":
                body = parse_json_body(self)
                return self.send_json(201, create_task(user, body))

            if len(parts) >= 2:
                task_id = int(parts[1])

                # GET /api/tasks/<id>
                if len(parts) == 2 and method == "GET":
                    return self.send_json(200, {"task": get_task_detail(user, task_id)})

                # PATCH /api/tasks/<id>
                if len(parts) == 2 and method == "PATCH":
                    body = parse_json_body(self)
                    return self.send_json(200, update_task(user, task_id, body))

                # DELETE /api/tasks/<id>
                if len(parts) == 2 and method == "DELETE":
                    return self.send_json(200, delete_task(user, task_id))

                # AI runs: GET (history + logs) / POST (delegate to AI now)
                if len(parts) == 3 and parts[2] == "ai-runs":
                    if method == "GET":
                        return self.send_json(200, agent_api.list_task_runs(user, task_id))
                    if method == "POST":
                        return self.send_json(201, agent_api.enqueue_agent_run(user, task_id))

                # /api/tasks/<id>/ai-preview: POST starts (or redeploys) the preview, DELETE stops it
                if len(parts) == 3 and parts[2] == "ai-preview" and method in ("POST", "DELETE"):
                    return self.send_json(201, agent_api.enqueue_preview_run(user, task_id, stop=method == "DELETE"))

                # POST /api/tasks/<id>/ai-plan: break the card into child cards with AI
                if len(parts) == 3 and parts[2] == "ai-plan" and method == "POST":
                    return self.send_json(201, agent_api.enqueue_plan_run(user, task_id))

                # Subtasks: POST /api/tasks/<id>/subtasks
                if len(parts) == 3 and parts[2] == "subtasks" and method == "POST":
                    body = parse_json_body(self)
                    return self.send_json(201, add_subtask(user, task_id, str(body.get("title", ""))))

                # Comments: GET/POST /api/tasks/<id>/comments
                if len(parts) == 3 and parts[2] == "comments":
                    if method == "GET":
                        task = get_task_detail(user, task_id)
                        return self.send_json(200, {"comments": task["comments"], "activity": task["activity"],
                                                    "files": task["files"]})
                    if method == "POST":
                        body = parse_json_body(self)
                        return self.send_json(201, add_comment(user, task_id, str(body.get("content", ""))))

                # Attachments: POST /api/tasks/<id>/attachments
                if len(parts) == 3 and parts[2] == "attachments" and method == "POST":
                    content_type = self.headers.get("Content-Type", "")
                    if content_type.startswith("multipart/form-data"):
                        files = parse_multipart(self)
                        if "file" not in files:
                            raise ApiError(400, "Field 'file' is required")
                        file_item = files["file"]
                        filename = file_item["filename"] or "upload.png"
                        file_data = file_item["data"] or b""
                        mime_type = file_item["content_type"] or "application/octet-stream"
                        # ?kind=comment: an image pasted in a comment, not part of the card's media
                        kind = "COMMENT" if urllib.parse.parse_qs(query_str).get("kind") == ["comment"] else "CARD"
                        if kind == "COMMENT" and not mime_type.startswith("image/"):
                            raise ApiError(400, "Only images can be added to a comment")
                        if kind == "COMMENT" and len(file_data) > 10 * 1024 * 1024:
                            raise ApiError(413, "Images in comments can be 10 MB at most")
                        get_task_detail(user, task_id)  # 404 before storing anything if the card isn't ours

                        storage_type, key = storage.save(task_id, filename, file_data, mime_type)
                        try:
                            rec = add_attachment_record(
                                user=user,
                                task_id=task_id,
                                name=filename,
                                storage_type=storage_type,
                                url_or_key=key,
                                mime_type=mime_type,
                                file_size=len(file_data),
                                kind=kind,
                            )
                        except Exception:
                            storage.delete({"storage_type": storage_type, "url_or_key": key})
                            raise
                        return self.send_json(201, {"attachment": rec})
                    else:
                        # JSON payload for external URL
                        body = parse_json_body(self)
                        url = str(body.get("url", "")).strip()
                        name = str(body.get("name", "Image")).strip()
                        if not url:
                            raise ApiError(400, "Image URL is required")
                        rec = add_attachment_record(
                            user=user,
                            task_id=task_id,
                            name=name,
                            storage_type="EXTERNAL_URL",
                            url_or_key=url,
                        )
                        return self.send_json(201, {"attachment": rec})

        # Subtasks: PATCH/DELETE /api/subtasks/<id>
        if section == "subtasks" and len(parts) == 2:
            subtask_id = int(parts[1])
            if method == "PATCH":
                body = parse_json_body(self)
                return self.send_json(200, toggle_subtask(user, subtask_id, bool(body.get("is_completed"))))
            if method == "DELETE":
                return self.send_json(200, delete_subtask(user, subtask_id))

        # Attachments: DELETE /api/attachments/<id> (row + stored file)
        if section == "attachments" and len(parts) == 2 and method == "DELETE":
            ws = get_user_workspace(user["id"])
            att = query(
                """SELECT a.* FROM attachments a JOIN tasks t ON t.id = a.task_id
                   WHERE a.id = %s AND t.workspace_id = %s;""",
                (int(parts[1]), ws["id"]),
                one=True,
            )
            if not att:
                raise ApiError(404, "Attachment not found")
            execute("DELETE FROM attachments WHERE id = %s;", (att["id"],))
            storage.delete(att)
            return self.send_json(200, {"message": "Attachment deleted"})

        # Boards & Columns API
        if section == "boards":
            ws = get_user_workspace(user["id"])
            if len(parts) == 1 and method == "POST":
                body = parse_json_body(self)
                name = str(body.get("name", "New Board")).strip()
                pos = query("SELECT COALESCE(MAX(position), -1) + 1 AS p FROM boards WHERE workspace_id = %s;", (ws["id"],), one=True)["p"]
                bid = query(
                    "INSERT INTO boards (workspace_id, name, position) VALUES (%s, %s, %s) RETURNING id;",
                    (ws["id"], name, pos), one=True, commit=True
                )["id"]
                # Default workflow columns
                for i, col in enumerate(["Backlog", "To Do", "In Progress", "Code Review", "UI Review", "Functional Test", "Done"]):
                    execute("INSERT INTO board_columns (board_id, name, position) VALUES (%s, %s, %s);", (bid, col, i))
                agent_api.apply_ai_column_defaults(bid)
                return self.send_json(201, {"board_id": bid, "name": name})

            if len(parts) == 3 and parts[1] == "columns" and method == "POST":
                board_id = int(parts[0]) if parts[0].isdigit() else int(parts[2]) # /api/boards/<id>/columns
                board_id = int(parts[0])
                body = parse_json_body(self)
                name = str(body.get("name", "New Column")).strip()
                pos = query("SELECT COALESCE(MAX(position), -1) + 1 AS p FROM board_columns WHERE board_id = %s;", (board_id,), one=True)["p"]
                cid = query("INSERT INTO board_columns (board_id, name, position) VALUES (%s, %s, %s) RETURNING id;", (board_id, name, pos), one=True, commit=True)["id"]
                return self.send_json(201, {"column_id": cid, "name": name})

        # Columns AI settings: PATCH /api/columns/<id>
        if section == "columns" and len(parts) == 2 and method == "PATCH":
            body = parse_json_body(self)
            return self.send_json(200, agent_api.update_column_ai(user, int(parts[1]), body))

        self.send_json(404, {"error": "Endpoint not found"})

    def handle_agent_api(self, method, section, parts, user, query_str=""):
        # GitHub account (OAuth): status / start / disconnect / repos the account can see
        if section == "github" and len(parts) == 2:
            if parts[1] == "account" and method == "GET":
                return self.send_json(200, github_oauth.status(user))
            if parts[1] == "account" and method == "DELETE":  # all of the user's accounts
                return self.send_json(200, github_oauth.disconnect(user))
            if parts[1] == "oauth-start" and method == "POST":
                return self.send_json(200, github_oauth.start(user, self.headers.get("Host", "localhost")))
            if parts[1] == "available-repos" and method == "GET":
                return self.send_json(200, github_oauth.available_repos(user, query_str))
            if parts[1] == "branches" and method == "GET":
                return self.send_json(200, github_oauth.repo_branches(user, query_str))

        # DELETE /api/github/accounts/<id>: disconnect one account
        if section == "github" and len(parts) == 3 and parts[1] == "accounts" and method == "DELETE":
            return self.send_json(200, github_oauth.disconnect(user, int(parts[2])))

        # GitHub repos: GET/POST /api/github/repos, DELETE /api/github/repos/<id>
        if section == "github" and len(parts) >= 2 and parts[1] == "repos":
            if len(parts) == 2 and method == "GET":
                return self.send_json(200, agent_api.list_repos(user))
            if len(parts) == 2 and method == "POST":
                return self.send_json(201, agent_api.add_repo(user, parse_json_body(self)))
            if len(parts) == 3 and method == "DELETE":
                return self.send_json(200, agent_api.delete_repo(user, int(parts[2])))

        if section == "agent":
            # Worker tokens: GET/POST /api/agent/worker-tokens, DELETE /api/agent/worker-tokens/<id>
            if len(parts) >= 2 and parts[1] == "worker-tokens":
                if len(parts) == 2 and method == "GET":
                    return self.send_json(200, agent_api.list_worker_tokens(user))
                if len(parts) == 2 and method == "POST":
                    return self.send_json(201, agent_api.create_worker_token(user, parse_json_body(self)))
                if len(parts) == 3 and method == "DELETE":
                    return self.send_json(200, agent_api.revoke_worker_token(user, int(parts[2])))
            # GET /api/agent/whoami: the account behind a worker token (for Fleet)
            if len(parts) == 2 and parts[1] == "whoami" and method == "GET" and user.get("scope") == "worker":
                return self.send_json(200, fleet_api.whoami(user))
            # Inventory: Fleet POSTs its servers and models; the AI tab GETs them
            if len(parts) == 2 and parts[1] == "inventory":
                if method == "POST" and user.get("scope") == "worker":
                    return self.send_json(200, agent_api.report_inventory(user, parse_json_body(self)))
                if method == "GET":
                    return self.send_json(200, agent_api.get_inventory(user))
            # GET /api/agent/workers
            if len(parts) == 2 and parts[1] == "workers" and method == "GET":
                return self.send_json(200, agent_api.list_workers(user))
            # POST /api/agent/projects: Fleet starts a project (new card + plan run)
            if len(parts) == 2 and parts[1] == "projects" and method == "POST":
                return self.send_json(201, agent_api.create_project(user, parse_json_body(self)))
            # POST /api/agent/answers: the user answered the AI in a chat app (via Fleet)
            if len(parts) == 2 and parts[1] == "answers" and method == "POST":
                return self.send_json(200, agent_api.answer_from_channel(user, parse_json_body(self)))
            # POST /api/agent/claim  (called by worker/worker.py)
            if len(parts) == 2 and parts[1] == "claim" and method == "POST":
                return self.send_json(200, agent_api.claim_run(user, parse_json_body(self)))
            # POST /api/agent/runs/<id>/{log,heartbeat,complete,fail}
            if len(parts) == 4 and parts[1] == "runs" and method == "POST":
                run_id = int(parts[2])
                handlers = {
                    "log": agent_api.append_logs,
                    "heartbeat": agent_api.heartbeat,
                    "complete": agent_api.complete_run,
                    "fail": agent_api.fail_run,
                    "ask": agent_api.ask_run,
                    "comment": agent_api.comment_run,
                    "wait-quota": agent_api.wait_quota_run,
                    "plan": agent_api.submit_plan,
                }
                if parts[3] in handlers:
                    return self.send_json(200, handlers[parts[3]](user, run_id, parse_json_body(self)))

        self.send_json(404, {"error": "Endpoint not found"})


def run_server(host="0.0.0.0", port=PORT):
    init_pool()
    server = ThreadingHTTPServer((host, port), KanbanHandler)
    server.daemon_threads = True
    server.allow_reuse_address = True
    print(f"[kanban-server] Running on http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[kanban-server] Shutting down...")
    finally:
        server.server_close()


if __name__ == "__main__":
    run_server()
