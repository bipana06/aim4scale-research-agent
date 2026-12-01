"""Reading a document once for several categories, parallel chunks, and the limit on
concurrent Gemini calls."""

import threading
import time
from types import SimpleNamespace

import extract_projects
import read_document
from common import llm
from common.paths import Workspace
from common.progress import QuietReporter
from conftest import make_pdf
from read_document import CategoryRun, ChunkRequest, build_prompt, run_extractions


def _rows(ws, names_pages):
    rows = []
    for name, pages in names_pages.items():
        pdf = make_pdf(ws.downloads_dir / f"{name}.pdf", pages)
        rows.append({"url": f"https://example.org/{name}.pdf", "sector": "Livestock", "snippet": "",
                     "local_path": f"downloads/{pdf.name}"})
    return rows


def _runs(ws, org_rows, project_rows, **kwargs):
    return [CategoryRun(read_document.SPEC, org_rows, ws.extractions_file("Organizations"), **kwargs),
            CategoryRun(extract_projects.SPEC, project_rows, ws.extractions_file("Projects"), **kwargs)]


def test_document_wanted_by_two_categories_is_read_once(data_dir, fake_gemini):
    ws = Workspace.for_session("Testland", "s1")
    shared = _rows(ws, {"report": ["ORG: Vet Aid | Vet Aid trains animal health workers.",
                                   "PROJECT: Dairy Growth | Dairy Growth supports milk collection."]})
    only_orgs = _rows(ws, {"ngo": ["ORG: Farm Help | Farm Help vaccinates goats."]})
    results = run_extractions(_runs(ws, shared + only_orgs, shared), ws, workers=1, reporter=QuietReporter())

    # Two documents, two calls: the shared report was read once for both categories.
    assert fake_gemini.calls == 2
    assert ("Organizations", "Projects") in fake_gemini.categories
    assert {o["organization_name"] for r in results["Organizations"] for o in r["organizations"]} \
        == {"Vet Aid", "Farm Help"}
    project = results["Projects"][0]
    assert project["projects"][0]["project_name"] == "Dairy Growth"
    assert project["read_with"] == ["Organizations", "Projects"]
    assert project["projects"][0]["evidence"][0]["found"] is True
    # Each category's file holds only its own records.
    assert ws.extractions_file("Projects").exists() and ws.extractions_file("Organizations").exists()


def test_cached_category_is_not_read_again_with_the_other(data_dir, fake_gemini):
    ws = Workspace.for_session("Testland", "s1")
    rows = _rows(ws, {"report": ["ORG: Vet Aid | Vet Aid trains animal health workers.",
                                 "PROJECT: Dairy Growth | Dairy Growth supports milk collection."]})
    run_extractions(_runs(ws, rows, [])[:1], ws, reporter=QuietReporter())     # Organizations only
    other = Workspace.for_session("Testland", "s2")
    run_extractions(_runs(other, rows, rows), other, reporter=QuietReporter())  # then both, elsewhere
    # The second session reused Organizations from the cache and asked only for Projects.
    assert fake_gemini.categories == [("Organizations",), ("Projects",)]


def test_category_that_reached_its_target_is_dropped_from_later_documents(data_dir, fake_gemini):
    ws = Workspace.for_session("Testland", "s1")
    rows = _rows(ws, {f"d{i}": [f"ORG: Org {i} | Org {i} vaccinates goats.",
                                f"PROJECT: Project {i} | Project {i} builds dairies."] for i in range(4)})

    def one_found(results):
        return sum(len(r.get("organizations", [])) for r in results) >= 1

    runs = _runs(ws, rows, rows)
    runs[0].stop_when = one_found
    results = run_extractions(runs, ws, workers=1, reporter=QuietReporter())
    assert fake_gemini.categories[0] == ("Organizations", "Projects")
    assert all(c == ("Projects",) for c in fake_gemini.categories[1:])   # organizations target met
    assert len(results["Organizations"]) == 1 and len(results["Projects"]) == 4


def test_long_document_chunks_are_read_in_parallel_and_merged_in_order(data_dir, fake_gemini, monkeypatch):
    monkeypatch.setattr(read_document, "MAX_CHARS_PER_CHUNK", 300)
    ws = Workspace.for_session("Testland", "s1")
    filler = "\n".join(["Annual budget table and procurement notes."] * 5)   # ~220 characters
    pages = [f"ORG: Org {i} | Org {i} runs cattle clinics.\n{filler}" for i in range(6)]
    rows = _rows(ws, {"long": pages})
    results = run_extractions(_runs(ws, rows, [])[:1], ws, reporter=QuietReporter())
    result = results["Organizations"][0]
    assert result["chunks"] == fake_gemini.calls > 1
    assert [o["organization_name"] for o in result["organizations"]] == [f"Org {i}" for i in range(6)]


def test_prompt_puts_the_document_first_and_one_section_per_category():
    request = ChunkRequest("Testland", "Livestock", "https://example.org/a.pdf", "A report", "", "[Page 1]\nText")
    prompt = build_prompt([read_document.SPEC, extract_projects.SPEC], request)
    assert prompt.startswith("<document>\n[Page 1]\nText")
    assert '## Organizations (output list "organizations")' in prompt
    assert '## Projects (output list "projects")' in prompt
    schema = read_document.combined_schema((read_document.SPEC, extract_projects.SPEC))
    assert set(schema.model_fields) == {"organizations", "projects"}


def test_gemini_calls_in_flight_are_capped(monkeypatch):
    monkeypatch.setenv("GEMINI_MAX_CONCURRENT_CALLS", "2")
    monkeypatch.setattr(llm, "_slots", None)  # rebuilt from the setting on first use
    active, peak, lock = [0], [0], threading.Lock()

    class SlowModels:
        def generate_content(self, **kwargs):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.05)
            with lock:
                active[0] -= 1
            return SimpleNamespace(usage_metadata=None)

    client = llm.TrackedClient(SimpleNamespace(models=SlowModels()))
    threads = [threading.Thread(target=client.models.generate_content) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak[0] == 2
    monkeypatch.setattr(llm, "_slots", None)
