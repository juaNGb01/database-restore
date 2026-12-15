from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'operator')),
    auth_provider TEXT NOT NULL DEFAULT 'local' CHECK (auth_provider IN ('local', 'ldap')),
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS restore_jobs (
    id TEXT PRIMARY KEY,
    db_name TEXT NOT NULL,
    backup_filename TEXT,
    backup_path TEXT,
    backup_size_bytes INTEGER,
    upload_id TEXT UNIQUE,
    upload_offset INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL CHECK (
        status IN (
            'awaiting_upload',
            'uploading',
            'uploaded',
            'queued',
            'running',
            'succeeded',
            'failed',
            'cancelled'
        )
    ),
    current_stage TEXT,
    exit_code INTEGER,
    log_path TEXT,
    keep_backup INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    error_message TEXT
);

CREATE INDEX IF NOT EXISTS idx_restore_jobs_db_status
    ON restore_jobs (db_name, status);

CREATE INDEX IF NOT EXISTS idx_restore_jobs_created_at
    ON restore_jobs (created_at DESC);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    username TEXT NOT NULL,
    action TEXT NOT NULL,
    resource TEXT NOT NULL,
    details_json TEXT,
    ip_address TEXT
);

CREATE INDEX IF NOT EXISTS idx_audit_logs_timestamp
    ON audit_logs (timestamp DESC);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def init_db(db_path: Path) -> None:
    """Garante diretorio pai e inicializa o schema SQLite com WAL mode."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path, timeout=30.0) as conn:
        conn.executescript(SCHEMA_SQL)
        conn.commit()


@contextmanager
def get_connection(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Abre conexao SQLite com row_factory=sqlite3.Row e foreign_keys ativo."""
    conn = sqlite3.connect(db_path, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def record_audit(
    conn: sqlite3.Connection,
    *,
    username: str,
    action: str,
    resource: str,
    details: dict[str, Any] | None = None,
    ip_address: str | None = None,
) -> None:
    """Registra evento imutavel na tabela audit_logs."""
    conn.execute(
        """
        INSERT INTO audit_logs (timestamp, username, action, resource, details_json, ip_address)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            utc_now_iso(),
            username,
            action,
            resource,
            json.dumps(details, ensure_ascii=False) if details is not None else None,
            ip_address,
        ),
    )
