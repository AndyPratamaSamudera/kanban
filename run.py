#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Kanban Platform — Main Server Entry Point.
Checks dependencies, runs PostgreSQL migrations and starts the HTTP server.
Exits with a non-zero code when something required is missing, so a service
manager (systemd) shows the failure instead of a half-working server.
"""

import importlib
import os
import sys

# module name -> Debian/Ubuntu package, pip package
REQUIRED_MODULES = {
    "psycopg2": ("python3-psycopg2", "psycopg2-binary"),
    "cryptography": ("python3-cryptography", "cryptography"),
}


def check_dependencies():
    missing = []
    for module, packages in REQUIRED_MODULES.items():
        try:
            importlib.import_module(module)
        except ImportError:
            missing.append(packages)
    if missing:
        print("[startup] Missing Python modules. Install them with:")
        print("  sudo apt install " + " ".join(apt for apt, _ in missing))
        print("  # or: pip install " + " ".join(pip for _, pip in missing))
        sys.exit(1)


if __name__ == "__main__":
    check_dependencies()

    from server.migrate import run_migrations  # also loads .env

    if not os.environ.get("JWT_SECRET"):
        print("[startup] JWT_SECRET is not set. Add a long random value to .env, e.g.:")
        print("  echo \"JWT_SECRET=$(python3 -c 'import secrets;print(secrets.token_hex(32))')\" >> .env")
        sys.exit(1)

    print("[startup] Checking database migrations...")
    try:
        run_migrations()
    except Exception as e:
        print(f"[startup] Migration failed, not starting the server: {e}")
        sys.exit(1)

    from server.app import run_server

    run_server()
