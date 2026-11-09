"""Read step: fetch sources, keep their page text, check quotes, expire old files."""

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


class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "nav", "footer", "header"}

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self._skip_depth = 0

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
    parser = _TextExtractor()
    parser.feed(html)
    return "\n".join(parser.parts)


def pdf_to_pages(data: bytes) -> list[str]:
    with pymupdf.open(stream=data, filetype="pdf") as pdf:
        return [page.get_text() for page in pdf]


def _pages_path(doc: Document) -> Path:
    return Path(doc.local_path).with_suffix(".pages.json")


def save_content(session: Session, doc: Document, data: bytes, content_type: str) -> Document:
    """Store a source's bytes and page text, and mark it ready for extraction."""
    sha = hashlib.sha256(data).hexdigest()
    is_pdf = "pdf" in content_type or data[:5] == b"%PDF-"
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
    """Download one source. A failure is recorded on the document, not raised."""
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
    statuses = ["discovered", "failed"] if retry_failed else ["discovered"]
    docs = session.scalars(
        select(Document).where(Document.run_id == run_id, Document.status.in_(statuses))
    ).all()
    return [fetch(session, d) for d in docs]


def add_local_file(session: Session, run_id: int, path: Path) -> Document:
    """Expansion path: a user-provided report joins the same extract and verify workflow."""
    url = f"file:{path.name}"
    doc = session.scalar(select(Document).where(Document.run_id == run_id, Document.url == url))
    if doc is None:
        doc = Document(run_id=run_id, url=url, title=path.stem, found_via="user upload")
        session.add(doc)
        session.flush()
    content_type = "application/pdf" if path.suffix.lower() == ".pdf" else "text/html"
    return save_content(session, doc, path.read_bytes(), content_type)


def pages(doc: Document) -> list[str]:
    return json.loads(_pages_path(doc).read_text())


def has_content(doc: Document) -> bool:
    return bool(doc.local_path) and _pages_path(doc).exists()


def _squash(text: str) -> str:
    # PDF extraction breaks lines and hyphenates mid-sentence; compare on letters and digits only.
    text = re.sub(r"-\s*\n\s*", "", text)
    return re.sub(r"[^\w]", "", text.lower())


def find_quote(doc: Document, quote: str, page: int | None = None) -> int | None:
    """Return the 1-based page containing the quote, or None. Checks the cited page first."""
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


def purge_expired(session: Session, days: int | None = None) -> int:
    """Delete downloaded files past retention. Links, claims and quotes stay."""
    days = config.DOCUMENT_RETENTION_DAYS if days is None else days
    cutoff = utcnow() - timedelta(days=days)
    expired = [
        d
        for d in session.scalars(select(Document).where(Document.local_path.is_not(None))).all()
        if d.fetched_at and d.fetched_at.replace(tzinfo=cutoff.tzinfo) < cutoff
    ]
    for doc in expired:
        Path(doc.local_path).unlink(missing_ok=True)
        _pages_path(doc).unlink(missing_ok=True)
        doc.local_path = None
    session.commit()
    return len(expired)
