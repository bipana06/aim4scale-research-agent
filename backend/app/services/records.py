"""Editable research tables, kept in SQLite and refreshed from the pipeline's merged results.

Rules that keep evidence traceable:
- A record's `data` is the pipeline's merged record, including all of its evidence. Only a
  research run changes it, and evidence from earlier runs is always kept (append-only).
- The user's edits go into `overrides`, one value per column, and always win over `data`.
  The extracted value stays visible next to the edit (`edited` in the row), and every change
  is written to record_edits.
- Rows the user adds are `manual`; their evidence is whatever the user attaches.
- Deleting is a soft delete, and a re-run never brings a deleted row back.
Columns derived from evidence (sources, quote counts, conflicts) cannot be edited.
"""

import json
from typing import Any, Optional

from app.db import connect, dumps, new_id, now, to_dict
import merge_digital
import merge_organizations
import merge_projects
import project_registries
from merge_organizations import name_keys
from merge_projects import donor_ids, id_keys, similar_names

SHEETS = {
    "Organizations": {"table_rows": merge_organizations.table_rows, "columns": merge_organizations.COLUMNS,
                      "name_field": "organization_name", "name_column": "Organization"},
    "Projects": {"table_rows": merge_projects.table_rows, "columns": merge_projects.COLUMNS,
                 "name_field": "project_name", "name_column": "Project"},
    "Digital": {"table_rows": merge_digital.table_rows, "columns": merge_digital.COLUMNS,
                "name_field": "name", "name_column": "Name"},
}
READ_ONLY = {"Sources", "Evidence count", "Quotes not found", "Conflicts", "Origin"}


class RecordError(ValueError):
    pass


# ─── Matching a re-run's records to the rows already in the table ────────────────────────


def identity(category: str, data: dict) -> dict:
    """What a record is recognized by, using the merge step's rules."""
    field = "project_name" if category == "Projects" else SHEETS[category]["name_field"]
    names = [n for n in [data.get(field)] + list(data.get("other_names") or []) if n]
    ids = set().union(*(id_keys(i) for i in data.get("project_ids") or [])) if category == "Projects" else set()
    return {"ids": ids, "donor_ids": donor_ids(ids), "keys": set().union(*(name_keys(n) for n in names)) if names else set(),
            "names": names, "fuzzy": category == "Projects"}


def same_entity(a: dict, b: dict) -> bool:
    if a["donor_ids"] and b["donor_ids"]:
        return bool(a["donor_ids"] & b["donor_ids"])  # two donor IDs decide; names never join different IDs
    if a["keys"] & b["keys"] or a["ids"] & b["ids"]:
        return True
    return a["fuzzy"] and any(similar_names(x, y) for x in a["names"] for y in b["names"])


# Links earlier runs gave registry projects: API queries a reader can't open (IATI needs a
# key). Registry rows now link to public pages, so an update drops these.
RETIRED_LINKS = (project_registries.IATI_ACTIVITIES, project_registries.WORLD_BANK_PROJECTS)


def _retired(url: Optional[str]) -> bool:
    return bool(url) and url.startswith(RETIRED_LINKS)


def _merge_evidence(new: list[dict], old: list[dict]) -> list[dict]:
    """The new run's evidence plus anything earlier runs had that it no longer has."""
    return new + [item for item in old if item not in new and not _retired(item.get("source_url"))]


def sync_from_pipeline(session_id: str, category: str, merged: list[dict]) -> dict:
    """Bring the table up to date with a run's merged records. Returns counts."""
    stamp = now()
    counts = {"added": 0, "updated": 0, "unchanged": 0, "superseded": 0}
    with connect() as conn:
        rows = [to_dict(r) for r in conn.execute(
            "SELECT * FROM records WHERE session_id = ? AND category = ? AND origin = 'extracted'",
            (session_id, category))]
        keys = {r["id"]: identity(category, r["data"]) for r in rows}
        position = conn.execute("SELECT COALESCE(MAX(position), 0) FROM records WHERE session_id = ? AND category = ?",
                                (session_id, category)).fetchone()[0]
        claimed: set[str] = set()
        for record in merged:
            key = identity(category, record)
            matches = [r for r in rows if r["id"] not in claimed and same_entity(key, keys[r["id"]])]
            if not matches:
                position += 1
                conn.execute(
                    "INSERT INTO records (id, session_id, category, origin, data, position, created_at, updated_at)"
                    " VALUES (?, ?, ?, 'extracted', ?, ?, ?, ?)",
                    (new_id(), session_id, category, dumps(record), position, stamp, stamp))
                counts["added"] += 1
                continue
            first, *others = matches
            claimed.update(r["id"] for r in matches)
            data = dict(record)
            for older in matches:  # never lose evidence or sources an earlier run found
                data["evidence"] = _merge_evidence(data.get("evidence", []), older["data"].get("evidence", []))
                data["sources"] = list(dict.fromkeys(data.get("sources", []) + [
                    url for url in older["data"].get("sources", []) if not _retired(url)]))
            if data == first["data"]:
                counts["unchanged"] += 1
            else:
                conn.execute("UPDATE records SET data = ?, updated_at = ? WHERE id = ?", (dumps(data), stamp, first["id"]))
                counts["updated"] += 1
            # The merge now treats several earlier rows as one entity. Rows the user never
            # touched are folded into the first; rows with edits are kept for the user to resolve.
            for other in others:
                if other["overrides"] or other["user_evidence"]:
                    continue
                conn.execute("UPDATE records SET deleted = 1, updated_at = ? WHERE id = ?", (stamp, other["id"]))
                _log(conn, other["id"], "superseded", None, None, first["id"])
                counts["superseded"] += 1
    return counts


# ─── Reading rows ────────────────────────────────────────────────────────────────────────


def _base_values(category: str, data: dict) -> dict[str, Any]:
    """The extracted values as the table shows them ("" everywhere for a manual row)."""
    sheet = SHEETS[category]
    if not data:
        return {column: "" for column in sheet["columns"]}
    return sheet["table_rows"]([data])[0]


def display_row(record: dict) -> dict:
    category = record["category"]
    base = _base_values(category, record["data"])
    values = {**base, **record["overrides"]}
    evidence = list(record["data"].get("evidence", [])) + list(record["user_evidence"])
    if record["origin"] == "manual":
        values["Evidence count"] = len(evidence)
        values["Sources"] = "\n".join(dict.fromkeys(e.get("source_url", "") for e in evidence if e.get("source_url")))
    return {
        "id": record["id"],
        "category": category,
        "origin": record["origin"],
        "values": values,
        # column -> the extracted value the user's edit replaced (shown next to the edit)
        "edited": {column: base.get(column, "") for column in record["overrides"]},
        "evidence": evidence,
        "deleted": bool(record["deleted"]),
        "updated_at": record["updated_at"],
    }


def get_record(record_id: str) -> dict:
    with connect() as conn:
        record = to_dict(conn.execute("SELECT * FROM records WHERE id = ?", (record_id,)).fetchone())
    if record is None:
        raise RecordError(f"No record {record_id}")
    return record


def list_records(session_id: str, category: str, include_deleted: bool = False) -> dict:
    if category not in SHEETS:
        raise RecordError(f"Unknown category {category}")
    query = "SELECT * FROM records WHERE session_id = ? AND category = ?"
    if not include_deleted:
        query += " AND deleted = 0"
    with connect() as conn:
        records = [to_dict(r) for r in conn.execute(query + " ORDER BY position", (session_id, category))]
    columns = SHEETS[category]["columns"]
    return {"category": category, "columns": columns, "read_only": [c for c in columns if c in READ_ONLY],
            "rows": [display_row(r) for r in records]}


def structured_records(session_id: str, category: str) -> list[dict]:
    """Records for export: the merged record with the user's edits noted and their evidence
    added. Rows deleted by the user are left out."""
    sheet = SHEETS[category]
    out = []
    for row in list_records(session_id, category)["rows"]:
        record = get_record(row["id"])
        data = dict(record["data"]) or {"sources": [], "conflicts": [], "unmatched_evidence_count": 0}
        data[sheet["name_field"]] = row["values"].get(sheet["name_column"]) or data.get(sheet["name_field"]) or ""
        data["evidence"] = row["evidence"]
        data["_row"] = row  # the values as displayed, with edits
        out.append(data)
    return out


# ─── Changing rows ───────────────────────────────────────────────────────────────────────


def _log(conn, record_id: str, action: str, column: Optional[str], old: Any, new: Any) -> None:
    conn.execute("INSERT INTO record_edits (record_id, action, column_name, old_value, new_value, created_at)"
                 " VALUES (?, ?, ?, ?, ?, ?)", (record_id, action, column, dumps(old), dumps(new), now()))


def _check_column(category: str, column: str) -> None:
    if column not in SHEETS[category]["columns"]:
        raise RecordError(f"{category} has no column {column!r}")
    if column in READ_ONLY:
        raise RecordError(f"{column!r} comes from the evidence and cannot be edited; add evidence instead")


def update_cell(record_id: str, column: str, value: Any) -> dict:
    """Set one cell. Setting it back to the extracted value removes the override."""
    record = get_record(record_id)
    _check_column(record["category"], column)
    base = _base_values(record["category"], record["data"])
    overrides = dict(record["overrides"])
    old = overrides.get(column, base.get(column, ""))
    if value == old:
        return display_row(record)
    if record["origin"] == "extracted" and value == base.get(column):
        overrides.pop(column, None)
        action = "revert"
    else:
        overrides[column] = value
        action = "edit"
    with connect() as conn:
        conn.execute("UPDATE records SET overrides = ?, updated_at = ? WHERE id = ?",
                     (dumps(overrides), now(), record_id))
        _log(conn, record_id, action, column, old, value)
    return display_row(get_record(record_id))


def revert_cell(record_id: str, column: str) -> dict:
    """Drop the user's edit so the cell shows the extracted value again."""
    record = get_record(record_id)
    if record["origin"] == "manual" or column not in record["overrides"]:
        return display_row(record)
    base = _base_values(record["category"], record["data"])
    return update_cell(record_id, column, base.get(column, ""))


def _clean_evidence(items: list[dict]) -> list[dict]:
    clean = []
    for item in items or []:
        if not (item.get("source_url") or "").strip():
            raise RecordError("Evidence needs a source_url")
        clean.append({"field": item.get("field", ""), "claim": item.get("claim", ""),
                      "source_url": item["source_url"].strip(), "page": item.get("page"),
                      "supporting_text": item.get("supporting_text", ""), "added_by": "user"})
    return clean


def add_record(session_id: str, category: str, values: dict, evidence: Optional[list[dict]] = None) -> dict:
    """A row the user adds by hand. It must have a name; evidence is optional but flagged."""
    if category not in SHEETS:
        raise RecordError(f"Unknown category {category}")
    name_column = SHEETS[category]["name_column"]
    if not str(values.get(name_column, "")).strip():
        raise RecordError(f"A new row needs a value for {name_column!r}")
    for column in values:
        _check_column(category, column)
    stamp, record_id = now(), new_id()
    with connect() as conn:
        position = conn.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM records WHERE session_id = ? AND category = ?",
                                (session_id, category)).fetchone()[0]
        conn.execute(
            "INSERT INTO records (id, session_id, category, origin, data, overrides, user_evidence, position, created_at, updated_at)"
            " VALUES (?, ?, ?, 'manual', '{}', ?, ?, ?, ?, ?)",
            (record_id, session_id, category, dumps(values), dumps(_clean_evidence(evidence)), position, stamp, stamp))
        _log(conn, record_id, "add", None, None, values)
    return display_row(get_record(record_id))


def add_evidence(record_id: str, items: list[dict]) -> dict:
    record = get_record(record_id)
    evidence = list(record["user_evidence"]) + _clean_evidence(items)
    with connect() as conn:
        conn.execute("UPDATE records SET user_evidence = ?, updated_at = ? WHERE id = ?",
                     (dumps(evidence), now(), record_id))
        _log(conn, record_id, "evidence", None, None, items)
    return display_row(get_record(record_id))


def set_deleted(record_id: str, deleted: bool) -> dict:
    get_record(record_id)
    with connect() as conn:
        conn.execute("UPDATE records SET deleted = ?, updated_at = ? WHERE id = ?", (int(deleted), now(), record_id))
        _log(conn, record_id, "delete" if deleted else "restore", None, None, None)
    return display_row(get_record(record_id))


def edit_history(record_id: str) -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM record_edits WHERE record_id = ? ORDER BY id", (record_id,)).fetchall()
    return [{**dict(r), "old_value": json.loads(r["old_value"] or "null"),
             "new_value": json.loads(r["new_value"] or "null")} for r in rows]


def known_entities(session_id: str, category: str) -> list[str]:
    """Names already in the table (for expanding research without duplicates)."""
    return [row["values"].get(SHEETS[category]["name_column"], "")
            for row in list_records(session_id, category)["rows"]]
