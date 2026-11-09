"""Step 2 (read): fetch sources, keep their page text, check quotes, expire old files.

What happens to a source here:

    discovered link ──fetch()──> bytes saved in data/documents/<sha256>.pdf|.html
                                  page text saved next to it as <sha256>.pages.json
                                  status -> "fetched" (or "failed", with the reason)

The page text is what step 3 sends to the model and what step 4 searches for quotes.
User-provided files enter through add_local_file() and follow the same path.
"""

import hashlib
import json
import re
from datetime import timedelta
from html.parser import HTMLParser
from pathlib import Path

import httpx
import pymupdf
from sqlalchemy import select
from sqlalchemy.orm import Session

from aim4scale import config
from aim4scale.db import Document, utcnow

USER_AGENT = "aim4scale-research-agent/0.1"
TIMEOUT_SECONDS = 60


# ─── Turning downloads into text ─────────────────────────────────────────────────────────


class _TextExtractor(HTMLParser):
    """Collects the visible text of a web page, skipping scripts, styles and menus."""

    SKIP = {"script", "style", "noscript", "nav", "footer", "header"}

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self._skip_depth = 0  # >0 while inside a tag from SKIP

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip_depth += 1

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data):
        if not self._skip_depth and data.strip():
            self.parts.append(data.strip())


def html_to_text(html: str) -> str:
    """Visible text of a web page, one text fragment per line."""
    parser = _TextExtractor()
    parser.feed(html)
    return "\n".join(parser.parts)


def pdf_to_pages(data: bytes) -> list[str]:
    """Text of each PDF page, in order. Index 0 is page 1."""
    with pymupdf.open(stream=data, filetype="pdf") as pdf:
        return [page.get_text() for page in pdf]


def _pages_path(doc: Document) -> Path:
    """Where a document's page text is stored: next to the download, as JSON."""
    return Path(doc.local_path).with_suffix(".pages.json")


# ─── Fetching and storing ────────────────────────────────────────────────────────────────


def save_content(session: Session, doc: Document, data: bytes, content_type: str) -> Document:
    """Store a source's bytes and page text, and mark it ready for extraction.

    Files are named by their SHA-256 fingerprint, so the same file found under two URLs
    is stored once on disk. A web page is treated as one long page.

    Args:
        doc: The document row to update.
        data: Raw downloaded bytes.
        content_type: The server's Content-Type header (or a guess for local files).
    """
    sha = hashlib.sha256(data).hexdigest()
    is_pdf = "pdf" in content_type or data[:5] == b"%PDF-"  # Some servers mislabel PDFs
    config.DOCUMENT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    local_path = config.DOCUMENT_CACHE_DIR / f"{sha}{'.pdf' if is_pdf else '.html'}"
    local_path.write_bytes(data)

    page_text = pdf_to_pages(data) if is_pdf else [html_to_text(data.decode("utf-8", errors="replace"))]
    doc.content_type = "application/pdf" if is_pdf else content_type
    doc.sha256 = sha
    doc.local_path = str(local_path)
    doc.page_count = len(page_text)
    doc.fetched_at = utcnow()
    doc.status = "fetched"
    doc.error = None
    _pages_path(doc).write_text(json.dumps(page_text))
    session.commit()
    return doc


def fetch(session: Session, doc: Document) -> Document:
    """Download one source.

    A failure (site blocks bots, 404, timeout, unreadable PDF) is recorded on the document
    with the reason, not raised, so one bad link never stops the run.
    """
    try:
        response = httpx.get(
            doc.url, headers={"User-Agent": USER_AGENT}, follow_redirects=True, timeout=TIMEOUT_SECONDS
        )
        response.raise_for_status()
        return save_content(session, doc, response.content, response.headers.get("content-type", ""))
    except (httpx.HTTPError, ValueError, RuntimeError) as e:
        doc.status = "failed"
        doc.error = f"{type(e).__name__}: {e}"[:500]
        session.commit()
        return doc


def fetch_pending(session: Session, run_id: int, retry_failed: bool = False) -> list[Document]:
    """Download every source in a run that hasn't been downloaded yet.

    Args:
        retry_failed: Also try again on sources that failed before (`read --retry`).

    Returns:
        The documents attempted, each now "fetched" or "failed".
    """
    statuses = ["discovered", "failed"] if retry_failed else ["discovered"]
    docs = session.scalars(
        select(Document).where(Document.run_id == run_id, Document.status.in_(statuses))
    ).all()
    return [fetch(session, d) for d in docs]


def add_local_file(session: Session, run_id: int, path: Path) -> Document:
    """Add a user-provided report so it joins the same extract and verify workflow.

    This is the spec's "expansion" path. The file is recorded with a "file:<name>" link.
    Adding the same file name again replaces its content.
    """
    url = f"file:{path.name}"
    doc = session.scalar(select(Document).where(Document.run_id == run_id, Document.url == url))
    if doc is None:
        doc = Document(run_id=run_id, url=url, title=path.stem, found_via="user upload")
        session.add(doc)
        session.flush()  # Gives the row an ID before save_content commits
    content_type = "application/pdf" if path.suffix.lower() == ".pdf" else "text/html"
    return save_content(session, doc, path.read_bytes(), content_type)


# ─── Reading stored text ─────────────────────────────────────────────────────────────────


def pages(doc: Document) -> list[str]:
    """The stored page text of a fetched document. Index 0 is page 1."""
    return json.loads(_pages_path(doc).read_text())


def has_content(doc: Document) -> bool:
    """True if the page text is still on disk (fetched and not yet purged)."""
    return bool(doc.local_path) and _pages_path(doc).exists()


# ─── Quote checking (used by step 4) ─────────────────────────────────────────────────────


def _squash(text: str) -> str:
    """Reduce text to lowercase letters and digits so formatting differences don't matter.

    PDF extraction breaks lines and hyphenates words mid-sentence ("live-\\nstock"), so
    a quote copied by the model rarely matches the raw text character for character.
    """
    text = re.sub(r"-\s*\n\s*", "", text)  # Rejoin words hyphenated across line breaks
    return re.sub(r"[^\w]", "", text.lower())  # \w keeps non-Latin letters (Cyrillic, Khmer)


def find_quote(doc: Document, quote: str, page: int | None = None) -> int | None:
    """Find which page of a document contains a quote.

    Args:
        quote: The passage the model said supports a finding.
        page: The page the model cited. Checked first, but the whole document is searched,
            because models sometimes cite the wrong page for a real quote.

    Returns:
        The 1-based page number, or None if the quote isn't in the document.
    """
    target = _squash(quote)
    if not target:
        return None
    all_pages = pages(doc)
    order = list(range(len(all_pages)))
    if page and 1 <= page <= len(all_pages):
        order.remove(page - 1)
        order.insert(0, page - 1)
    for i in order:
        if target in _squash(all_pages[i]):
            return i + 1
    return None


# ─── Retention ───────────────────────────────────────────────────────────────────────────


def purge_expired(session: Session, days: int | None = None) -> int:
    """Delete downloaded files older than the retention period.

    Links, findings and their quotes stay in the database. Verification results already
    recorded are kept; those findings simply can't be re-checked until the source is re-read.

    Args:
        days: Override config.DOCUMENT_RETENTION_DAYS.

    Returns:
        How many documents had their files deleted.
    """
    days = config.DOCUMENT_RETENTION_DAYS if days is None else days
    cutoff = utcnow() - timedelta(days=days)
    expired = [
        d
        for d in session.scalars(select(Document).where(Document.local_path.is_not(None))).all()
        # SQLite returns timestamps without a timezone; treat them as UTC for the comparison.
        if d.fetched_at and d.fetched_at.replace(tzinfo=cutoff.tzinfo) < cutoff
    ]
    for doc in expired:
        Path(doc.local_path).unlink(missing_ok=True)
        _pages_path(doc).unlink(missing_ok=True)
        doc.local_path = None
    session.commit()
    return len(expired)
