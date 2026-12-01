"""The shared step 2 engine: quote checking, skipping, caching, early stopping, failures."""

import json

import read_document
from common.paths import Workspace, canonical_category
from common.progress import QuietReporter
from conftest import FakeGemini, make_pdf, use_fake
from read_document import run_extraction


def _sources(workspace: Workspace, docs: dict[str, list[str]]) -> list[dict]:
    """Write one local PDF per URL (as if step 1 had downloaded it) and return source rows."""
    rows = []
    for name, pages in docs.items():
        pdf = make_pdf(workspace.downloads_dir / f"{name}.pdf", pages)
        rows.append({"url": f"https://example.org/{name}.pdf", "sector": "Livestock",
                     "snippet": "", "local_path": f"downloads/{pdf.name}"})
    return rows


def test_categories_and_paths(data_dir):
    assert canonical_category("digital systems") == "Digital"
    assert canonical_category("organizations") == "Organizations"
    session = Workspace.for_session("Cambodia", "s1")
    country = Workspace.for_country("Cambodia")
    assert session.extractions_file("Projects") == session.root / "extractions" / "projects.json"
    # Sessions keep their own results but share downloads with the country.
    assert session.root != country.root
    assert session.downloads_dir == country.downloads_dir


def test_quotes_are_checked_and_pages_corrected(data_dir, fake_gemini):
    ws = Workspace.for_session("Testland", "s1")
    rows = _sources(ws, {"a": ["Intro page.", "ORG: Vet Network | Vet Network trains animal health workers."]})
    rows += _sources(ws, {"b": ["ORG: Ghost Org | INVENTED quote"]})
    results = run_extraction(fake_gemini.spec(), ws, rows=rows, reporter=QuietReporter(), workers=1)

    by_url = {r["source_url"]: r for r in results}
    good = by_url["https://example.org/a.pdf"]["organizations"][0]
    assert good["unmatched_evidence_count"] == 0
    assert good["evidence"][0]["page"] == 2            # model said page 99; the quote is on page 2
    assert good["evidence"][0]["source_url"] == "https://example.org/a.pdf"
    bad = by_url["https://example.org/b.pdf"]["organizations"][0]
    assert bad["unmatched_evidence_count"] == 1        # quote not in the document is flagged, not dropped


def test_rerun_skips_extracted_sources_and_retries_failures(data_dir, fake_gemini, monkeypatch):
    ws = Workspace.for_session("Testland", "s1")
    rows = _sources(ws, {"a": ["ORG: A | A works on cattle."], "b": ["ORG: B | B works on pigs."]})
    flaky = FakeGemini(fail_urls={"https://example.org/b.pdf"})
    use_fake(monkeypatch, flaky)
    first = run_extraction(flaky.spec(), ws, rows=rows, reporter=QuietReporter(), use_cache=False)
    assert sum("error" in r for r in first) == 1

    use_fake(monkeypatch, fake_gemini)
    second = run_extraction(fake_gemini.spec(), ws, rows=rows, reporter=QuietReporter(), use_cache=False)
    assert fake_gemini.urls == ["https://example.org/b.pdf"]   # only the failed source is read again
    assert len(second) == 2 and not any("error" in r for r in second)
    saved = json.loads(ws.extractions_file("Organizations").read_text())
    assert len(saved) == 2


def test_other_session_reuses_cached_extraction(data_dir, fake_gemini):
    rows_for = lambda ws: _sources(ws, {"a": ["ORG: A | A works on cattle."]})
    s1, s2 = Workspace.for_session("Testland", "s1"), Workspace.for_session("Testland", "s2")
    run_extraction(fake_gemini.spec(), s1, rows=rows_for(s1), reporter=QuietReporter())
    reporter = QuietReporter()
    results = run_extraction(fake_gemini.spec(), s2, rows=rows_for(s2), reporter=reporter)
    assert fake_gemini.calls == 1                      # second session made no model call
    assert reporter.counters.get("documents_cached") == 1
    assert results[0]["organizations"][0]["organization_name"] == "A"


def test_cache_is_invalidated_when_the_prompt_changes(data_dir, fake_gemini):
    ws = Workspace.for_session("Testland", "s1")
    rows = _sources(ws, {"a": ["ORG: A | A works on cattle."]})
    run_extraction(fake_gemini.spec(), ws, rows=rows, reporter=QuietReporter())

    def edited_instructions(country, sector):  # different source code -> different fingerprint
        return "Extract organizations (edited wording)."

    spec = read_document.ExtractorSpec("Organizations", "organizations", read_document.DocumentExtraction,
                                       edited_instructions, read_document._merge_extractions)
    assert spec.version != fake_gemini.spec().version
    run_extraction(spec, Workspace.for_session("Testland", "s2"), rows=rows, reporter=QuietReporter())
    assert fake_gemini.calls == 2   # read again under the new prompt


def test_stops_reading_once_target_reached(data_dir, fake_gemini):
    ws = Workspace.for_session("Testland", "s1")
    rows = _sources(ws, {f"d{i}": [f"ORG: Org {i} | Org {i} vaccinates goats."] for i in range(10)})

    def two_found(results):
        return sum(len(r.get("organizations", [])) for r in results) >= 2

    results = run_extraction(fake_gemini.spec(), ws, rows=rows, workers=1, stop_when=two_found,
                             reporter=QuietReporter())
    assert len(results) == 2 and fake_gemini.calls == 2   # 8 documents never sent to the model


def test_limit_caps_new_sources(data_dir, fake_gemini):
    ws = Workspace.for_session("Testland", "s1")
    rows = _sources(ws, {f"d{i}": [f"ORG: Org {i} | Org {i} vaccinates goats."] for i in range(5)})
    run_extraction(fake_gemini.spec(), ws, rows=rows, limit=3, reporter=QuietReporter())
    assert fake_gemini.calls == 3


def test_scanned_pdf_and_bad_url_fail_without_stopping(data_dir, fake_gemini):
    ws = Workspace.for_session("Testland", "s1")
    rows = _sources(ws, {"scan": ["", ""], "ok": ["ORG: A | A works on cattle."]})
    rows.append({"url": "not-a-url", "sector": "Livestock", "snippet": "", "local_path": ""})
    reporter = QuietReporter()
    results = run_extraction(fake_gemini.spec(), ws, rows=rows, reporter=reporter)
    errors = {r["source_url"]: r["error"] for r in results if "error" in r}
    assert "needs OCR" in errors["https://example.org/scan.pdf"]
    assert "not-a-url" in errors
    assert reporter.counters["documents_processed"] == 1 and reporter.counters["documents_failed"] == 2
    assert fake_gemini.calls == 1                      # failed documents cost no model calls
