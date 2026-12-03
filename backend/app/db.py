"""SQLite storage for the research app: sessions, chat messages, jobs and table records.

One file, backend/data/app.db (override with APP_DB_PATH). Structured research results stay
in each session's JSON files as the pipeline writes them; SQLite holds what the app adds on
top: the editable table rows, every manual edit, job progress and the chat history.

Each call opens its own short-lived connection, so the API and the job threads never share
one. WAL mode lets the UI read progress while a job writes it.
"""

import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from common.paths import DATA_DIR

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    country     TEXT NOT NULL,
    sector      TEXT NOT NULL,
    categories  TEXT NOT NULL,          -- JSON list
    params      TEXT NOT NULL,          -- JSON: the research parameters last used
    status      TEXT NOT NULL,          -- new | running | ready | failed
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    role        TEXT NOT NULL,          -- user | assistant | system
    content     TEXT NOT NULL,
    job_id      TEXT,
    data        TEXT,                   -- JSON: a chat answer's rows, a proposed task, its results
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_session ON messages(session_id, id);

CREATE TABLE IF NOT EXISTS jobs (
    id               TEXT PRIMARY KEY,
    session_id       TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    name             TEXT NOT NULL,
    status           TEXT NOT NULL,     -- pending | running | completed | failed | cancelled
    params           TEXT NOT NULL,     -- JSON
    steps            TEXT NOT NULL,     -- JSON list of {key, label, status, started_at, finished_at}
    current_step     TEXT,
    counters         TEXT NOT NULL DEFAULT '{}',
    failures         TEXT NOT NULL DEFAULT '[]',
    files            TEXT NOT NULL DEFAULT '[]',
    log              TEXT NOT NULL DEFAULT '[]',   -- last lines of progress output
    summary          TEXT,
    error            TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL,
    started_at       TEXT,
    finished_at      TEXT
);
CREATE INDEX IF NOT EXISTS jobs_session ON jobs(session_id, created_at);

-- One row per table row the user sees. `data` is the pipeline's merged record (with all its
-- evidence) and is replaced when research is re-run; `overrides` holds the user's edits by
-- column and always wins over `data`. Evidence is never edited, only added to.
CREATE TABLE IF NOT EXISTS records (
    id          TEXT PRIMARY KEY,
    session_id  TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    category    TEXT NOT NULL,          -- Organizations | Projects | Digital
    origin      TEXT NOT NULL,          -- extracted | manual
    data        TEXT NOT NULL,          -- JSON merged record ({} for a manual row)
    overrides   TEXT NOT NULL DEFAULT '{}',   -- JSON {column: value}
    user_evidence TEXT NOT NULL DEFAULT '[]', -- JSON evidence added by the user
    deleted     INTEGER NOT NULL DEFAULT 0,   -- soft delete: re-runs never bring it back
    position    INTEGER NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS records_session ON records(session_id, category, position);

-- Every manual change, so nothing is overwritten without a trace.
CREATE TABLE IF NOT EXISTS record_edits (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    record_id   TEXT NOT NULL REFERENCES records(id) ON DELETE CASCADE,
    action      TEXT NOT NULL,          -- edit | add | delete | restore | revert
    column_name TEXT,
    old_value   TEXT,
    new_value   TEXT,
    created_at  TEXT NOT NULL
);
"""

JSON_COLUMNS = {"categories", "params", "steps", "counters", "failures", "files", "log", "summary",
                "data", "overrides", "user_evidence"}


def db_path() -> Path:
    return Path(os.environ.get("APP_DB_PATH") or DATA_DIR / "app.db")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id() -> str:
    return uuid.uuid4().hex[:12]


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    """A connection that commits on success and rolls back on error."""
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with connect() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
        if "data" not in columns:  # databases made before chat tasks
            conn.execute("ALTER TABLE messages ADD COLUMN data TEXT")


def to_dict(row: Optional[sqlite3.Row]) -> Optional[dict]:
    """A row as a dict, with JSON columns decoded."""
    if row is None:
        return None
    out: dict[str, Any] = dict(row)
    for key in JSON_COLUMNS & out.keys():
        if out[key] is not None:
            out[key] = json.loads(out[key])
    return out


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)
