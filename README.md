# AI-Powered Kanban Platform

A modern AI-powered Kanban platform built on **PostgreSQL + pgvector**, **Beacon (Frames storage)**, **MCP (Model Context Protocol)** and **GitHub**.

Inspired by the Jira workflow, but light, fast and out of the way.

---

## Features

- **PostgreSQL 15+ and pgvector**: a solid relational schema, an HNSW index for cosine vector search, and automatic versioned migrations.
- **Jira-style workflow**: 7 standard columns (*Backlog*, *To Do*, *In Progress*, *Code Review*, *UI Review*, *Functional Test*, *Done*) that you can configure.
- **Rich task cards**:
  - Automatic task keys (e.g. `KAN-1`, `KAN-2`).
  - Priority badges (`LOW`, `MEDIUM`, `HIGH`, `URGENT`).
  - Subtask progress (`☑ 2/3`).
  - Attachment count and image thumbnails.
  - GitHub branch indicator (`🌿 feat/KAN-2`).
  - AI work status (`🤖 IDLE`, `RUNNING`, `PR_CREATED`).
- **Full task detail modal**:
  - Title and description.
  - Acceptance criteria for you and the AI agent.
  - Interactive subtasks with inline checkboxes.
  - Attachment gallery: public image URLs and local uploads straight to **Beacon Frames Storage**.
  - Comment thread and live activity log.
- **Real-time sync, built in**:
  - The server streams each board's events to its browsers (`GET /api/events?board=<id>`, Server-Sent Events) over the same address as the app. Card moves, comments and AI updates show without reloading. Only the board's own account receives them, and no relay or extra port is needed. Behind a reverse proxy, the stream must not be buffered or compressed: Apache needs `ProxyPass /api/events http://127.0.0.1:8000/api/events flushpackets=on` above the main `ProxyPass /` line and `SetEnvIf Request_URI ^/api/events no-gzip=1`; nginx needs `proxy_buffering off` (the server also sends `X-Accel-Buffering: no`).
- **DB-backed MCP server**:
  - A stdio MCP server (`mcp_server.py`) connected directly to PostgreSQL, so AI coding assistants can run tools.
- **English UI with dark and light themes**, and a landing page at `/` when signed out.

---

## AI Worker: comment → In Progress → pull request

Like Jira + Claude, but using **free** AI (Ollama, OpenRouter `:free`, Gemini, Groq), and it can run on **many servers**.

1. Sidebar → **GitHub & AI** → **Login with GitHub**. Add more accounts (personal, work, organization) with **Add GitHub account**; GitHub shows an account picker. Repos from all accounts appear on the card, and the worker uses the token of the account that owns the repo.
2. On the card: pick a repo and base branch (loaded from the GitHub account), then write a comment `@ai <instruction>`.
3. Drag the card to the ⚡ AI column (default **In Progress**) → status `QUEUED`.
4. A worker (`worker/worker.py`, on any server) takes the job, runs **Aider** with providers in order (falling back on rate limits), pushes a branch `ai/KAN-x-...`, and opens a PR.
5. The card gets an AI comment with the PR link and moves to **Code Review**. The log shows live in the card detail.

```
Browser ─▶ API (move_task) ─▶ agent_runs (QUEUED) ◀─ claim (FOR UPDATE SKIP LOCKED) ─ worker@A / worker@B / worker@C ...
```

See [`worker/README.md`](worker/README.md) for worker setup and provider configuration.

### The AI asks, you answer

- When the AI needs a decision only you can make (for example, which payment gateway, or a credential),
  the run stops with status **Waiting for answer** (`WAITING_USER`). The question appears as an AI comment
  and in the card's AI panel. Work done so far is saved on the branch.
- **Reply with a comment** on that card. A new run starts with the question and your answer as context,
  and continues on the same branch.
- When every AI model is rate-limited, the run is requeued with status **Waiting for quota** (`WAITING_QUOTA`)
  and is picked up again after the wait time (`agent_runs.not_before`).

### AI plan, auto-merge, deploy (with Fleet)

- The **Plan with AI** button on a card (`POST /api/tasks/<id>/ai-plan`) creates a `kind=plan` run. Fleet
  splits the card into child cards with dependencies, and creates a new GitHub repo if the card has none.
- Child cards with no dependencies go straight to the AI column. The rest get status **Waiting on other cards** (`BLOCKED`)
  and start once every card they wait on is finished, meaning merged or moved to Done.
  The card detail shows "Starts after" and a "Plan" list.
- When Fleet uses auto-merge, `complete` can carry `merged`, `deploy_status` (`ok`/`failed`/`skipped`)
  and `deploy_url`. Merged cards move to Done (status **Merged**/**Deployed**). A failed deploy is
  rolled back to the old version, and the card stays in Code Review (**Deploy failed**).
- The older worker (`worker/worker.py`) only takes code runs. Fleet sends `kinds: ["code","plan"]` when claiming.
- **Several repositories and folders on one card.** The AI tab's **Code** list holds any mix of GitHub
  repositories (account, repository, source branch, branch name, target branch) and folders on the
  worker; rows can be added and removed (`PATCH /api/tasks/<id>` with `sources`, stored in
  `task_sources`). A code run claims them all (`run.sources`): Fleet puts them in one workspace, the AI
  changes them as one change, each repository gets its own branch and PR and each folder its own
  commit. Such runs are never merged automatically. **Deploy preview** starts one preview per source
  that can run (each folder, and each repository with an AI branch), each with its own link. The older
  worker only works on the first source.

### Fleet: sign in with Kanban

Set `FLEET_URL` (the Fleet hub's address) and `FLEET_HUB_SECRET` (the same value as in the hub's
`fleet.env`) in `.env`. **GitHub & AI** then shows a **Fleet** section: *Connect to Fleet* opens the
hub, Kanban asks you to allow it, and the hub gets a worker token for **your board only**. Every
account is its own Fleet tenant with its own servers; boards and servers are never shared or merged.
*Disconnect* revokes the token.

### Worker tokens

Sidebar → **GitHub & AI** → **Worker tokens** → *Create token*. A `kwt_…` token can only call the worker protocol
(`/api/agent/claim`, `/api/agent/runs/*`, `/api/agent/projects`, `/api/agent/answers`, `/api/agent/whoami`); it cannot read or change boards. Use it for
`worker/worker.py` or [Fleet](../fleet) instead of a user API key. Tokens can be revoked at any time.

More worker endpoints: `POST /api/agent/runs/<id>/ask` (`question`, `summary`), `/comment` (`content`),
`/wait-quota` (`retry_after_seconds`), `/plan` (`repo`, `tasks[]` with `ref`/`depends_on`, `fleet_meta`),
`POST /api/agent/projects` (`title`, `description`, `repo?`, `kind?`: a new card plus a plan run, or `kind: "code"` for a single task in a repo; used by the Fleet dashboard, CLI and schedules), and
`POST /api/agent/answers` (`task_key`, `text`, `source`): answers from Convera/Telegram/Discord are posted as a user comment, then the waiting run continues.

| File | Role |
|---|---|
| `server/agent_api.py` | AI run queue, column triggers, GitHub repos (encrypted tokens), worker protocol |
| `server/github_oauth.py` | Login with GitHub (OAuth App), account repo list, fallback token for workers |
| `migrations/003_github_oauth.sql` | `github_accounts` table (encrypted OAuth tokens) |
| `migrations/002_ai_worker.sql` | Queue columns, `agent_workers`, `board_columns.ai_trigger` |
| `migrations/005_agent_hitl.sql` | AI questions (`WAITING_USER`), requeue when quota runs out, `worker_tokens` |
| `migrations/006_agent_planner.sql` | `agent_runs.kind/merged/deploy_*`, `tasks.plan_parent_id/fleet_meta/deploy_url`, `task_dependencies` |
| `migrations/007_github_multi_account.sql` | Multiple GitHub accounts per user (`github_accounts.id`), `github_repos.account_id` |
| `worker/worker.py` | Worker: clone → aider → push → PR (stdlib + git + aider) |

---

## Components

| File / directory | Role |
|---|---|
| `index.html`, `styles.css`, `app.js` | Kanban UI (vanilla JS SPA, dark/light theme, Jira-style modal, drag and drop) |
| `run.py` | Server entry point (runs auto-migration, then the HTTP server). `db_server.py` is the old name and still works |
| `server/db.py` | PostgreSQL connection pooling (`ThreadedConnectionPool`) and transaction manager |
| `server/migrate.py` | Automatic migration runner, tracked in the `schema_migrations` table |
| `migrations/` | Ordered SQL DDL migration files (`001_initial_schema.sql`, and so on) |
| `server/beacon.py` | Beacon client for the Frames API (`port 9002`) |
| `server/events.py` | Live updates: in-process events streamed to browsers |
| `server/auth_api.py` | Authentication: email OTP sign-up (anti-DDoS), password reset by email code, PBKDF2 hashing, bearer tokens, API keys |
| `server/kanban_api.py` | Business logic for tasks, subtasks, attachments, comments, and event broadcast |
| `server/app.py` | Modular REST API HTTP server |
| `mcp_server.py` | PostgreSQL-backed MCP (Model Context Protocol) server for AI coding agents |
| `.env` / `.env.example` | Database, email and Beacon configuration |

---

## Setup and running

### 0. Requirements
Python 3.9+ with two modules: `psycopg2` (PostgreSQL) and `cryptography` (encrypts saved GitHub tokens).
```bash
sudo apt install python3-psycopg2 python3-cryptography
# or: pip install psycopg2-binary cryptography
```
`run.py` checks these on start and exits with the install command if one is missing.

### 1. Configure the database and Beacon
Make sure `.env` is set (see `.env.example`):
```ini
DB_HOST=your-db-host
DB_PORT=5432
DB_USER=kanban
DB_PASS=your_password
DB_NAME=kanban

BEACON_FRAMES_URL=http://your-beacon-host:9002
BEACON_FRAMES_INTERNAL_KEY=your_beacon_key
BEACON_APP_NAME=kanban

# Required: python3 -c 'import secrets;print(secrets.token_hex(32))'
JWT_SECRET=
```

### Attachment storage
Set `STORAGE_DIR` in `.env` (e.g. `/home/user/storage/kanban`) to keep uploaded files on disk, one folder
per card. The folder is created on the first upload; the user running Kanban must be able to write there.
Deleting an attachment or a card removes its files too. Without `STORAGE_DIR`, files go to Beacon Frames
(old behaviour; files there are not removed). Files are served through short-lived signed URLs, so a
link copied out of the app stops working after about 12 hours.

### 2. Run database migrations
Migrations run automatically when the server starts, or you can run them by hand:
```bash
python3 server/migrate.py
```

### 3. Start the Kanban server
```bash
python3 run.py
# Open http://localhost:8000 in your browser
```

When signed out, `/` shows a landing page; the **Sign in** / **Sign up** buttons open the login form. The default theme is dark; the sun/moon button in the sidebar switches to light (saved in the browser).

There is no default account: sign up from the landing page (the verification code is sent by email). Anyone can sign up with a valid email. Each account gets its own private board: there are no teams or invites, and separate accounts (even of the same person) are never merged into one board.

**Forgot password?** on the sign-in form emails a 6-digit code (one code per minute, at most five an hour; only the newest code works). Entering it with a new password signs out every other browser of the account and signs in. The answer never says whether an email has an account. API keys stay valid. Passwords need at least 8 characters.

---

## Connecting MCP to an AI assistant

`mcp_server.py` acts as the user whose API key is in `KANBAN_API_KEY` (create it in the profile area at
the bottom of the sidebar). It refuses to start without one.

Quick test of the MCP tools over stdio:
```bash
export KANBAN_API_KEY=your_api_key
printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05"}}' \
  '{"jsonrpc":"2.0","method":"notifications/initialized"}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"flowboard_list_boards","arguments":{}}}' \
  | python3 mcp_server.py
```
Available tools:
- `flowboard_list_boards`
- `flowboard_create_board`
- `flowboard_delete_board`
- `flowboard_list_columns`
- `flowboard_add_column`
- `flowboard_list_cards`
- `flowboard_add_card`
- `flowboard_update_card`
- `flowboard_move_card`
- `flowboard_delete_card`
