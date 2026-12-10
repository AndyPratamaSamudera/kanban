#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Authentication module for Kanban Platform (PostgreSQL).
Features:
- Register with OTP verification via email API (Anti-DDoS pending table)
- PBKDF2-HMAC-SHA256 password hashing (120,000 iterations)
- Login session via 64-char Bearer tokens (30 days validity)
- API key generation and revocation for AI / MCP integration
- Forgot / Reset password with OTP
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

from server.db import execute, query, transaction

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_env(path):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                k, v = k.strip(), v.strip()
                if k and k not in os.environ:
                    os.environ[k] = v


load_env(os.path.join(BASE_DIR, ".env"))

EMAIL_API_URL = os.environ.get("EMAIL_API_URL", "http://localhost:8080/send-email")
EMAIL_ACCESS_CODE = os.environ.get("EMAIL_ACCESS_CODE", "")
EMAIL_SENDER = os.environ.get("EMAIL_SENDER", "")
EMAIL_SENDER_PASSWORD = os.environ.get("EMAIL_SENDER_PASSWORD", "").replace(" ", "")
OTP_EXPIRY_MINUTES = int(os.environ.get("OTP_EXPIRY_MINUTES", "15"))
JWT_SECRET = os.environ.get("JWT_SECRET", "dev-secret-change-me")

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
NAME_RE = re.compile(r"^.{2,60}$")
PASSWORD_MIN = 8
PBKDF2_ITERATIONS = 120_000
MAX_REGISTRATIONS_PER_IP = 10


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2${PBKDF2_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        if stored.startswith("$2b$") or stored.startswith("$2a$"):
            # Fallback bcrypt format if legacy
            return False
        algo, iters, salt_hex, dk_hex = stored.split("$")
        if algo != "pbkdf2":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), bytes.fromhex(salt_hex), int(iters)
        )
        return hmac.compare_digest(dk.hex(), dk_hex)
    except Exception:
        return False


def sha256_hex(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def gen_token() -> str:
    return secrets.token_hex(32)


def _token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_session(user_id, days=30):
    """A sign-in of its own: other browsers and devices stay signed in."""
    token = gen_token()
    execute("DELETE FROM user_sessions WHERE user_id = %s AND expires_at < NOW();", (user_id,))
    execute(
        "INSERT INTO user_sessions (user_id, token_hash, expires_at) VALUES (%s, %s, %s);",
        (user_id, _token_hash(token), datetime.now(timezone.utc) + timedelta(days=days)),
    )
    return token


def gen_otp() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def send_email(to: str, subject: str, html_body: str) -> bool:
    if not (EMAIL_ACCESS_CODE and EMAIL_SENDER and EMAIL_SENDER_PASSWORD):
        print("[email] SKIP: EMAIL_* settings missing in .env")
        return False
    fields = {
        "accessCode": EMAIL_ACCESS_CODE,
        "emailSender": EMAIL_SENDER,
        "senderPassword": EMAIL_SENDER_PASSWORD,
        "emailRecipient": to,
        "subject": subject,
        "body": html_body,
    }
    boundary = uuid.uuid4().hex
    parts = []
    for k, v in fields.items():
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n"
        )
    parts.append(f"--{boundary}--\r\n")
    body = "".join(parts).encode()

    req = urllib.request.Request(
        EMAIL_API_URL,
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            ok = bool(data.get("is_success"))
            print(f"[email] to={to} ok={ok} msg={data.get('message')}")
            return ok
    except Exception as exc:
        print(f"[email] ERROR to={to}: {exc}")
        return False


def otp_email_html(name: str, code: str, purpose: str, minutes: int) -> str:
    return f"""<html><body style="font-family:Arial,sans-serif;background:#101214;padding:24px">
  <div style="max-width:480px;margin:auto;background:#17191d;border-radius:12px;padding:28px;color:#e8eaed">
    <h2 style="color:#6366f1;margin-top:0">Kanban Platform</h2>
    <p>Hi <b>{name}</b>,</p>
    <p>Your {purpose} code:</p>
    <p style="font-size:32px;letter-spacing:8px;font-weight:bold;color:#818cf8;margin:18px 0">{code}</p>
    <p>The code is valid for <b>{minutes} minutes</b>. Do not share it with anyone.</p>
    <p style="color:#8b9198;font-size:12px;margin-top:24px">If you did not ask for this code, ignore this email.</p>
  </div>
</body></html>"""


def get_authenticated_user(auth_header):
    if not auth_header or not auth_header.startswith("Bearer "):
        raise ApiError(401, "Token missing")
    token = auth_header[7:].strip()
    if token.startswith("kwt_"):
        # Worker token: only valid for the AI worker protocol (enforced in app.py)
        row = query(
            """SELECT u.id, u.name, u.email, u.image, wt.id AS worker_token_id, wt.workspace_id
               FROM worker_tokens wt JOIN users u ON u.id = wt.user_id
               WHERE wt.token_hash = %s AND wt.revoked_at IS NULL;""",
            (hashlib.sha256(token.encode("utf-8")).hexdigest(),),
            one=True,
        )
        if not row:
            raise ApiError(401, "Worker token invalid or revoked")
        execute(
            "UPDATE worker_tokens SET last_used_at = NOW() WHERE id = %s AND (last_used_at IS NULL OR last_used_at < NOW() - INTERVAL '1 minute');",
            (row["worker_token_id"],),
        )
        row["scope"] = "worker"
        return row
    user = query(
        """SELECT u.id, u.name, u.email, u.image, u.api_key, u.last_login_at, u.created_at
           FROM user_sessions s JOIN users u ON u.id = s.user_id
           WHERE s.token_hash = %s AND s.expires_at > NOW();""",
        (_token_hash(token),),
        one=True,
    )
    if not user:
        # Sign-ins from before sessions existed
        user = query(
            """SELECT id, name, email, image, api_key, last_login_at, created_at
               FROM users
               WHERE access_token = %s
                 AND (access_token_expires_at IS NULL OR access_token_expires_at > NOW());""",
            (token,),
            one=True,
        )
    if not user:
        # Long-lived API key (used by MCP server & AI workers on other machines)
        user = query(
            """SELECT id, name, email, image, api_key, last_login_at, created_at
               FROM users WHERE api_key = %s;""",
            (token,),
            one=True,
        )
    if not user:
        raise ApiError(401, "Token invalid or expired")
    return user


def check_unique_name_email(name, email, pending_email=None):
    row = query(
        "SELECT name, email FROM users WHERE name = %s OR email = %s;",
        (name, email),
        one=True,
    )
    if row:
        if row["name"] == name:
            raise ApiError(409, "Name already taken")
        raise ApiError(409, "Email already registered")
    row = query(
        """SELECT id FROM user_registrations
           WHERE email = %s AND is_verified = FALSE AND email <> COALESCE(%s, '');""",
        (email, pending_email),
        one=True,
    )
    if row:
        raise ApiError(409, "A registration is already pending for this email")


def handle_register(body, client_ip):
    name = str(body.get("name", "")).strip()
    email = str(body.get("email", "")).strip().lower()
    password = str(body.get("password", ""))
    image = str(body.get("image") or "").strip() or None

    if not NAME_RE.match(name):
        raise ApiError(400, "Name must be 2-60 characters")
    if not EMAIL_RE.match(email):
        raise ApiError(400, "Invalid email format")
    if len(password) < PASSWORD_MIN:
        raise ApiError(400, f"Password must be at least {PASSWORD_MIN} characters")

    # A pending email may register again (data and OTP are overwritten by the upsert).
    check_unique_name_email(name, email, pending_email=email)

    otp = gen_otp()
    otp_hash = sha256_hex(otp + JWT_SECRET)
    expires = datetime.now(timezone.utc) + timedelta(minutes=OTP_EXPIRY_MINUTES)

    execute(
        """INSERT INTO user_registrations
           (name, email, password_hash, image, otp_code_hash, otp_expires_at, ip_address)
           VALUES (%s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (email) DO UPDATE SET
               name = EXCLUDED.name,
               password_hash = EXCLUDED.password_hash,
               image = EXCLUDED.image,
               otp_code_hash = EXCLUDED.otp_code_hash,
               otp_expires_at = EXCLUDED.otp_expires_at,
               otp_attempts = 0,
               is_verified = FALSE;""",
        (name, email, hash_password(password), image, otp_hash, expires, client_ip),
    )

    sent = send_email(
        email,
        "Kanban verification code",
        otp_email_html(name, otp, "account verification", OTP_EXPIRY_MINUTES),
    )
    print(f"[otp] register {email}: OTP={otp} (sent={sent})")
    return {
        "message": "OTP code sent to your email",
        "expires_in_minutes": OTP_EXPIRY_MINUTES,
    }


def handle_resend_otp(body):
    email = str(body.get("email", "")).strip().lower()
    if not EMAIL_RE.match(email):
        raise ApiError(400, "Invalid email format")

    reg = query(
        "SELECT id, name FROM user_registrations WHERE email = %s AND is_verified = FALSE;",
        (email,),
        one=True,
    )
    if not reg:
        raise ApiError(404, "Registration not found or already verified")

    otp = gen_otp()
    expires = datetime.now(timezone.utc) + timedelta(minutes=OTP_EXPIRY_MINUTES)
    execute(
        """UPDATE user_registrations
           SET otp_code_hash = %s, otp_expires_at = %s, otp_attempts = 0
           WHERE id = %s;""",
        (sha256_hex(otp + JWT_SECRET), expires, reg["id"]),
    )

    sent = send_email(
        email,
        "Kanban verification code",
        otp_email_html(reg["name"], otp, "account verification", OTP_EXPIRY_MINUTES),
    )
    print(f"[otp] resend {email}: OTP={otp} (sent={sent})")
    if not sent:
        raise ApiError(502, "Could not send the OTP email. Try again later.")
    return {
        "message": "New OTP code sent to your email",
        "expires_in_minutes": OTP_EXPIRY_MINUTES,
    }


def handle_verify(body):
    email = str(body.get("email", "")).strip().lower()
    code = str(body.get("otp", "")).strip()

    reg = query(
        "SELECT * FROM user_registrations WHERE email = %s AND is_verified = FALSE;",
        (email,),
        one=True,
    )
    if not reg:
        raise ApiError(404, "Registration not found or already verified")
    if reg["otp_expires_at"] < datetime.now(timezone.utc):
        raise ApiError(400, "OTP expired. Request a new one.")
    if reg["otp_attempts"] >= 5:
        raise ApiError(429, "Too many OTP attempts. Request a new one.")

    if not hmac.compare_digest(reg["otp_code_hash"], sha256_hex(code + JWT_SECRET)):
        execute(
            "UPDATE user_registrations SET otp_attempts = otp_attempts + 1 WHERE id = %s;",
            (reg["id"],),
        )
        raise ApiError(400, "Wrong OTP")

    check_unique_name_email(reg["name"], reg["email"], pending_email=reg["email"])

    token = gen_token()
    exp = datetime.now(timezone.utc) + timedelta(days=30)

    cols = [
        ("Backlog", "backlog"),
        ("To Do", "to_do"),
        ("In Progress", "in_progress"),
        ("Code Review", "review"),
        ("UI Review", "review"),
        ("Functional Test", "review"),
        ("Done", "done"),
    ]

    # One transaction: a failure leaves no account without its own workspace and board.
    # Every account gets a private workspace with itself as the only member: no invites,
    # no teams, and accounts are never merged into one board.
    with transaction() as cur:
        cur.execute(
            """INSERT INTO users (name, email, password_hash, image, email_verified_at, access_token, access_token_expires_at)
               VALUES (%s, %s, %s, %s, NOW(), %s, %s)
               RETURNING id, name, email, image, api_key;""",
            (reg["name"], reg["email"], reg["password_hash"], reg["image"], token, exp),
        )
        user_row = dict(cur.fetchone())
        user_id = user_row["id"]

        cur.execute(
            "UPDATE user_registrations SET is_verified = TRUE, otp_attempts = 0 WHERE id = %s;",
            (reg["id"],),
        )

        # Initialize the account's own Workspace, Project, Board, and Columns
        cur.execute(
            """INSERT INTO workspaces (name, slug, owner_id)
               VALUES (%s, %s, %s) RETURNING id;""",
            (f"{reg['name']}'s Workspace", f"ws-{user_id}", user_id),
        )
        ws_id = cur.fetchone()["id"]
        cur.execute(
            """INSERT INTO workspace_members (workspace_id, user_id, role)
               VALUES (%s, %s, 'owner');""",
            (ws_id, user_id),
        )
        cur.execute(
            """INSERT INTO projects (workspace_id, name, key, description)
               VALUES (%s, 'My Project', 'KAN', 'Default Project') RETURNING id;""",
            (ws_id,),
        )
        proj_id = cur.fetchone()["id"]
        cur.execute(
            """INSERT INTO boards (workspace_id, project_id, name, position)
               VALUES (%s, %s, 'Main Board', 0) RETURNING id;""",
            (ws_id, proj_id),
        )
        board_id = cur.fetchone()["id"]
        for idx, (col_name, cat) in enumerate(cols):
            cur.execute(
                """INSERT INTO board_columns (board_id, name, position, category)
                   VALUES (%s, %s, %s, %s);""",
                (board_id, col_name, idx, cat),
            )

    return {"token": token, "user": user_row}


RESET_COOLDOWN_SECONDS = 60
RESET_MAX_PER_HOUR = 5
RESET_SENT_MESSAGE = "If an account uses this email, a reset code is on its way."


def handle_forgot(body, client_ip):
    """Email a reset code. The answer is the same whether or not the email has an account."""
    email = str(body.get("email", "")).strip().lower()
    if not EMAIL_RE.match(email):
        raise ApiError(400, "Invalid email format")

    execute("DELETE FROM user_password_reset_requests WHERE created_at < NOW() - INTERVAL '1 day';")
    reply = {"message": RESET_SENT_MESSAGE, "expires_in_minutes": OTP_EXPIRY_MINUTES}

    user = query("SELECT id, name FROM users WHERE LOWER(email) = %s;", (email,), one=True)
    if not user:
        return reply

    recent = query(
        """SELECT COUNT(*) AS n,
                  COALESCE(MAX(created_at) > NOW() - make_interval(secs => %s), FALSE) AS too_soon
           FROM user_password_reset_requests
           WHERE user_id = %s AND created_at > NOW() - INTERVAL '1 hour';""",
        (RESET_COOLDOWN_SECONDS, user["id"]),
        one=True,
    )
    if recent and recent["too_soon"]:
        raise ApiError(429, "A code was just sent. Wait a minute before asking for another.")
    if recent and recent["n"] >= RESET_MAX_PER_HOUR:
        raise ApiError(429, "Too many reset codes. Try again in an hour.")

    otp = gen_otp()
    expires = datetime.now(timezone.utc) + timedelta(minutes=OTP_EXPIRY_MINUTES)
    with transaction() as cur:
        # Only the newest code works.
        cur.execute(
            "UPDATE user_password_reset_requests SET is_used = TRUE, updated_at = NOW() WHERE user_id = %s AND is_used = FALSE;",
            (user["id"],),
        )
        cur.execute(
            """INSERT INTO user_password_reset_requests
               (user_id, email, otp_code_hash, otp_expires_at, ip_address)
               VALUES (%s, %s, %s, %s, %s);""",
            (user["id"], email, sha256_hex(otp + JWT_SECRET), expires, client_ip),
        )

    sent = send_email(
        email,
        "Kanban password reset code",
        otp_email_html(user["name"], otp, "password reset", OTP_EXPIRY_MINUTES),
    )
    print(f"[otp] password reset for user {user['id']} (sent={sent})")
    if not sent:
        raise ApiError(502, "Could not send the email. Try again later.")
    return reply


def handle_reset(body):
    """Check the reset code, set the new password, sign out every other browser and sign in here."""
    email = str(body.get("email", "")).strip().lower()
    code = str(body.get("otp", "")).strip()
    password = str(body.get("password", ""))
    if len(password) < PASSWORD_MIN:
        raise ApiError(400, f"Password must be at least {PASSWORD_MIN} characters")

    req = query(
        """SELECT * FROM user_password_reset_requests
           WHERE email = %s AND is_used = FALSE AND user_id IS NOT NULL
           ORDER BY created_at DESC LIMIT 1;""",
        (email,),
        one=True,
    )
    if not req:
        raise ApiError(400, "No reset code was requested for this email, or it was already used.")
    if req["otp_expires_at"] < datetime.now(timezone.utc):
        raise ApiError(400, "Code expired. Request a new one.")
    if req["otp_attempts"] >= 5:
        raise ApiError(429, "Too many wrong codes. Request a new one.")
    if not hmac.compare_digest(req["otp_code_hash"], sha256_hex(code + JWT_SECRET)):
        execute(
            "UPDATE user_password_reset_requests SET otp_attempts = otp_attempts + 1, updated_at = NOW() WHERE id = %s;",
            (req["id"],),
        )
        raise ApiError(400, "Wrong code")

    with transaction() as cur:
        cur.execute(
            "UPDATE user_password_reset_requests SET is_used = TRUE, updated_at = NOW() WHERE user_id = %s AND is_used = FALSE;",
            (req["user_id"],),
        )
        cur.execute(
            """UPDATE users SET password_hash = %s, access_token = NULL, access_token_expires_at = NULL
               WHERE id = %s;""",
            (hash_password(password), req["user_id"]),
        )
        # Whoever knew the old password is signed out everywhere.
        cur.execute("DELETE FROM user_sessions WHERE user_id = %s;", (req["user_id"],))

    return handle_login({"login": email, "password": password})


def handle_login(body):
    ident = str(body.get("login", body.get("nameOrEmail", body.get("email", "")))).strip().lower()
    password = str(body.get("password", ""))

    user = query(
        "SELECT * FROM users WHERE LOWER(email) = %s OR LOWER(name) = %s;",
        (ident, ident),
        one=True,
    )
    if not user or not verify_password(password, user["password_hash"]):
        raise ApiError(401, "Wrong email/name or password")

    token = new_session(user["id"])
    execute("UPDATE users SET last_login_at = NOW() WHERE id = %s;", (user["id"],))

    safe_user = {
        "id": user["id"],
        "name": user["name"],
        "email": user["email"],
        "image": user["image"],
        "api_key": user["api_key"],
    }
    return {"token": token, "user": safe_user}


def handle_logout(user, auth_header=""):
    """Signs out this browser only; other sign-ins of the account stay."""
    token = auth_header[7:].strip() if auth_header.startswith("Bearer ") else ""
    if token:
        execute("DELETE FROM user_sessions WHERE token_hash = %s;", (_token_hash(token),))
        execute(
            "UPDATE users SET access_token = NULL, access_token_expires_at = NULL WHERE id = %s AND access_token = %s;",
            (user["id"], token),
        )
    return {"message": "Logged out"}


def handle_api_key(user, body):
    if body.get("action") == "revoke":
        execute("UPDATE users SET api_key = NULL WHERE id = %s;", (user["id"],))
        return {"message": "API key revoked"}
    api_key = gen_token()
    execute("UPDATE users SET api_key = %s WHERE id = %s;", (api_key, user["id"]))
    return {"api_key": api_key}
