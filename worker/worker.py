#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Kanban AI Worker. Runs on any server, and many can run at once.

Loop:
  claim job  ->  git clone  ->  aider (free models, with fallback)  ->  push  ->  open PR  ->  complete

Needs only Python 3.11+, git and `aider` (pip install aider-chat).
No database access and no open ports: the worker calls the Kanban server.

Usage:
  python worker/worker.py --config worker.toml
  python worker/worker.py --config worker.toml --name server-b   # override the name
"""

import argparse
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.error
import urllib.request

# Provider/LiteLLM error markers -> try the next provider
PROVIDER_ERROR_MARKERS = (
    "ratelimiterror", "rate limit", "rate_limit", "429", "quota", "resource_exhausted",
    "authenticationerror", "invalid api key", "apiconnectionerror", "serviceunavailable",
    "internalservererror", "notfounderror", "badrequesterror", "context window",
    "litellm.exceptions", "model not found", "connection refused",
)


class RunLost(Exception):
    """Server says this run no longer belongs to us (requeued to another worker)."""


# ----------------------------------------------------------------------------
# Kanban API client
# ----------------------------------------------------------------------------
class Kanban:
    def __init__(self, base_url, api_key, worker_name, providers):
        self.base = base_url.rstrip("/")
        self.key = api_key
        self.identity = {
            "worker": worker_name,
            "hostname": socket.gethostname(),
            "providers": [p["model"] for p in providers],
        }

    def call(self, path, body=None, timeout=30):
        data = json.dumps({**self.identity, **(body or {})}).encode("utf-8")
        req = urllib.request.Request(
            self.base + path,
            data=data,
            method="POST",
            headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as e:
            if e.code == 409:
                raise RunLost(e.read().decode("utf-8", "replace"))
            raise RuntimeError(f"{path} -> HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:500]}")


# ----------------------------------------------------------------------------
# GitHub REST (stdlib only)
# ----------------------------------------------------------------------------
def github(method, path, token, body=None):
    req = urllib.request.Request(
        "https://api.github.com" + path,
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "kanban-ai-worker",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8") or "null")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"GitHub {method} {path} -> {e.code}: {e.read().decode('utf-8', 'replace')[:500]}")


# ----------------------------------------------------------------------------
# One job
# ----------------------------------------------------------------------------
class Job:
    def __init__(self, cfg, api, run):
        self.cfg = cfg
        self.api = api
        self.run = run
        self.id = run["id"]
        self.repo = run["repo"]
        self.task = run["task"]
        self.token = self.repo["token"]
        self.branch = run["branch"]
        self.lost = threading.Event()
        self.done = threading.Event()
        self.proc = None
        self._buf = []
        self._lock = threading.Lock()

    # --- logging -----------------------------------------------------------
    def mask(self, text):
        return text.replace(self.token, "***") if self.token else text

    def log(self, line):
        line = self.mask(str(line).rstrip())
        print(f"[run {self.id}] {line}", flush=True)
        with self._lock:
            self._buf.append(line)

    def _flush(self):
        with self._lock:
            lines, self._buf = self._buf, []
        if lines:
            for i in range(0, len(lines), 200):
                self.api.call(f"/api/agent/runs/{self.id}/log", {"lines": lines[i:i + 200]})

    def _background(self):
        last_hb = 0
        while not self.done.is_set():
            try:
                self._flush()
                if time.time() - last_hb > 30:
                    self.api.call(f"/api/agent/runs/{self.id}/heartbeat")
                    last_hb = time.time()
            except RunLost:
                print(f"[run {self.id}] run was taken over or cancelled by the server, stopping.", flush=True)
                self.lost.set()
                if self.proc and self.proc.poll() is None:
                    self.proc.terminate()
                return
            except Exception as e:
                print(f"[run {self.id}] could not send log/heartbeat: {e}", flush=True)
            self.done.wait(3)

    # --- shell -------------------------------------------------------------
    def sh(self, *args, cwd=None, env=None, check=True, quiet=False):
        if not quiet:
            self.log("$ " + " ".join(args))
        r = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True)
        out = (r.stdout + r.stderr).strip()
        if out and not quiet:
            for l in out.splitlines()[-40:]:
                self.log(l)
        if check and r.returncode != 0:
            raise RuntimeError(self.mask(f"{' '.join(args[:3])} failed (exit {r.returncode}): {out[-800:]}"))
        return r.stdout.strip()

    # --- prompt ------------------------------------------------------------
    def prompt(self):
        t = self.task
        parts = [
            f"You are working on ticket {t['key']}: {t['title']}",
            "",
            "## Description",
            t["description"] or "(none)",
        ]
        if t["acceptance_criteria"]:
            parts += ["", "## Acceptance criteria", t["acceptance_criteria"]]
        if t["subtasks"]:
            parts += ["", "## Subtasks"] + [
                f"- [{'x' if s['is_completed'] else ' '}] {s['title']}" for s in t["subtasks"]
            ]
        if self.run["instruction"]:
            parts += ["", "## Instruction from the user (highest priority)", self.run["instruction"]]
        parts += [
            "",
            "## Rules",
            "- Make the minimal, focused code changes needed to satisfy the instruction.",
            "- Find and edit the relevant files yourself; do not ask questions, just do the work.",
            "- Keep the existing code style. Do not touch unrelated files.",
        ]
        return "\n".join(parts)

    # --- aider -------------------------------------------------------------
    def run_aider(self, repo_dir, provider, prompt_file, hist_dir):
        model = provider["model"]
        env = {**os.environ, **{k: str(v) for k, v in (provider.get("env") or {}).items()}}
        cmd = [
            self.cfg.get("aider_bin", "aider"),
            "--model", model,
            "--yes-always",
            "--no-auto-lint",
            "--no-pretty",
            "--no-stream",
            "--no-check-update",
            "--no-show-model-warnings",
            "--analytics-disable",
            "--no-gitignore",
            "--chat-history-file", os.path.join(hist_dir, "chat.md"),
            "--input-history-file", os.path.join(hist_dir, "input.txt"),
            "--message-file", prompt_file,
        ]
        for extra in provider.get("aider_args") or []:
            cmd.append(str(extra))
        if self.repo.get("test_command"):
            cmd += ["--test-cmd", self.repo["test_command"], "--auto-test"]

        self.log(f"▶ aider with model {model}")
        timeout = int(self.cfg.get("timeout_minutes", 20)) * 60
        self.proc = subprocess.Popen(
            cmd, cwd=repo_dir, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, text=True, bufsize=1,
        )
        tail = []
        timer = threading.Timer(timeout, self.proc.kill)
        timer.start()
        try:
            for line in self.proc.stdout:
                line = line.rstrip()
                if line:
                    self.log(line)
                    tail.append(line)
                    tail = tail[-200:]
            self.proc.wait()
        finally:
            timer.cancel()
        output = "\n".join(tail)
        if self.lost.is_set():
            raise RunLost("cancelled")
        provider_error = any(m in output.lower() for m in PROVIDER_ERROR_MARKERS)
        return self.proc.returncode, provider_error, output

    # --- main --------------------------------------------------------------
    def execute(self):
        bg = threading.Thread(target=self._background, daemon=True)
        bg.start()
        work = tempfile.mkdtemp(prefix=f"kanban-run-{self.id}-", dir=self.cfg.get("workdir") or None)
        try:
            self._execute(work)
        except RunLost:
            pass
        except Exception as e:
            self.log(f"✖ {e}")
            self._finish("fail", {"error": self.mask(str(e))})
        finally:
            self.done.set()
            bg.join(timeout=5)
            shutil.rmtree(work, ignore_errors=True)

    def _finish(self, kind, body):
        try:
            self._flush()
        except Exception:
            pass
        if not self.lost.is_set():
            self.api.call(f"/api/agent/runs/{self.id}/{kind}", body)

    def _execute(self, work):
        owner, name = self.repo["owner"], self.repo["name"]
        repo_dir = os.path.join(work, "repo")
        hist_dir = os.path.join(work, "aider")
        os.makedirs(hist_dir)
        url = f"https://x-access-token:{self.token}@github.com/{owner}/{name}.git"

        self.log(f"Took job {self.task['key']} on {owner}/{name} (branch {self.branch})")
        self.sh("git", "clone", "--depth", "50", "--branch", self.repo["default_branch"], url, repo_dir)
        self.sh("git", "config", "user.name", self.cfg.get("git_name", "Kanban AI Bot"), cwd=repo_dir, quiet=True)
        self.sh("git", "config", "user.email", self.cfg.get("git_email", "kanban-ai@users.noreply.github.com"), cwd=repo_dir, quiet=True)

        remote_has_branch = bool(self.sh("git", "ls-remote", "--heads", "origin", self.branch, cwd=repo_dir, quiet=True))
        if remote_has_branch:
            # Follow-up round (new comment on a card that already has a PR)
            self.sh("git", "fetch", "--depth", "50", "origin", f"{self.branch}:{self.branch}", cwd=repo_dir)
            self.sh("git", "checkout", self.branch, cwd=repo_dir)
        else:
            self.sh("git", "checkout", "-b", self.branch, cwd=repo_dir)
        base_sha = self.sh("git", "rev-parse", "HEAD", cwd=repo_dir, quiet=True)

        prompt_file = os.path.join(work, "prompt.md")
        with open(prompt_file, "w", encoding="utf-8") as f:
            f.write(self.prompt())

        used = None
        errors = []
        for provider in self.cfg["providers"]:
            code, provider_error, output = self.run_aider(repo_dir, provider, prompt_file, hist_dir)
            # Aider usually commits on its own; commit any leftover changes
            if self.sh("git", "status", "--porcelain", cwd=repo_dir, quiet=True):
                self.sh("git", "add", "-A", cwd=repo_dir)
                self.sh("git", "commit", "-m", f"{self.task['key']}: {self.task['title']}", cwd=repo_dir)
            commits = int(self.sh("git", "rev-list", "--count", f"{base_sha}..HEAD", cwd=repo_dir, quiet=True))
            if commits > 0:
                used = provider
                break
            reason = "provider error/rate limit" if provider_error else f"no changes (exit {code})"
            errors.append(f"{provider['model']}: {reason}")
            self.log(f"⚠ {provider['model']}: {reason} → trying the next provider")

        if not used:
            all_provider_errors = len(errors) and all("provider error" in e for e in errors)
            if all_provider_errors:
                raise RuntimeError("All AI providers failed:\n" + "\n".join(errors))
            self._finish("complete", {
                "changed": False, "model": ", ".join(p["model"] for p in self.cfg["providers"]),
                "provider": "aider", "summary": "\n".join(errors), "branch": self.branch,
            })
            return

        log = self.sh("git", "log", "--format=- %s", f"{base_sha}..HEAD", cwd=repo_dir, quiet=True)
        stat = self.sh("git", "diff", "--stat", f"{base_sha}..HEAD", cwd=repo_dir, quiet=True)
        summary = f"Commits:\n{log}\n\nChanges:\n{stat}"

        self.sh("git", "push", "-u", "origin", self.branch, cwd=repo_dir)

        pr = self.ensure_pr(owner, name, summary, used["model"])
        self.log(f"✔ PR: {pr['html_url']}")
        self._finish("complete", {
            "changed": True,
            "provider": used["model"].split("/", 1)[0],
            "model": used["model"],
            "summary": summary,
            "branch": self.branch,
            "pr_url": pr["html_url"],
            "pr_number": pr["number"],
        })

    def ensure_pr(self, owner, name, summary, model):
        existing = github("GET", f"/repos/{owner}/{name}/pulls?state=open&head={owner}:{self.branch}", self.token)
        if existing:
            pr = existing[0]
            github("POST", f"/repos/{owner}/{name}/issues/{pr['number']}/comments", self.token, {
                "body": f"🤖 Update from Kanban ({model})\n\n{self.run['instruction'] or ''}\n\n```\n{summary}\n```",
            })
            return pr
        t = self.task
        body = (
            f"Ticket **{t['key']}** — {t['title']}\n\n"
            f"### Instruction\n{self.run['instruction'] or '_(from the task description)_'}\n\n"
            f"### Summary\n```\n{summary}\n```\n\n"
            f"_Opened automatically by Kanban AI Worker `{self.api.identity['worker']}` with model `{model}`._"
        )
        return github("POST", f"/repos/{owner}/{name}/pulls", self.token, {
            "title": f"{t['key']}: {t['title']}",
            "head": self.branch,
            "base": self.repo["default_branch"],
            "body": body,
            "draft": bool(self.cfg.get("draft_pr", False)),
        })


# ----------------------------------------------------------------------------
# Main loop
# ----------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Kanban AI worker")
    ap.add_argument("--config", default="worker.toml")
    ap.add_argument("--name", help="override worker_name")
    ap.add_argument("--once", action="store_true", help="take at most one job, then exit")
    args = ap.parse_args()

    with open(args.config, "rb") as f:
        cfg = tomllib.load(f)
    if args.name:
        cfg["worker_name"] = args.name
    cfg.setdefault("worker_name", socket.gethostname())
    if not cfg.get("providers"):
        sys.exit("Config needs at least one [[providers]] entry")
    if not shutil.which(cfg.get("aider_bin", "aider")):
        sys.exit("aider not found. Install it with: pip install aider-chat (or set aider_bin)")

    api = Kanban(cfg["kanban_url"], cfg["api_key"], cfg["worker_name"], cfg["providers"])
    interval = int(cfg.get("poll_interval", 10))
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    print(f"[worker {cfg['worker_name']}] ready. Providers: {', '.join(p['model'] for p in cfg['providers'])}", flush=True)

    while not stop.is_set():
        try:
            run = api.call("/api/agent/claim").get("run")
        except Exception as e:
            print(f"[worker] claim failed: {e}", flush=True)
            run = None
        if run:
            try:
                Job(cfg, api, run).execute()
            except Exception as e:  # e.g. server unreachable while reporting; run will be requeued
                print(f"[worker] job {run.get('id')} stopped: {e}", flush=True)
            if args.once:
                break
            continue
        if args.once:
            break
        stop.wait(interval)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
