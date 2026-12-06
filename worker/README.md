# Kanban AI Worker

A worker that takes tasks from the Kanban board, changes code on GitHub with
[Aider](https://aider.chat) and **free** AI models, then opens a pull request.

## Flow (like Jira + Claude)

1. Connect a GitHub account in Kanban: sidebar → **GitHub & AI** → **Login with GitHub**.
2. On the card, pick a repo and base branch (task detail → *AI Agent*). The repo is registered the first time it is used.
3. Write an instruction comment, e.g. `@ai fix email validation in server/auth_api.py so it rejects spaces`.
   If there are comments starting with `@ai`, only those are sent to the AI. Otherwise all new comments are used.
4. Drag the card to **In Progress** (the trigger column). The card status becomes `🤖 QUEUED`.
5. One worker takes the job (`RUNNING`). The log shows live in the card detail.
6. When done, a PR is opened, the AI posts a comment with the PR link, and the card moves to **Code Review**.
7. Need changes? Write a new `@ai ...` comment and move the card back to In Progress. The worker continues on the same branch and PR.

## GitHub token

**Easiest: Login with GitHub.** Create an OAuth App (GitHub → Settings → Developer settings → OAuth Apps),
set *Authorization callback URL* to `GITHUB_REDIRECT_URI` (e.g. `http://localhost:8000/api/github/callback`),
then set `GITHUB_CLIENT_ID` and `GITHUB_CLIENT_SECRET` in `.env`. In the **GitHub & AI** panel click **Login with GitHub**.
All repos and branches of that account can then be picked on the card. You can add more accounts (personal, work,
organization); the worker uses the token of the account that owns the repo (the run creator's, or another account
in the same workspace).

**Per-repo token (legacy):** repos that were added with their own token keep using it. Create such a token as a **fine-grained personal access token** (GitHub → Settings → Developer settings) for only the repos you use, with these permissions:
- *Contents*: Read and write
- *Pull requests*: Read and write

Tokens are stored encrypted (Fernet, key from `JWT_SECRET`/`AGENT_SECRET_KEY` in `.env`) and are only sent to workers that use your API key.
The AI never pushes to the main branch. Everything goes through a PR.

## Running on many servers

On each server:

```bash
pip install aider-chat           # or: pipx install aider-chat
cp worker/config.example.toml worker.toml   # set a unique worker_name, kanban_url, api_key, providers
python worker/worker.py --config worker.toml
```

or with Docker (recommended, AI-written code stays isolated):

```bash
docker build -t kanban-worker worker/
docker run -d --restart unless-stopped --name kanban-worker \
  -v $PWD/worker.toml:/app/worker.toml:ro --network host kanban-worker
```

The worker **pulls** jobs over HTTP, so the worker server needs no open ports and no database credentials.
The Kanban server uses `SELECT ... FOR UPDATE SKIP LOCKED`, so each job goes to exactly one worker, even with dozens of workers.
To add capacity, run a worker on another machine (or several processes on one machine with different `--name` values).

If a worker dies mid-job, the job goes back to the queue after `AGENT_STALE_MINUTES` (default 10) without a heartbeat, up to `AGENT_MAX_ATTEMPTS` (default 3) times.

## Free AI strategy

Each worker has an **ordered list of providers** (`[[providers]]`). If one hits a rate limit or quota, errors,
or makes no changes, the worker tries the next one. A suggested split:

| Server | Main provider | Notes |
|---|---|---|
| Machine with a GPU | `ollama_chat/qwen2.5-coder:14b` | No limits; good for small fixes |
| Small VPS without a GPU | OpenRouter `:free` → Gemini → Groq | Bigger models, daily quota |

Tips for better results with free models: name the **file** and the **expected behavior** in the comment,
and fill in *Acceptance Criteria*. Set `test_command` on the repo (e.g. `pytest -q`) so Aider runs the tests and fixes failures itself.
