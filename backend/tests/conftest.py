"""Test setup: import paths, an isolated data folder, and a fake Gemini.

No test calls SerpAPI or Gemini. FakeGemini replaces read_document.ask_model, the one
function that sends a chunk to the model. It reads lines of the form
"ORG: <name> | <sentence>" (Organizations) and "PROJECT: <name> | <sentence>" (Projects)
from the chunk text and returns them as records citing <sentence> as evidence. That makes
extraction results predictable while everything around the LLM call (reading, chunking,
combining categories, quote checking, caching, skipping, early stopping) runs for real.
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
from extract_projects import DocumentProjects, ProjectEvidence, ProjectExtraction  # noqa: E402
from read_document import DocumentExtraction, Evidence, ExtractorSpec, OrganizationExtraction  # noqa: E402

@pytest.fixture(autouse=True)
def no_registry_network(monkeypatch):
    """Registry APIs are never called from tests; tests that need them supply responses."""
    import project_registries

    def offline(url, params, headers=None, attempts=3):
        raise project_registries.RegistryError("offline in tests")
    monkeypatch.setattr(project_registries, "_get_json", offline)


@pytest.fixture(autouse=True)
def no_web_research_network(monkeypatch):
    """Web research (Organizations) never searches or calls Gemini in tests: by default it
    finds no candidates. Tests of it install their own fakes (test_research_organizations)."""
    import research_digital
    import web_research

    monkeypatch.setattr(web_research, "candidates_from_sources", lambda *a, **k: [])
    monkeypatch.setattr(web_research, "candidates_from_search_question", lambda *a, **k: [])
    monkeypatch.setattr(web_research, "serpapi_search", lambda *a, **k: [])
    monkeypatch.setattr(web_research, "is_cached", lambda *a, **k: False)  # ignore the real search cache
    monkeypatch.setattr(web_research, "screen_candidates", lambda spec, cands, *a, **k: (list(cands), []))
    monkeypatch.setattr(research_digital, "from_organizations", lambda *a, **k: [])
    monkeypatch.delenv("SERPAPI_API_KEY", raising=False)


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
        self.categories: list[tuple] = []   # the categories asked for in each call
        self.fail_urls = set(fail_urls)
        self._lock = threading.Lock()

    def ask(self, client, model, specs, request):
        """Stands in for read_document.ask_model: {category: document schema}."""
        with self._lock:
            self.calls += 1
            self.urls.append(request.source_url)
            self.categories.append(tuple(spec.category for spec in specs))
        if request.source_url in self.fail_urls:
            raise ValueError("simulated model failure")
        answers = {}
        for spec in specs:
            if spec.category == "Organizations":
                answers[spec.category] = DocumentExtraction(organizations=[
                    OrganizationExtraction(organization_name=name, organization_type="NGO", relevance="direct",
                                           activities=[quote], evidence=[Evidence(claim=quote, page=99, supporting_text=quote)])
                    for name, quote in _lines("ORG", request.text)])
            elif spec.category == "Projects":
                answers[spec.category] = DocumentProjects(projects=[
                    ProjectExtraction(project_name=name, relevance="direct",
                                      evidence=[ProjectEvidence(field="project_name", claim=quote, supporting_text=quote)])
                    for name, quote in _lines("PROJECT", request.text)])
            else:
                answers[spec.category] = spec.schema()
        return answers

    def spec(self) -> ExtractorSpec:
        return read_document.SPEC


def _lines(kind: str, text: str) -> list[tuple[str, str]]:
    """(name, quote) for each "<KIND>: name | quote" line; an INVENTED quote is not in the text."""
    found = []
    for match in re.finditer(rf"{kind}: (?P<name>[^|\n]+) \| (?P<quote>[^\n]+)", text):
        quote = match["quote"].strip()
        found.append((match["name"].strip(), "this sentence is not in the document" if quote.startswith("INVENTED") else quote))
    return found


@pytest.fixture
def fake_gemini(monkeypatch):
    """The default fake; a test that wants another (e.g. one that fails) installs it with use_fake."""
    fake = FakeGemini()
    use_fake(monkeypatch, fake)
    return fake


def use_fake(monkeypatch, fake: FakeGemini) -> None:
    monkeypatch.setattr(read_document, "get_client", lambda: None)
    monkeypatch.setattr(read_document, "ask_model", fake.ask)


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
