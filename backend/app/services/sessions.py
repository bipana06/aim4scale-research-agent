"""Research sessions and their chat history."""

from typing import Optional

from app.db import connect, dumps, new_id, now, to_dict
import common.paths as paths
from common.paths import Workspace, canonical_country


def create_session(country: str, sector: str, categories: list[str], params: dict,
                   title: Optional[str] = None) -> dict:
    session_id, stamp = new_id(), now()
    country = canonical_country(country)
    title = title or f"{country} · {sector} · {', '.join(categories)}"
    with connect() as conn:
        conn.execute(
            "INSERT INTO sessions (id, title, country, sector, categories, params, status, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, 'new', ?, ?)",
            (session_id, title, country, sector.strip(), dumps(categories), dumps(params), stamp, stamp))
    return get_session(session_id)


def get_session(session_id: str) -> Optional[dict]:
    with connect() as conn:
        return to_dict(conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone())


def list_sessions() -> list[dict]:
    """Newest first (by start, so renaming doesn't reorder), with row counts and the latest job's status."""
    with connect() as conn:
        rows = conn.execute("""
            SELECT s.*,
                   (SELECT COUNT(*) FROM records r WHERE r.session_id = s.id AND r.deleted = 0) AS record_count,
                   (SELECT j.status FROM jobs j WHERE j.session_id = s.id ORDER BY j.created_at DESC LIMIT 1) AS last_job_status
            FROM sessions s ORDER BY s.created_at DESC""").fetchall()
    return [to_dict(r) for r in rows]


def update_session(session_id: str, **fields) -> None:
    fields["updated_at"] = now()
    for key in ("categories", "params"):
        if key in fields:
            fields[key] = dumps(fields[key])
    assignments = ", ".join(f"{key} = ?" for key in fields)
    with connect() as conn:
        conn.execute(f"UPDATE sessions SET {assignments} WHERE id = ?", (*fields.values(), session_id))


def rename_session(session_id: str, title: str) -> Optional[dict]:
    with connect() as conn:  # the title only: renaming isn't new research activity
        conn.execute("UPDATE sessions SET title = ? WHERE id = ?", (title.strip(), session_id))
    return get_session(session_id)


def delete_session(session_id: str) -> None:
    """Remove a session from the app (its chat, jobs and table rows go with it). The files it
    wrote under data/countries/<Country>/sessions/<id>/ are kept on disk, and the country's
    caches are shared with other sessions, so nothing researched is lost."""
    with connect() as conn:
        conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))


def workspace(session: dict) -> Workspace:
    return Workspace.for_session(session["country"], session["id"])


def known_countries() -> list[str]:
    """Countries with a data folder or a session, for the country dropdown."""
    folder = paths.COUNTRIES_DIR  # read at call time (tests point it elsewhere)
    names = {p.name.replace("_", " ") for p in folder.glob("*") if p.is_dir()} if folder.exists() else set()
    with connect() as conn:
        names |= {r[0] for r in conn.execute("SELECT DISTINCT country FROM sessions")}
    # One entry per country however it was typed ("mongolia" folder + "Mongolia" session).
    return sorted({canonical_country(n).lower(): canonical_country(n) for n in names}.values())


def add_message(session_id: str, role: str, content: str, job_id: Optional[str] = None,
                data: Optional[dict] = None) -> dict:
    with connect() as conn:
        cursor = conn.execute(
            "INSERT INTO messages (session_id, role, content, job_id, data, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (session_id, role, content, job_id, dumps(data) if data is not None else None, now()))
        return to_dict(conn.execute("SELECT * FROM messages WHERE id = ?", (cursor.lastrowid,)).fetchone())


def get_message(message_id: int) -> Optional[dict]:
    with connect() as conn:
        return to_dict(conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone())


def update_message(message_id: int, data: dict) -> dict:
    with connect() as conn:
        conn.execute("UPDATE messages SET data = ? WHERE id = ?", (dumps(data), message_id))
    return get_message(message_id)


def list_messages(session_id: str) -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM messages WHERE session_id = ? ORDER BY id", (session_id,)).fetchall()
    return [to_dict(r) for r in rows]
