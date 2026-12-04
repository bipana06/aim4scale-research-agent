"""Documents a session found or read, and the retention policy for downloaded files.

Downloaded PDFs live in data/countries/<Country>/downloads/, shared by the country's
sessions (the file name starts with a hash of the URL, so a document is downloaded once).
They expire after DOCUMENT_RETENTION_DAYS (default 15). Cleanup deletes only those files:
source lists, extraction results (including the extracted-results cache), merged tables, the
workbook and the database are never touched, so no research result is lost. A source whose
PDF has expired is fetched again from its URL if a later run needs to read it.
"""

import csv
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import common.paths as paths
from common.paths import CATEGORIES, resolve_local_path
from pipeline import downloads_record
from read_document import load_results
from web_research import unopened_record
from app.services.sessions import workspace


def retention_days() -> int:
    return int(os.environ.get("DOCUMENT_RETENTION_DAYS") or 15)


def _file_info(path: Optional[Path]) -> dict:
    if not path or not path.is_file():
        return {"file": None, "size_bytes": None, "downloaded_at": None, "expires_at": None}
    modified = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    return {"file": paths.show(path), "size_bytes": path.stat().st_size,
            "downloaded_at": modified.isoformat(timespec="seconds"),
            "expires_at": (modified + timedelta(days=retention_days())).isoformat(timespec="seconds")}


def list_documents(session: dict) -> list[dict]:
    """Every source in the session's lists, with triage decision, reading status and file."""
    ws = workspace(session)
    docs: dict[str, dict] = {}
    for category in CATEGORIES:
        source_list = ws.source_list(category)
        if source_list.exists():
            with source_list.open(newline="", encoding="utf-8-sig") as file:
                for row in csv.DictReader(file):
                    doc = docs.setdefault(row["url"], {
                        "url": row["url"], "title": row.get("title", ""), "categories": [],
                        "domain_type": row.get("domain_type", ""), "triage_score": row.get("triage_score"),
                        "triage_reason": row.get("triage_reason", ""), "to_read": row.get("read", "yes") != "no",
                        "status": "not read", "error": None, "kind": None,
                        **_file_info(resolve_local_path(session["country"], row.get("local_path", ""))),
                    })
                    doc["categories"].append(category)
                    if row.get("retrieval_error"):
                        doc["error"] = row["retrieval_error"]
        for result in load_results(ws.extractions_file(category)):
            if not result.get("source_url"):
                continue  # web research found no page for this organization: no document to list
            doc = docs.setdefault(result["source_url"], {"url": result["source_url"], "title": "", "categories": [category],
                                                         "to_read": True, **_file_info(None)})
            doc["status"] = ("blocked" if result.get("blocked") else "failed") if "error" in result else "read"
            doc["error"] = result.get("error") or doc.get("error")
            doc["title"] = result.get("document_title") or doc.get("title")
            doc["kind"] = result.get("document_kind")
    # Pages web research couldn't open while checking candidates.
    unopened = unopened_record(ws)
    if unopened.exists():
        for url, info in json.loads(unopened.read_text(encoding="utf-8")).items():
            doc = docs.setdefault(url, {"url": url, "title": "", "categories": [], "to_read": True,
                                        "kind": "web research", **_file_info(None)})
            if doc.get("status") in (None, "not read"):
                doc.update(status=info["status"], error=info.get("error"))
            doc["categories"] = list(dict.fromkeys(doc["categories"] + info.get("categories", [])))
    # PDFs web research kept copies of (the ones its rows cite): listed with their local file.
    record = downloads_record(ws)
    if record.exists():
        for url, local_path in json.loads(record.read_text(encoding="utf-8")).items():
            doc = docs.setdefault(url, {"url": url, "title": "", "categories": [], "to_read": True,
                                        "status": "read", "error": None, "kind": "pdf (cited)"})
            doc.update(_file_info(resolve_local_path(session["country"], local_path)))
    for _url, path in kept_pdfs(session):
        docs[_url]["kept"] = True
    return list(docs.values())


def kept_pdfs(session: dict) -> list[tuple[str, Path]]:
    """The PDF copies this session kept (its rows cite them) that are still on disk: [(url, file)].

    Only files inside the country's downloads folder are returned, so nothing else can be served.
    """
    record = downloads_record(workspace(session))
    if not record.exists():
        return []
    folder = (paths.country_dir(session["country"]) / "downloads").resolve()
    kept = []
    for url, local_path in json.loads(record.read_text(encoding="utf-8")).items():
        path = resolve_local_path(session["country"], local_path)
        if path and path.resolve().parent == folder and path.suffix.lower() == ".pdf":
            kept.append((url, path.resolve()))
    return kept


def cleanup_documents(days: Optional[int] = None, dry_run: bool = False) -> dict:
    """Delete downloaded files older than `days` (default: the retention period)."""
    days = retention_days() if days is None else days
    cutoff = datetime.now(timezone.utc).timestamp() - days * 86400
    removed, kept, freed = [], 0, 0
    countries = paths.COUNTRIES_DIR
    for folder in sorted(countries.glob("*/downloads")) if countries.exists() else []:
        for path in folder.iterdir():
            if not path.is_file():
                continue
            if path.stat().st_mtime >= cutoff:
                kept += 1
                continue
            freed += path.stat().st_size
            removed.append(paths.show(path))
            if not dry_run:
                path.unlink()
    return {"retention_days": days, "dry_run": dry_run, "removed": removed, "kept": kept, "freed_bytes": freed}
