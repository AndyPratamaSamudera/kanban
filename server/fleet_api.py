"""Fleet hub link: "Sign in with Kanban" and the Connect button.

Flow (like OAuth, for the one Fleet hub this Kanban trusts, set in FLEET_URL):
1. Fleet sends the browser to /?fleet_authorize=1&state=..&redirect_uri=..
2. The signed-in user allows it; the page calls POST /api/fleet/codes and the
   browser goes back to Fleet with a one-time code (valid 2 minutes).
3. Fleet calls POST /api/fleet/exchange with FLEET_HUB_SECRET and gets the
   account's identity and, when it asks, a worker token for that account's own
   board. Every account is its own Fleet tenant: nothing is shared or merged.
"""

import hashlib
import hmac
import os
import re
import secrets

from server.auth_api import ApiError
from server.db import query, transaction

FLEET_URL = os.environ.get("FLEET_URL", "").strip().rstrip("/")
FLEET_HUB_SECRET = os.environ.get("FLEET_HUB_SECRET", "").strip()
CODE_TTL_MINUTES = 2
FLEET_TOKEN_NAME = "Fleet hub"
STATE_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")


def _sha(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _callback_uri():
    return FLEET_URL + "/auth/callback"


def configured():
    return bool(FLEET_URL and FLEET_HUB_SECRET)


def _workspace_id(user_id):
    row = query("SELECT workspace_id FROM workspace_members WHERE user_id = %s ORDER BY id LIMIT 1;", (user_id,), one=True)
    if not row:
        raise ApiError(404, "This account has no board yet")
    return row["workspace_id"]


def status(user):
    """What the GitHub & AI menu shows about Fleet."""
    if not configured():
        return {"configured": False}
    tok = query(
        """SELECT created_at, last_used_at FROM worker_tokens
           WHERE user_id = %s AND kind = 'fleet' AND revoked_at IS NULL
           ORDER BY id DESC LIMIT 1;""",
        (user["id"],),
        one=True,
    )
    return {
        "configured": True,
        "url": FLEET_URL,
        "connected": bool(tok),
        "connected_at": tok["created_at"] if tok else None,
        "last_used_at": tok["last_used_at"] if tok else None,
    }


def create_code(user, body):
    """The signed-in user allowed Fleet: issue a one-time code for its callback."""
    if not configured():
        raise ApiError(503, "Fleet is not set up on this Kanban (FLEET_URL, FLEET_HUB_SECRET)")
    redirect_uri = str(body.get("redirect_uri") or "").strip()
    state = str(body.get("state") or "").strip()
    if not hmac.compare_digest(redirect_uri, _callback_uri()):
        raise ApiError(400, "Unknown Fleet address")
    if not STATE_RE.match(state):
        raise ApiError(400, "Invalid sign-in request, start again from Fleet")
    code = secrets.token_urlsafe(32)
    query(
        """INSERT INTO fleet_auth_codes (code_hash, user_id, workspace_id, redirect_uri, expires_at)
           VALUES (%s, %s, %s, %s, NOW() + make_interval(mins => %s)) RETURNING id;""",
        (_sha(code), user["id"], _workspace_id(user["id"]), redirect_uri, CODE_TTL_MINUTES),
        one=True,
        commit=True,
    )
    sep = "&" if "?" in redirect_uri else "?"
    return {"redirect": f"{redirect_uri}{sep}code={code}&state={state}"}


def _hub_authorized(auth_header):
    tok = (auth_header or "").removeprefix("Bearer ").strip()
    return configured() and tok and hmac.compare_digest(tok, FLEET_HUB_SECRET)


def exchange(auth_header, body):
    """Fleet trades a code for the account's identity (and a worker token on request)."""
    if not _hub_authorized(auth_header):
        raise ApiError(401, "Invalid Fleet hub secret")
    code = str(body.get("code") or "")
    redirect_uri = str(body.get("redirect_uri") or "")
    want_token = bool(body.get("want_token"))
    with transaction() as cur:
        cur.execute(
            """UPDATE fleet_auth_codes SET used_at = NOW()
               WHERE code_hash = %s AND used_at IS NULL AND expires_at > NOW()
               RETURNING user_id, workspace_id, redirect_uri;""",
            (_sha(code),),
        )
        row = cur.fetchone()
        if not row or not hmac.compare_digest(row["redirect_uri"], redirect_uri):
            raise ApiError(400, "Code invalid, used or expired")
        cur.execute("SELECT id, name, email, image FROM users WHERE id = %s;", (row["user_id"],))
        user = dict(cur.fetchone())
        out = {"user": user, "workspace_id": row["workspace_id"]}
        if want_token:
            # One Fleet token per account: connecting again replaces the old one.
            cur.execute(
                """UPDATE worker_tokens SET revoked_at = NOW()
                   WHERE user_id = %s AND kind = 'fleet' AND revoked_at IS NULL;""",
                (user["id"],),
            )
            token = "kwt_" + secrets.token_hex(24)
            cur.execute(
                """INSERT INTO worker_tokens (workspace_id, user_id, name, token_hash, token_prefix, kind)
                   VALUES (%s, %s, %s, %s, %s, 'fleet');""",
                (row["workspace_id"], user["id"], FLEET_TOKEN_NAME, _sha(token), token[:12]),
            )
            out["worker_token"] = token
        cur.execute("DELETE FROM fleet_auth_codes WHERE expires_at < NOW() - INTERVAL '1 day';")
    return out


def disconnect(user):
    """Stop Fleet working on this account's board: revoke its Fleet tokens."""
    query(
        """UPDATE worker_tokens SET revoked_at = NOW()
           WHERE user_id = %s AND kind = 'fleet' AND revoked_at IS NULL RETURNING id;""",
        (user["id"],),
        commit=True,
    )
    return {"ok": True}


def whoami(worker):
    """The account behind a worker token (Fleet learns which account its owner token belongs to)."""
    return {
        "user": {"id": worker["id"], "name": worker["name"], "email": worker["email"], "image": worker.get("image")},
        "workspace_id": worker["workspace_id"],
    }
