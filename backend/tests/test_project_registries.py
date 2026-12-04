"""Projects from donor registries (World Bank API, IATI Datastore) and blocked sites."""

import json

import httpx

import merge_projects
import project_registries as registries
import read_document
from common.paths import Workspace
from common.progress import QuietReporter
from conftest import make_pdf
from read_document import run_extraction

TERMS = registries.sector_terms("Livestock")

WB_LIVESTOCK = {
    "id": "P165945", "project_name": "Livestock Commercialization Project", "status": "Active",
    "boardapprovaldate": "2019-12-13T00:00:00Z", "closingdate": "6/30/2025 12:00:00 AM",
    "impagency": "Ministry of Food, Agriculture and Light Industry", "lendprojectcost": "38,000,000",
    "totalcommamt": "30000000", "sector": [{"Name": "Livestock"}, {"Name": "Agricultural markets"}],
}
WB_INSURANCE = {"id": "P088816", "project_name": "Index-Based Livestock Insurance", "status": "Closed",
                "sector": [{"Name": "Non-compulsory insurance"}], "lendprojectcost": "0"}
WB_ROADS = {"id": "P111111", "project_name": "Rural Roads", "status": "Active",
            "sector": [{"Name": "Rural and Inter-Urban Roads"}]}

IATI_ADB = {
    "iati_identifier": "XM-DAC-46004-53038-001", "title_narrative": ["Agriculture and Rural Development Project"],
    "activity_status_code": 2, "sector_code": ["31163", "31120"], "sector_percentage": [70, 30],
    "sector_narrative": ["Livestock"],
    "activity_date_type": ["1", "2", "3"], "activity_date_iso_date": ["2020-01-01T00:00:00Z",
                                                                      "2020-06-15T00:00:00Z", "2027-12-31T00:00:00Z"],
    "participating_org_narrative": ["Asian Development Bank", "Ministry of Food and Agriculture"],
    "participating_org_role": ["1", "4"], "budget_value": [1000000, 2000000], "reporting_org_narrative": ["ADB"],
}


def test_world_bank_records_become_registry_projects():
    result = registries.world_bank_result(WB_LIVESTOCK, "Livestock", TERMS)
    project = result["projects"][0]
    assert result["document_kind"] == "registry" and result["source_url"] == registries.WORLD_BANK_PAGE + "P165945"
    assert project["project_id"] == "World Bank P165945" and project["relevance"] == "direct"
    assert project["status"] == "implementing"
    assert (project["approval_date"], project["end_date"]) == ("2019-12-13", "2025-06-30")
    assert project["financing_amount"] == 38_000_000 and project["currency"] == "USD"
    # Every filled field cites the record, quoting the field as published.
    assert {e["field"] for e in project["evidence"]} >= {"project_name", "status", "end_date", "financing", "implementers"}
    assert all(e["found"] and e["origin"] == "registry" for e in project["evidence"])


def test_world_bank_relevance_from_title_or_sector_share():
    insurance = registries.world_bank_result(WB_INSURANCE, "Livestock", TERMS)["projects"][0]
    assert insurance["relevance"] == "direct"              # the title names the sector
    assert insurance["financing_amount"] is None           # zero is not reported as a figure
    budget_support = {"id": "P162402", "project_name": "Economic Management Support Operation", "status": "Closed",
                      "sector": [{"Name": "Public Administration"}, {"Name": "Livestock"}],
                      "sector1": {"Name": "Public Administration", "Percent": 90},
                      "sector2": {"Name": "Livestock", "Percent": 10}}
    assert registries.world_bank_result(budget_support, "Livestock", TERMS)["projects"][0]["relevance"] == "indirect"
    assert registries.world_bank_result(WB_ROADS, "Livestock", TERMS) is None


def test_iati_relevance_from_title_or_sector_share():
    def relevance(**record):
        result = registries.iati_result({"iati_identifier": "X-1", "title_narrative": ["Programme"], **record},
                                        "Livestock", TERMS)
        return result and result["projects"][0]["relevance"]

    assert relevance(title_narrative=["Khovsgol Dairy Project"]) == "direct"        # untagged, title says it
    assert relevance(sector_code=["31163", "25010"], sector_percentage=[60, 40]) == "direct"
    assert relevance(sector_code=["31163", "25010", "15110"], sector_percentage=[5, 60, 35]) == "indirect"
    assert relevance(sector_code=["31163", "25010"]) == "indirect"                 # share unknown
    assert relevance(sector_code=["31163"]) == "direct"                            # the only sector
    assert relevance(title_narrative=["Feed 80 Homeless People"]) is None          # "feed" alone is not livestock


def test_global_programmes_with_a_small_sector_tag_are_dropped():
    def result(**record):
        return registries.iati_result({"iati_identifier": "X-1", "title_narrative": ["Programme"],
                                       "sector_code": ["31163", "25010"], "sector_percentage": [4, 96], **record},
                                      "Livestock", TERMS, "MN")
    many = [f"C{i}" for i in range(79)] + ["MN"]
    assert result(recipient_country_code=many) is None                             # 80 countries
    assert result(recipient_country_code=["MN", "CN"], recipient_country_percentage=[1, 99]) is None
    assert result(recipient_country_code=["MN", "CN"], recipient_country_percentage=[60, 40]) is not None
    assert result(recipient_country_code=["MN"]) is not None                       # country work, kept (indirect)
    # A livestock project in many countries is still kept: the title says it.
    assert result(recipient_country_code=many, title_narrative=["Regional Livestock Programme"]) is not None


def test_iati_activity_uses_actual_dates_and_never_adds_up_budgets():
    project = registries.iati_result(IATI_ADB, "Livestock", TERMS)["projects"][0]
    assert project["relevance"] == "direct"                # DAC livestock sector code
    assert project["start_date"] == "2020-06-15"           # actual start (type 2) beats planned (type 1)
    assert project["end_date"] == "2027-12-31"
    assert project["funders"] == ["Asian Development Bank"]
    assert project["implementers"] == ["Ministry of Food and Agriculture"]
    assert project["financing_amount"] is None and "not added up" in project["financing_note"]
    assert sum(e["field"] == "start_date" for e in project["evidence"]) == 1


def test_registry_projects_replace_old_registry_results_and_keep_documents(data_dir, monkeypatch):
    ws = Workspace.for_session("Mongolia", "s1")
    document = {"source_url": "https://example.org/report.pdf", "document_kind": "pdf", "projects": [],
                "unmatched_evidence_count": 0}
    old = {"source_url": "https://registry/old", "document_kind": "registry", "projects": []}
    ws.extractions_file("Projects").parent.mkdir(parents=True)
    ws.extractions_file("Projects").write_text(json.dumps([document, old]))
    monkeypatch.setattr(registries, "country_code", lambda country: "MN")
    monkeypatch.setattr(registries, "_get_json", lambda url, params, headers=None: {"projects": {"a": WB_LIVESTOCK}})
    monkeypatch.delenv("IATI_API_KEY", raising=False)
    logs = []
    counts = registries.fetch_registry_projects(ws, "Livestock", log=logs.append)
    saved = json.loads(ws.extractions_file("Projects").read_text())
    assert counts == {"World Bank": 1}
    assert [r["source_url"] for r in saved] == ["https://example.org/report.pdf", saved[1]["source_url"]]
    assert "P165945" in saved[1]["source_url"]
    assert any("IATI skipped" in line for line in logs)    # no key: skipped with a note


def test_registry_failure_does_not_stop_the_step(data_dir, monkeypatch):
    ws = Workspace.for_session("Mongolia", "s1")
    monkeypatch.setattr(registries, "country_code", lambda country: "MN")
    logs = []
    assert registries.fetch_registry_projects(ws, "Livestock", log=logs.append)["World Bank"].startswith("failed")


def test_registry_and_document_project_merge_into_one_row():
    registry = registries.world_bank_result(WB_LIVESTOCK, "Livestock", TERMS)
    document = {"source_url": "https://example.org/pad.pdf", "projects": [{
        "project_name": "Livestock Commercialization Project (LCP)", "project_id": "P165945",
        "components": ["Animal health"], "relevance": "direct", "evidence": []}]}
    projects, _ = merge_projects.merge_projects([registry, document])
    assert len(projects) == 1 and len(projects[0]["sources"]) == 2


def test_ten_digit_numbers_are_ifad_ids_only_with_ifad_context():
    assert merge_projects.id_keys("IFAD 2000005039") == {"IFAD:2000005039"}
    assert merge_projects.id_keys("XM-DAC-41108-1100001455") == {"IFAD:1100001455"}
    assert not merge_projects.donor_ids(merge_projects.id_keys("CH-4-2008004698"))   # Swiss ID, not IFAD
    swiss = [{"source_url": f"https://registry/{n}", "projects": [{
        "project_name": "Animal Health Project", "project_id": f"CH-4-200800469{n}", "relevance": "direct",
        "evidence": []}]} for n in (8, 9)]
    assert len(merge_projects.merge_projects(swiss)[0]) == 1                          # sub-activities join


def test_blocked_site_is_labelled_and_not_requested_again(data_dir, fake_gemini, monkeypatch):
    ws = Workspace.for_session("Testland", "s1")
    ok = make_pdf(ws.downloads_dir / "ok.pdf", ["ORG: A | A works on cattle."])
    requested = []
    original = read_document.read_document

    def fetch(url, local_file=None):
        requested.append(url)
        if "blocked.org" in url:
            request = httpx.Request("GET", url)
            raise httpx.HTTPStatusError("403", request=request, response=httpx.Response(403, request=request))
        return original(url, local_file)
    monkeypatch.setattr(read_document, "read_document", fetch)
    rows = [{"url": f"https://blocked.org/page{i}", "snippet": "", "local_path": ""} for i in range(3)]
    rows.append({"url": "https://example.org/ok.pdf", "snippet": "", "local_path": f"downloads/{ok.name}"})
    reporter = QuietReporter()
    results = run_extraction(read_document.SPEC, ws, rows=rows, workers=1, reporter=reporter)

    assert [u for u in requested if "blocked.org" in u] == ["https://blocked.org/page0"]
    blocked = [r for r in results if r.get("blocked")]
    assert len(blocked) == 3 and "refused automated access" in blocked[0]["error"]
    assert reporter.counters["documents_blocked"] == 3 and reporter.counters["documents_processed"] == 1


def test_registry_rows_link_to_public_pages_and_the_publishers_documents():
    report = "https://example.org/reports/2024/mongolia-livestock-final.pdf"
    boilerplate = "https://example.org/media/general_conditions_2013.pdf"
    records = [{**IATI_ADB, "iati_identifier": f"XM-1-{i}", "document_link_url": [boilerplate]} for i in range(4)]
    records[0]["document_link_url"] = ["https://example.org/en/iati", report, boilerplate]
    results = [registries.iati_result(r, "Livestock", TERMS) for r in records]
    registries._drop_shared_links([r["projects"][0] for r in results])
    first = results[0]
    # IATI's public viewer (no API key), the publisher's own report; no landing page or boilerplate.
    assert first["source_url"] == registries.IATI_PUBLIC_PAGE + "XM-1-0"
    assert first["projects"][0]["document_links"] == [report]
    merged, _ = merge_projects.merge_projects([first])
    assert merged[0]["sources"] == [first["source_url"], report]


def test_iati_activities_sharing_a_title_and_publisher_become_one_project(monkeypatch):
    loan = {**IATI_ADB, "iati_identifier": "XM-DAC-46004-53038-001-LN1", "budget_value": [5000000],
            "activity_date_type": ["2", "3"], "activity_date_iso_date": ["2021-03-01", "2026-12-31"]}
    grant = {**IATI_ADB, "iati_identifier": "XM-DAC-46004-53038-001-GR2", "budget_value": [1000000],
             "activity_date_type": ["2", "3"], "activity_date_iso_date": ["2020-06-15", "2028-06-30"],
             "participating_org_narrative": ["Asian Development Bank", "Mongolian Agribusiness Agency"]}
    other_publisher = {**IATI_ADB, "iati_identifier": "XM-OTHER-1", "reporting_org_narrative": ["UNDP"]}
    monkeypatch.setattr(registries, "_get_json", lambda *a, **k: {"response": {"docs": [loan, grant, other_publisher]}})
    results = registries.iati_projects("MN", "Livestock", TERMS, "key")
    assert len(results) == 2  # same title from another publisher stays separate
    project = results[0]["projects"][0]
    assert project["project_id"] == "XM-DAC-46004-53038-001-GR2; XM-DAC-46004-53038-001-LN1"  # earliest first
    assert (project["start_date"], project["end_date"]) == ("2020-06-15", "2028-06-30")
    assert project["financing_amount"] is None and "not added up" in project["financing_note"]
    assert "Mongolian Agribusiness Agency" in project["implementers"]
    pages = {e["source_url"] for e in project["evidence"]}
    assert pages == {registries.IATI_PUBLIC_PAGE + "XM-DAC-46004-53038-001-LN1",
                     registries.IATI_PUBLIC_PAGE + "XM-DAC-46004-53038-001-GR2"}
