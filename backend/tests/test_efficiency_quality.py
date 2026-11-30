"""Reading efficiency (dedup, text cache, page selection, token counts), evidence flags,
merge fixes, triage rules and the evaluation script."""

from types import SimpleNamespace

from openpyxl import Workbook

import evaluate
import merge_organizations
import merge_projects
import read_document
import source_triage
from common.llm import TrackedClient, document_usage
from common.paths import Workspace
from common.progress import QuietReporter, use_reporter
from conftest import make_pdf
from read_document import run_extraction, select_pages, verify_evidence


def _rows(ws, names_pages):
    rows = []
    for name, pages in names_pages.items():
        pdf = make_pdf(ws.downloads_dir / f"{name}.pdf", pages)
        rows.append({"url": f"https://example.org/{name}.pdf", "sector": "Livestock", "snippet": "",
                     "local_path": f"downloads/{pdf.name}"})
    return rows


# ─── Same document, different name ───────────────────────────────────────────────────────


def test_same_content_under_another_url_is_read_once(data_dir, fake_gemini):
    ws = Workspace.for_session("Testland", "s1")
    text = ["ORG: Vet Aid | Vet Aid trains animal health workers."]
    rows = _rows(ws, {"report": text, "report-copy": text})
    reporter = QuietReporter()
    results = run_extraction(fake_gemini.spec(), ws, rows=rows, workers=1, reporter=reporter)
    assert fake_gemini.calls == 1
    duplicate = next(r for r in results if r.get("duplicate_of"))
    assert duplicate["duplicate_of"] == "https://example.org/report.pdf" and duplicate["organizations"] == []
    assert reporter.counters["documents_duplicate"] == 1


def test_cached_result_for_same_content_points_at_the_new_url(data_dir, fake_gemini):
    text = ["ORG: Vet Aid | Vet Aid trains animal health workers."]
    s1, s2 = Workspace.for_session("Testland", "s1"), Workspace.for_session("Testland", "s2")
    run_extraction(fake_gemini.spec(), s1, rows=_rows(s1, {"report": text}), reporter=QuietReporter())
    results = run_extraction(fake_gemini.spec(), s2, rows=_rows(s2, {"renamed": text}), reporter=QuietReporter())
    assert fake_gemini.calls == 1
    evidence = results[0]["organizations"][0]["evidence"][0]
    assert results[0]["source_url"] == evidence["source_url"] == "https://example.org/renamed.pdf"


def test_text_cache_parses_each_document_once(data_dir, fake_gemini, monkeypatch):
    ws = Workspace.for_session("Testland", "s1")
    rows = _rows(ws, {"a": ["ORG: A | A works on cattle."]})
    reads = []
    original = read_document.read_document
    monkeypatch.setattr(read_document, "read_document", lambda *a, **k: reads.append(a) or original(*a, **k))
    run_extraction(fake_gemini.spec(), ws, rows=rows, reporter=QuietReporter())
    other = Workspace.for_session("Testland", "s2")  # e.g. another category or session
    run_extraction(fake_gemini.spec(), other, rows=rows, reporter=QuietReporter(), use_cache=True)
    assert len(reads) == 1


# ─── Long documents ──────────────────────────────────────────────────────────────────────


def test_long_documents_send_only_relevant_pages_and_neighbours():
    filler = "Procurement schedule and accounting tables. " * 120   # ~5k characters, nothing relevant
    pages = [{"page": n, "text": filler} for n in range(1, 31)]
    pages[14]["text"] = filler + " The Ministry supports cattle vaccination and livestock farmers."
    kept = [p["page"] for p in select_pages(pages, "Organizations", "Livestock")]
    assert kept == [1, 2, 14, 15, 16]          # opening pages + the relevant page and its neighbours
    short = pages[:3]
    assert select_pages(short, "Organizations", "Livestock") == short   # short documents go whole


def test_local_language_terms_keep_non_english_pages():
    filler = "x " * 3000
    pages = [{"page": n, "text": filler} for n in range(1, 21)]
    pages[9]["text"] = filler + " ក្រសួង ចិញ្ចឹមសត្វ"
    assert 10 not in [p["page"] for p in select_pages(pages, "Organizations", "Livestock")]
    kept = [p["page"] for p in select_pages(pages, "Organizations", "Livestock", ["ចិញ្ចឹមសត្វ", "ក្រសួង", "សត្វ"])]
    assert 10 in kept


# ─── Evidence flags ──────────────────────────────────────────────────────────────────────


def test_each_quote_is_flagged_found_and_about_the_entity():
    pages = [{"page": 1, "text": "Introduction."},
             {"page": 2, "text": "The Asian Infrastructure Investment Bank (AIIB) finances the vaccine centre."},
             {"page": 3, "text": "Demand for meat and eggs keeps growing in the region. " * 40}]
    record = {"evidence": [
        {"supporting_text": "AIIB) finances the vaccine centre", "page": 9},
        {"supporting_text": "Demand for meat and eggs keeps growing", "page": 3},
        {"supporting_text": "a sentence that is not there", "page": 1},
    ]}
    not_found, unsupported = verify_evidence(record, pages, "https://x.org", ["The Asian Infrastructure Investment Bank (AIIB)"])
    found = [(e["found"], e["mentions_entity"], e["page"]) for e in record["evidence"]]
    assert found == [(True, True, 2), (True, False, 3), (False, None, 1)]
    assert (not_found, unsupported) == (1, 1)


def test_projects_may_call_themselves_the_project():
    pages = [{"page": 1, "text": "The Project will build three slaughterhouses in the north."}]
    record = {"evidence": [{"supporting_text": "will build three slaughterhouses", "page": 1}]}
    verify_evidence(record, pages, "u", ["Livestock Value Chain Project"], allow_self_reference=True)
    assert record["evidence"][0]["mentions_entity"] is True


# ─── Token accounting ────────────────────────────────────────────────────────────────────


def test_token_usage_is_counted_per_job_step_and_document():
    usage = SimpleNamespace(prompt_token_count=1000, candidates_token_count=200, thoughts_token_count=50,
                            cached_content_token_count=0, total_token_count=1250)
    fake = SimpleNamespace(models=SimpleNamespace(generate_content=lambda **k: SimpleNamespace(usage_metadata=usage)))
    client = TrackedClient(fake)
    reporter = QuietReporter()
    reporter.current_step = "extract"
    with use_reporter(reporter), document_usage() as doc:
        client.models.generate_content(model="m", contents="x")
        client.models.generate_content(model="m", contents="y")
    assert reporter.counters["tokens_input"] == 2000 and reporter.counters["tokens_thinking"] == 100
    assert reporter.counters["tokens_extract"] == 2500
    assert doc == {"tokens_input": 2000, "tokens_output": 400, "tokens_thinking": 100, "tokens_cached": 0,
                   "tokens_total": 2500, "calls": 2}
    client.models.generate_content(model="m", contents="z")   # outside a job: counted nowhere
    assert reporter.counters["tokens_total"] == 2500


# ─── Merge fixes ─────────────────────────────────────────────────────────────────────────


def _project(name, pid=None, start=None, url="https://a.org"):
    return {"project_name": name, "project_id": pid, "start_date": start, "relevance": "direct",
            "source_url": url, "evidence": [], "funders": [], "implementers": [], "locations": [],
            "components": [], "digital_elements": []}


def test_a_grant_number_does_not_split_a_project():
    groups = merge_projects.group_projects([
        _project("Cambodia Inclusive Livestock Value Chains Project (CILVCP)", "P180535"),
        _project("Cambodia Inclusive Livestock Value Chains Project (CILVCP)", "Grant No. TF0C7108"),
    ])
    assert len(groups) == 1


def test_co_financiers_names_for_one_project_are_merged():
    groups = merge_projects.group_projects([
        _project("Cambodia: Greater Mekong Subregion Cross-Border Livestock Health and Value Chains Improvement Project"),
        _project("Cross-border Livestock Health and Value-chain Infrastructure Improvement Project", "P000707"),
    ])
    assert len(groups) == 1


def test_different_donor_ids_or_phases_stay_separate():
    assert len(merge_projects.group_projects([_project("Livestock Development Project", "P111111"),
                                              _project("Livestock Development Project", "P222222")])) == 2
    assert len(merge_projects.group_projects([_project("Livestock and Pasture Development Project Phase II"),
                                              _project("Livestock and Pasture Development Project Phase III")])) == 2


def test_country_office_joins_its_organization():
    keys = merge_organizations.name_keys
    assert keys("FAO Cambodia Country Office") & keys("Food and Agriculture Organization (FAO)")
    assert not keys("WHO Collaborating Centre for Zoonoses") & keys("World Health Organization (WHO)")


# ─── Triage rules ────────────────────────────────────────────────────────────────────────


def test_listing_and_login_pages_are_not_sent_to_the_model(monkeypatch):
    sent = []
    monkeypatch.setattr(source_triage, "score_batch",
                        lambda model, rows, *a, **k: sent.extend(r["url"] for _, r in rows) or {i: (3, "ok") for i, _ in rows})
    rows = [{"url": u, "domain": u.split("/")[2]} for u in
            ["https://ngo.org/our-work", "https://ngo.org/tag/livestock/", "https://www.facebook.com/x", "https://n.org/?s=cattle"]]
    ranked, _ = source_triage.triage_rows(rows, {}, "Testland", "Livestock", "Organizations", log=lambda m: None)
    assert sent == ["https://ngo.org/our-work"]
    assert {r["url"]: r["read"] for r in ranked} == {"https://ngo.org/our-work": "yes", "https://ngo.org/tag/livestock/": "no",
                                                      "https://www.facebook.com/x": "no", "https://n.org/?s=cattle": "no"}


# ─── Evaluation ──────────────────────────────────────────────────────────────────────────


def _workbook(path, sheet, rows, title_rows=0):
    wb = Workbook()
    ws = wb.active
    ws.title = sheet
    for _ in range(title_rows):
        ws.append(["Cambodia livestock stakeholders (manual)"])
    for row in rows:
        ws.append(row)
    wb.save(path)
    return path


def test_evaluate_matches_entities_and_compares_fields(tmp_path):
    auto = _workbook(tmp_path / "auto.xlsx", "Organizations", [
        ["Type", "Organization", "Website", "Organization Email"],
        ["Government", "Ministry of Agriculture, Forestry and Fisheries (MAFF)", "https://www.maff.gov.kh", ""],
        ["UN agency", "FAO Cambodia Country Office", "http://fao.org/cambodia", "fao-kh@fao.org"],
        ["NGO", "Brand New NGO", "", ""],
    ])
    manual = _workbook(tmp_path / "manual.xlsx", "Stakeholders", [
        ["Organisation Name", "Type", "Website", "Email"],
        ["MAFF", "Government", "maff.gov.kh", "info@maff.gov.kh"],
        ["Food and Agriculture Organization (FAO)", "UN Agency", "www.fao.org", ""],
        ["Heifer International", "NGO", "heifer.org", ""],
    ], title_rows=2)
    report = evaluate.evaluate(auto, manual)["Organizations"]
    assert report["manual_count"] == 3 and report["matched_count"] == 2 and report["recall"] == 0.667
    assert report["missed"] == ["Heifer International"] and report["extra"] == ["Brand New NGO"]
    assert report["fields"]["website"]["match"] == 2
    assert report["fields"]["type"]["match"] == 2
    assert report["fields"]["email"] == {"match": 0, "different": 0, "missing in auto": 1, "only in auto": 1}
    evaluate.write_report(evaluate.evaluate(auto, manual), tmp_path / "report.xlsx")
    assert (tmp_path / "report.xlsx").exists()


def test_evaluate_handles_hand_written_sheets(tmp_path):
    """Manual sheets: several entities per cell, notes on later lines, descriptive suffixes,
    dates inside free text, and a prose sheet of "Name: description" items."""
    auto = Workbook()
    ws = auto.active
    ws.title = "Organizations"
    for row in [["Type", "Organization"], ["Research institute", "ILRI"], ["UN agency", "Food and Agricultural Organization"]]:
        ws.append(row)
    ws = auto.create_sheet("Projects")
    for row in [["Category", "Project", "Start date", "Funders"],
                ["Value chains", "Cambodia Inclusive Livestock Value Chains Project (CILVCP)", "2025-07-29 [1]", "World Bank\nGAFSP"]]:
        ws.append(row)
    ws = auto.create_sheet("Digital")
    for row in [["Type", "Name"], ["App", "Chamka App"]]:
        ws.append(row)
    auto.save(tmp_path / "auto.xlsx")

    manual = Workbook()
    ws = manual.active
    ws.title = "Organizations"
    for row in [["Type", "Organization"], ["Research", "Alliance of Bioversity International and CIAT; ILRI (Asia)\nnotes here"],
                ["UN", "FAO Cambodia"]]:
        ws.append(row)
    ws = manual.create_sheet("Projects")
    for row in [["Category", "Project", "What is being Implemented", "Involved Organization/s"],
                ["Livestock", "Inclusive Livestock Value Chains Project, World Bank", "Approved 2025, running to 2030", "World Bank"]]:
        ws.append(row)
    ws = manual.create_sheet("Digital")
    ws.append(["Digital Advisory", "- Chamka App: helps farmers manage production.\n- Many farmers still rely on paper records kept by village animal health workers."])
    manual.save(tmp_path / "manual.xlsx")

    report = evaluate.evaluate(tmp_path / "auto.xlsx", tmp_path / "manual.xlsx")
    orgs = report["Organizations"]
    assert orgs["manual_count"] == 3 and orgs["matched_count"] == 2        # the cell listed two organizations
    assert orgs["missed"] == ["Alliance of Bioversity International and CIAT"]
    projects = report["Projects"]
    assert projects["matched_count"] == 1
    assert projects["mentions"]["start date"] == {"mentioned": 1, "not mentioned": 0}
    assert projects["mentions"]["funders"] == {"mentioned": 1, "not mentioned": 1}   # GAFSP isn't in the manual row
    digital = report["Digital"]
    assert digital["narrative"] and digital["matched_count"] == 1 and digital["manual_count"] == 1
