"""Test setup: import paths, an isolated data folder, and a fake Gemini.

No test calls SerpAPI or Gemini. FakeGemini stands in for a chunk extractor: it reads
lines of the form "ORG: <name> | <sentence>" from the chunk text and returns them as
organizations, each citing <sentence> as its evidence. That makes extraction results
predictable while everything around the LLM call (reading, chunking, quote checking,
caching, skipping, early stopping) runs for real.
"""

import re
import sys
import threading
import warnings
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BACKEND), str(BACKEND / "src")]
warnings.filterwarnings("ignore", category=FutureWarning)  # google libraries on Python 3.9

import common.paths as paths  # noqa: E402
import read_document  # noqa: E402
from read_document import DocumentExtraction, Evidence, ExtractorSpec, OrganizationExtraction  # noqa: E402

ORG_LINE = re.compile(r"ORG: (?P<name>[^|\n]+) \| (?P<quote>[^\n]+)")


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    """Point every country folder at a temporary directory."""
    countries = tmp_path / "countries"
    monkeypatch.setattr(paths, "COUNTRIES_DIR", countries)
    return countries


class FakeGemini:
    def __init__(self, fail_urls=()):
        self.calls = 0
        self.urls: list[str] = []
        self.fail_urls = set(fail_urls)
        self._lock = threading.Lock()

    def extract_chunk(self, client, model, country, sector, source_url, title, snippet, text):
        with self._lock:
            self.calls += 1
            self.urls.append(source_url)
        if source_url in self.fail_urls:
            raise ValueError("simulated model failure")
        organizations = []
        for match in ORG_LINE.finditer(text):
            quote = match["quote"].strip()
            if quote.startswith("INVENTED"):
                quote = "this sentence is not in the document"
            organizations.append(OrganizationExtraction(
                organization_name=match["name"].strip(),
                organization_type="NGO",
                relevance="direct",
                activities=[quote],
                evidence=[Evidence(claim=quote, page=99, supporting_text=quote)],
            ))
        return DocumentExtraction(organizations=organizations)

    def spec(self) -> ExtractorSpec:
        return ExtractorSpec("Organizations", "organizations", DocumentExtraction, self.extract_chunk,
                             read_document._merge_extractions, read_document._clean_organization)


@pytest.fixture
def fake_gemini(monkeypatch):
    monkeypatch.setattr(read_document, "get_client", lambda: None)
    return FakeGemini()


def make_pdf(path: Path, pages: list[str]) -> Path:
    """A small PDF with one string per page (an empty string makes a page with no text)."""
    import pymupdf
    doc = pymupdf.open()
    for text in pages:
        page = doc.new_page()
        if text:
            page.insert_text((50, 72), text, fontsize=10)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)
    doc.close()
    return path


@pytest.fixture
def app_db(tmp_path, monkeypatch, data_dir):
    """A fresh SQLite database (and data folder) for app tests."""
    monkeypatch.setenv("APP_DB_PATH", str(tmp_path / "app.db"))
    from app.db import init_db
    init_db()
    return tmp_path / "app.db"
