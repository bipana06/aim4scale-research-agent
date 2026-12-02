"""The whole pipeline with search and Gemini faked: steps, counts, incremental reruns."""

import json

import pytest
from openpyxl import load_workbook

import country_profile
import pipeline
import source_discovery
import source_triage
from common.paths import Workspace
from common.progress import QuietReporter
from conftest import make_pdf


def _search_rows(country: str, names: list[str]) -> list[dict]:
    return [{
        "title": f"{n} livestock", "url": f"https://example.org/{n}.pdf",
        "normalized_url": f"https://example.org/{n}.pdf", "snippet": f"{n} snippet",
        "domain": "example.org", "domain_type": "NGO / other", "source_tier": "secondary",
        "content_type": "PDF", "is_pdf": True, "search_position": i + 1, "query_match_count": 1,
        "queries_matched": ["q"], "query_kind": "template", "query_language": "en",
        "search_result_date": "", "date_inferred": "", "date_source": "", "country": country,
        "sector": "Livestock", "category": "Organizations", "discovery_status": "Discovered",
        "local_path": "", "retrieval_error": "", "retrieved_at": "",
    } for i, n in enumerate(names)]


class Fakes:
    def __init__(self, monkeypatch, fake_gemini, data_dir):
        self.search_names: list[str] = []
        self.scored_urls: list[str] = []
        self.gemini = fake_gemini
        monkeypatch.setenv("SERPAPI_API_KEY", "test")
        monkeypatch.setattr(country_profile, "ensure_profile",
                            lambda c, s, r=False: (data_dir / "p.json", {}, False))
        monkeypatch.setattr(source_discovery, "collect_sources",
                            lambda req, *a, **k: (_search_rows(req["country"], self.search_names), []))

        def score_batch(model, rows, country, sector, category, focus=""):
            self.scored_urls += [r["url"] for _, r in rows]
            # "junk*" sources are irrelevant; everything else is highly relevant.
            return {i: (0 if "junk" in r["url"] else 3, "test") for i, r in rows}
        monkeypatch.setattr(source_triage, "score_batch", score_batch)
        monkeypatch.setitem(pipeline.EXTRACTORS, "Organizations", fake_gemini.spec())

    def documents(self, ws: Workspace, names: list[str]) -> None:
        """Put each source's PDF where the read step finds it (as if downloaded)."""
        for n in names:
            make_pdf(ws.downloads_dir / f"{n}.pdf", [f"ORG: Org {n} | Org {n} runs veterinary clinics."])


@pytest.fixture
def fakes(monkeypatch, fake_gemini, data_dir):
    return Fakes(monkeypatch, fake_gemini, data_dir)


def _link_local_files(monkeypatch):
    """Resolve every source URL to its local test PDF (no network in tests)."""
    import read_document
    original_read = read_document.read_document

    def read(source, local_file=None):
        if local_file is None and source.startswith("https://example.org/"):
            from common.paths import downloads_dir
            local_file = downloads_dir("Testland") / source.rsplit("/", 1)[1]
        return original_read(source, local_file)
    monkeypatch.setattr(read_document, "read_document", read)


def test_full_run_stops_at_target_and_exports(fakes, monkeypatch):
    _link_local_files(monkeypatch)
    names = ["a", "b", "c", "d", "junk1"]
    fakes.search_names = names
    ws = Workspace.for_session("Testland", "s1")
    fakes.documents(ws, names)
    reporter = QuietReporter()
    params = pipeline.ResearchParams(country="Testland", method="documents", categories=["organizations"],
                                     target_entries=2, workers=1)
    summary = pipeline.run_research(params, ws, reporter)

    cat = summary["categories"]["Organizations"]
    assert cat["sources"] == 5 and cat["marked_to_read"] == 4      # junk1 triaged out
    assert cat["entities"] == 2 and cat["target_reached"]
    assert fakes.gemini.calls == 2                                  # c and d never read
    assert "junk1" not in "".join(fakes.gemini.urls)
    assert cat["quotes"] == 2 and cat["quotes_not_found"] == 0
    assert summary["failures"] == []
    wb = load_workbook(summary["workbook"])
    assert [c.value for c in wb["Organizations"]["B"]][1:] == ["Org a", "Org b"]
    assert ws.merged_json("Organizations").exists()


def test_expanding_research_only_pays_for_new_sources(fakes, monkeypatch):
    _link_local_files(monkeypatch)
    ws = Workspace.for_session("Testland", "s1")
    fakes.search_names = ["a", "b"]
    fakes.documents(ws, ["a", "b", "c"])
    params = pipeline.ResearchParams(country="Testland", method="documents", categories=["Organizations"], target_entries=10)
    pipeline.run_research(params, ws, QuietReporter())
    assert fakes.gemini.calls == 2 and len(fakes.scored_urls) == 2

    # Follow-up research finds one new source; earlier sources stay in the list.
    fakes.search_names = ["c"]
    params.extra_queries = ["more organizations"]
    summary = pipeline.run_research(params, ws, QuietReporter())
    assert fakes.scored_urls[2:] == ["https://example.org/c.pdf"]   # only the new source triaged
    assert fakes.gemini.urls[2:] == ["https://example.org/c.pdf"]   # only the new source read
    assert summary["categories"]["Organizations"]["sources"] == 3
    assert summary["categories"]["Organizations"]["entities"] == 3
    log = json.loads(next(ws.runs_dir.glob("*.json")).read_text())
    assert "request" in log


def test_download_only_picks_pdfs_that_will_be_read(fakes, monkeypatch):
    fakes.search_names = ["a", "junk1"]
    ws = Workspace.for_session("Testland", "s1")
    downloaded = []
    monkeypatch.setattr(source_discovery, "download_pdfs",
                        lambda rows, folder, country, max_downloads=20: downloaded.extend(r["url"] for r in rows))
    monkeypatch.setattr(pipeline.read_document, "run_extractions", lambda *a, **k: {})
    params = pipeline.ResearchParams(country="Testland", method="documents", download_pdfs=True)
    pipeline.run_research(params, ws, QuietReporter())
    assert downloaded == ["https://example.org/a.pdf"]


def test_download_filter_handles_csv_text_booleans(tmp_path):
    rows = [{"url": "https://x.org/a", "is_pdf": "False"}, {"url": "https://x.org/b", "is_pdf": "False"}]
    # No PDFs -> nothing attempted (previously the text "False" counted as true).
    source_discovery.download_pdfs(rows, str(tmp_path), "Testland")
    assert all("local_path" not in r for r in rows)


def test_bad_parameters_are_rejected():
    with pytest.raises(ValueError):
        pipeline.ResearchParams(country="X", categories=["Weather"])
    with pytest.raises(ValueError):
        pipeline.ResearchParams(country="X", target_entries=0)
    assert pipeline.ResearchParams(country="X", categories=["Digital Systems", "Organizations"]).categories \
        == ["Organizations", "Digital"]


def test_login_walled_sources_are_never_scored_or_read(fakes, monkeypatch):
    fakes.search_names = ["a"]
    ws = Workspace.for_session("Testland", "s1")
    monkeypatch.setattr(pipeline.read_document, "run_extractions", lambda *a, **k: {})
    original = source_discovery.collect_sources

    def with_facebook(req, *a, **k):
        rows, plan = original(req, *a, **k)
        post = dict(rows[0], url="https://www.facebook.com/x/posts/1",
                    normalized_url="https://www.facebook.com/x/posts/1", domain="facebook.com")
        return rows + [post], plan
    monkeypatch.setattr(source_discovery, "collect_sources", with_facebook)
    pipeline.run_research(pipeline.ResearchParams(country="Testland", method="documents"), ws, QuietReporter())
    assert fakes.scored_urls == ["https://example.org/a.pdf"]
    triaged = {r["url"]: r for r in json.loads(ws.triaged_csv("Organizations").with_suffix(".json").read_text())}
    assert triaged["https://www.facebook.com/x/posts/1"]["read"] == "no"
    assert triaged["https://www.facebook.com/x/posts/1"]["triage_label"] == "unreadable"
