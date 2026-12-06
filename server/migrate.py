#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Database Migration Runner for Kanban Platform.
Executes versioned SQL migrations in transactions and tracks applied versions.
"""

import os
import sys
import psycopg2

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MIGRATIONS_DIR = os.path.join(BASE_DIR, "migrations")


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

DB_HOST = os.environ.get("DB_HOST", "localhost")
DB_PORT = int(os.environ.get("DB_PORT", "5432"))
DB_USER = os.environ.get("DB_USER", "kanban")
DB_PASS = os.environ.get("DB_PASS", "")
DB_NAME = os.environ.get("DB_NAME", "kanban")


def run_migrations():
    print(f"[migration] Connecting to PostgreSQL {DB_USER}@{DB_HOST}:{DB_PORT}/{DB_NAME}...")
    try:
        conn = psycopg2.connect(
            host=DB_HOST,
            port=DB_PORT,
            user=DB_USER,
            password=DB_PASS,
            dbname=DB_NAME,
            connect_timeout=5,
        )
    except Exception as e:
        print(f"[migration] Connection failed: {e}")
        sys.exit(1)

    try:
        with conn.cursor() as cur:
            # 1. Ensure schema_migrations table
            cur.execute("""
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version VARCHAR(100) PRIMARY KEY,
                    applied_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
            """)
            conn.commit()

            # 2. Get applied versions
            cur.execute("SELECT version FROM schema_migrations;")
            applied = {row[0] for row in cur.fetchall()}

            # 3. List and sort migration files
            migration_files = sorted(
                f for f in os.listdir(MIGRATIONS_DIR) if f.endswith(".sql")
            )

            if not migration_files:
                print("[migration] No migration files found.")
                return

            pending = [f for f in migration_files if f not in applied]
            if not pending:
                print(f"[migration] Database is already up-to-date ({len(applied)} migrations applied).")
                return

            print(f"[migration] Found {len(pending)} pending migration(s)...")

            for f in pending:
                print(f"[migration] Applying {f}...")
                filepath = os.path.join(MIGRATIONS_DIR, f)
                with open(filepath, "r", encoding="utf-8") as sql_file:
                    sql_content = sql_file.read()

                # Execute inside transaction
                try:
                    cur.execute(sql_content)
                    cur.execute(
                        "INSERT INTO schema_migrations (version) VALUES (%s);",
                        (f,),
                    )
                    conn.commit()
                    print(f"[migration] OK: {f}")
                except Exception as e:
                    conn.rollback()
                    print(f"[migration] ERROR in {f}: {e}")
                    raise

        print("[migration] All migrations applied.")

    finally:
        conn.close()


if __name__ == "__main__":
    run_migrations()
