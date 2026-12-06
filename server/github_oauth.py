#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
"Login with GitHub" (OAuth App, web redirect flow).

  1. Browser: POST /api/github/oauth-start  -> {url}; browser navigates to github.com
  2. User approves -> GitHub redirects to GITHUB_REDIRECT_URI (/api/github/callback?code&state)
  3. We exchange code for a token, store it encrypted in github_accounts, redirect to /?github=connected
  4. UI lists the repos of each account (GET /api/github/available-repos?account=<id>).
  5. Workers receive the token of the account linked to the repo (github_repos.account_id).

A user can connect several GitHub accounts; each is a row in github_accounts.
"""

import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from server.agent_api import decrypt_token, encrypt_token
from server.auth_api import ApiError
from server.db import execute, query

CLIENT_ID = os.environ.get("GITHUB_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("GITHUB_CLIENT_SECRET", "")
REDIRECT_URI = os.environ.get("GITHUB_REDIRECT_URI", "")
SCOPES = os.environ.get("GITHUB_OAUTH_SCOPES", "repo read:user")

_STATE_TTL = 600
_states = {}  # state -> (user_id, expires_at)
_states_lock = threading.Lock()


def _configured():
    return bool(CLIENT_ID and CLIENT_SECRET)


def _redirect_uri(host_header):
    if REDIRECT_URI:
        return REDIRECT_URI
    return f"http://{host_header}/api/github/callback"


def _http(method, url, token=None, data=None, basic=None, accept="application/vnd.github+json"):
    headers = {"Accept": accept, "User-Agent": "kanban-platform"}
    body = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if basic:
        import base64

        headers["Authorization"] = "Basic " + base64.b64encode(f"{basic[0]}:{basic[1]}".encode()).decode()
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read().decode("utf-8")
            return json.loads(raw) if raw else None, r.headers
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        if e.code == 401:
            raise ApiError(401, "GitHub token is no longer valid. Log in with GitHub again")
        raise ApiError(502, f"GitHub {e.code}: {detail}")


def accounts_for(user_id):
    return query("SELECT * FROM github_accounts WHERE user_id = %s ORDER BY created_at, id;", (user_id,))


def _account(user, account_id=None):
    """One of the user's accounts: the given id, else the first one."""
    if account_id:
        acc = query(
            "SELECT * FROM github_accounts WHERE id = %s AND user_id = %s;", (int(account_id), user["id"]), one=True
        )
        if not acc:
            raise ApiError(404, "GitHub account not found")
        return acc
    accs = accounts_for(user["id"])
    if not accs:
        raise ApiError(400, "Log in with GitHub first")
    return accs[0]


def account_token_for(user_id, workspace_id, owner=None, account_id=None):
    """Token for a worker job, most specific first:
    the repo's own account, then an account named like the repo owner (the run creator's, then the
    workspace's), then any account of the run creator, then the newest account in the workspace."""
    acc = None
    if account_id:
        acc = query(
            "SELECT * FROM github_accounts WHERE id = %s AND workspace_id = %s;", (account_id, workspace_id), one=True
        )
    if not acc and owner:
        acc = query(
            """SELECT * FROM github_accounts WHERE workspace_id = %s AND LOWER(github_login) = LOWER(%s)
               ORDER BY (user_id = %s) DESC, updated_at DESC LIMIT 1;""",
            (workspace_id, owner, user_id or 0),
            one=True,
        )
    if not acc and user_id:
        acc = query(
            "SELECT * FROM github_accounts WHERE user_id = %s ORDER BY updated_at DESC LIMIT 1;", (user_id,), one=True
        )
    if not acc:
        acc = query(
            "SELECT * FROM github_accounts WHERE workspace_id = %s ORDER BY updated_at DESC LIMIT 1;",
            (workspace_id,),
            one=True,
        )
    return decrypt_token(acc["token_encrypted"]) if acc else None


def workspace_has_account(workspace_id):
    return bool(query("SELECT 1 AS x FROM github_accounts WHERE workspace_id = %s LIMIT 1;", (workspace_id,), one=True))


def account_in_workspace(account_id, workspace_id):
    return bool(
        query(
            "SELECT 1 AS x FROM github_accounts WHERE id = %s AND workspace_id = %s;", (account_id, workspace_id), one=True
        )
    )


# ----------------------------------------------------------------------------
# Endpoints
# ----------------------------------------------------------------------------
def _public_account(a):
    return {"id": a["id"], "login": a["github_login"], "avatar_url": a["avatar_url"], "scopes": a["scopes"]}


def status(user):
    accs = [_public_account(a) for a in accounts_for(user["id"])]
    first = accs[0] if accs else {}
    return {
        "configured": _configured(),
        "connected": bool(accs),
        "accounts": accs,
        # first account, for older clients
        "login": first.get("login"),
        "avatar_url": first.get("avatar_url"),
        "scopes": first.get("scopes"),
    }


def start(user, host_header):
    if not _configured():
        raise ApiError(400, "GITHUB_CLIENT_ID / GITHUB_CLIENT_SECRET are not set in .env")
    state = secrets.token_urlsafe(24)
    now = time.time()
    with _states_lock:
        for k in [k for k, v in _states.items() if v[1] < now]:
            del _states[k]
        _states[state] = (user["id"], now + _STATE_TTL)
    params = {
        "client_id": CLIENT_ID,
        "redirect_uri": _redirect_uri(host_header),
        "scope": SCOPES,
        "state": state,
        "allow_signup": "false",
    }
    if accounts_for(user["id"]):
        # Adding another account: let GitHub show its account picker instead of reusing the session.
        params["prompt"] = "select_account"
    return {"url": "https://github.com/login/oauth/authorize?" + urllib.parse.urlencode(params)}


def callback(query_str, host_header):
    """Public endpoint hit by the browser after GitHub approval. Returns a redirect path."""
    qs = urllib.parse.parse_qs(query_str)
    if qs.get("error"):
        return "/?github=" + urllib.parse.quote(qs["error"][0])
    code = (qs.get("code") or [""])[0]
    state = (qs.get("state") or [""])[0]
    with _states_lock:
        entry = _states.pop(state, None)
    if not entry or entry[1] < time.time() or not code:
        return "/?github=invalid_state"
    user_id = entry[0]

    token_resp, _ = _http(
        "POST",
        "https://github.com/login/oauth/access_token",
        data={
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "code": code,
            "redirect_uri": _redirect_uri(host_header),
        },
        accept="application/json",
    )
    token = (token_resp or {}).get("access_token")
    if not token:
        return "/?github=" + urllib.parse.quote((token_resp or {}).get("error", "token_exchange_failed"))

    gh_user, headers = _http("GET", "https://api.github.com/user", token=token)
    scopes = headers.get("X-OAuth-Scopes", "")

    from server.kanban_api import get_user_workspace

    ws = get_user_workspace(user_id)
    existed = query(
        "SELECT 1 AS x FROM github_accounts WHERE user_id = %s AND github_id = %s;", (user_id, gh_user["id"]), one=True
    )
    execute(
        """INSERT INTO github_accounts (user_id, workspace_id, github_id, github_login, avatar_url, token_encrypted, scopes)
           VALUES (%s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (user_id, github_id) DO UPDATE SET
             workspace_id = EXCLUDED.workspace_id, github_login = EXCLUDED.github_login,
             avatar_url = EXCLUDED.avatar_url, token_encrypted = EXCLUDED.token_encrypted,
             scopes = EXCLUDED.scopes, updated_at = NOW();""",
        (user_id, ws["id"], gh_user["id"], gh_user["login"], gh_user.get("avatar_url"), encrypt_token(token), scopes),
    )
    result = "refreshed" if existed else "connected"
    return f"/?github={result}&login=" + urllib.parse.quote(gh_user["login"])


def disconnect(user, account_id=None):
    """Remove one account (or all of the user's accounts when no id is given)."""
    accs = [_account(user, account_id)] if account_id else accounts_for(user["id"])
    if not accs:
        return {"message": "No GitHub account connected"}
    for acc in accs:
        if _configured():
            try:  # revoke the grant on GitHub too (best effort)
                _http(
                    "DELETE",
                    f"https://api.github.com/applications/{CLIENT_ID}/grant",
                    data={"access_token": decrypt_token(acc["token_encrypted"])},
                    basic=(CLIENT_ID, CLIENT_SECRET),
                )
            except Exception as e:
                print(f"[github] revoke failed: {e}")
        execute("DELETE FROM github_accounts WHERE id = %s;", (acc["id"],))
    if len(accs) == 1:
        return {"message": f"Disconnected @{accs[0]['github_login']}"}
    return {"message": "All GitHub accounts disconnected"}


def available_repos(user, query_str):
    """Repos one account can see: GET /api/github/available-repos?account=<id>&page=N"""
    qs = urllib.parse.parse_qs(query_str)
    acc = _account(user, (qs.get("account") or [None])[0])
    token = decrypt_token(acc["token_encrypted"])
    page = max(1, int((qs.get("page") or ["1"])[0]))
    data, headers = _http(
        "GET",
        "https://api.github.com/user/repos?"
        + urllib.parse.urlencode({
            "per_page": 100, "page": page, "sort": "pushed",
            "affiliation": "owner,collaborator,organization_member",
        }),
        token=token,
    )
    repos = [
        {
            "full_name": r["full_name"],
            "default_branch": r.get("default_branch") or "main",
            "private": r.get("private", False),
            "description": r.get("description") or "",
            "can_push": bool((r.get("permissions") or {}).get("push")),
            "pushed_at": r.get("pushed_at"),
            "account_id": acc["id"],
            "account_login": acc["github_login"],
        }
        for r in (data or [])
    ]
    return {"repos": repos, "page": page, "has_more": 'rel="next"' in (headers.get("Link") or "")}


def _token_for_repo(user, owner, account_id=None):
    """The account to read a repo with: the one asked for, else one named like the owner, else the first."""
    if account_id:
        return _account(user, account_id)
    accs = accounts_for(user["id"])
    if not accs:
        raise ApiError(400, "Log in with GitHub first")
    for a in accs:
        if a["github_login"].lower() == owner.lower():
            return a
    return accs[0]


def repo_branches(user, query_str):
    """Branches of one repo: GET /api/github/branches?repo=owner/name[&account=<id>]"""
    qs = urllib.parse.parse_qs(query_str)
    full = (qs.get("repo") or [""])[0].strip()
    if full.count("/") != 1 or not all(full.split("/")):
        raise ApiError(400, "The repo parameter must be owner/name")
    acc = _token_for_repo(user, full.split("/")[0], (qs.get("account") or [None])[0])
    token = decrypt_token(acc["token_encrypted"])
    owner, name = (urllib.parse.quote(x, safe="") for x in full.split("/"))
    info, _ = _http("GET", f"https://api.github.com/repos/{owner}/{name}", token=token)
    branches, page = [], 1
    while page <= 10:  # up to 1000 branches
        data, headers = _http(
            "GET", f"https://api.github.com/repos/{owner}/{name}/branches?per_page=100&page={page}", token=token
        )
        branches += [b["name"] for b in (data or [])]
        if 'rel="next"' not in (headers.get("Link") or ""):
            break
        page += 1
    default = (info or {}).get("default_branch") or "main"
    branches.sort(key=lambda b: (b != default, b.lower()))
    return {"repo": full, "default_branch": default, "branches": branches}
