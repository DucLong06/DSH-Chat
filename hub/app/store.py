"""SQLite-backed user and settings store.

Two tables only: `users` (login + role) and `settings` (global key/value, used
for the provider API keys the admin fills in).
"""

import os
import sqlite3
import threading
import time
from typing import Optional

import bcrypt

from . import config

_lock = threading.Lock()

# Verified against when the username does not exist, so a missing account and a
# wrong password cost the same time and cannot be told apart.
_DUMMY_HASH = bcrypt.hashpw(b"dummy-password", bcrypt.gensalt()).decode()


def _connect() -> sqlite3.Connection:
    os.makedirs(config.DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init() -> None:
    with _lock, _connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                name       TEXT PRIMARY KEY,
                pw_hash    TEXT NOT NULL,
                is_admin   INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )


# ── passwords ───────────────────────────────────────────────────────────────

def hash_password(plain: str) -> str:
    return bcrypt.hashpw(plain.encode(), bcrypt.gensalt()).decode()


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(plain.encode(), hashed.encode())
    except ValueError:
        return False


# ── users ───────────────────────────────────────────────────────────────────

def add_user(name: str, password: str, is_admin: bool = False) -> None:
    with _lock, _connect() as conn:
        conn.execute(
            "INSERT INTO users (name, pw_hash, is_admin, created_at) VALUES (?,?,?,?)",
            (name, hash_password(password), 1 if is_admin else 0, int(time.time())),
        )


def get_user(name: str) -> Optional[sqlite3.Row]:
    with _lock, _connect() as conn:
        cur = conn.execute("SELECT * FROM users WHERE name = ?", (name,))
        return cur.fetchone()


def list_users() -> list[sqlite3.Row]:
    with _lock, _connect() as conn:
        cur = conn.execute("SELECT * FROM users ORDER BY is_admin DESC, name")
        return cur.fetchall()


def count_users() -> int:
    with _lock, _connect() as conn:
        return conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def count_admins() -> int:
    with _lock, _connect() as conn:
        return conn.execute("SELECT COUNT(*) FROM users WHERE is_admin = 1").fetchone()[0]


def set_password(name: str, password: str) -> None:
    with _lock, _connect() as conn:
        conn.execute(
            "UPDATE users SET pw_hash = ? WHERE name = ?", (hash_password(password), name)
        )


def delete_user(name: str) -> None:
    with _lock, _connect() as conn:
        conn.execute("DELETE FROM users WHERE name = ?", (name,))


def authenticate(name: str, password: str) -> Optional[sqlite3.Row]:
    row = get_user(name)
    if row is None:
        verify_password(password, _DUMMY_HASH)
        return None
    if not verify_password(password, row["pw_hash"]):
        return None
    return row


# ── settings ────────────────────────────────────────────────────────────────

def get_setting(key: str, default: str = "") -> str:
    with _lock, _connect() as conn:
        cur = conn.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = cur.fetchone()
        return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    with _lock, _connect() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?,?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def all_settings() -> dict[str, str]:
    with _lock, _connect() as conn:
        return {r["key"]: r["value"] for r in conn.execute("SELECT * FROM settings")}
