#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Database connection pool and query helpers for PostgreSQL + pgvector.
Thread-safe using psycopg2.pool.ThreadedConnectionPool.
"""

import os
import threading
from contextlib import contextmanager
import psycopg2
from psycopg2 import pool
from psycopg2.extras import RealDictCursor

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

DB_HOST = os.environ.get("DB_HOST", "localhost")
DB_PORT = int(os.environ.get("DB_PORT", "5432"))
DB_USER = os.environ.get("DB_USER", "kanban")
DB_PASS = os.environ.get("DB_PASS", "")
DB_NAME = os.environ.get("DB_NAME", "kanban")

_pool = None
_sem = None
_lock = threading.Lock()


def init_pool(minconn=5, maxconn=25):
    global _pool, _sem
    if _pool is None:
        with _lock:
            if _pool is None:
                _sem = threading.BoundedSemaphore(maxconn)
                _pool = pool.ThreadedConnectionPool(
                    minconn,
                    maxconn,
                    host=DB_HOST,
                    port=DB_PORT,
                    user=DB_USER,
                    password=DB_PASS,
                    dbname=DB_NAME,
                    connect_timeout=8,
                )
    return _pool


@contextmanager
def get_conn(timeout=10):
    p = init_pool()
    if not _sem.acquire(timeout=timeout):
        raise RuntimeError("Database pool exhausted: connection request timed out")
    conn = None
    try:
        conn = p.getconn()
        if not conn.closed:
            conn.autocommit = True
        yield conn
    finally:
        if conn is not None:
            try:
                if not conn.closed and conn.info.transaction_status != 0:
                    conn.rollback()
            except Exception:
                pass
            p.putconn(conn)
        _sem.release()


@contextmanager
def transaction(timeout=10):
    p = init_pool()
    if not _sem.acquire(timeout=timeout):
        raise RuntimeError("Database pool exhausted: transaction request timed out")
    conn = None
    try:
        conn = p.getconn()
        conn.autocommit = False
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            yield cur
        conn.commit()
    except Exception:
        if conn and not conn.closed:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn is not None:
            p.putconn(conn)
        _sem.release()


def query(sql, params=None, one=False, commit=False):
    """Execute query and return list of dicts (or single dict if one=True)."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params or ())
            if commit:
                conn.commit()
            if cur.description is None:
                return None
            rows = cur.fetchall()
            return rows[0] if (one and rows) else (None if one else rows)


def execute(sql, params=None):
    """Execute INSERT/UPDATE/DELETE and return (lastrowid/id or None, rowcount)."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params or ())
            conn.commit()
            rowcount = cur.rowcount
            last_id = None
            if cur.description:
                try:
                    row = cur.fetchone()
                    if row and "id" in row:
                        last_id = row["id"]
                except Exception:
                    pass
            return last_id, rowcount
