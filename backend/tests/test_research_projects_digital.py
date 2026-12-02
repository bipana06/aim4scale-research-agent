"""Projects and Digital by web research (same engine as Organizations; same fakes)."""

import json

import export_sheets
import merge_digital
import merge_projects
import project_registries
import research_digital
import research_projects
import web_research as wr
from common.paths import Workspace
from research_digital import ToolAssessment
from research_projects import ProjectAssessment, cutoff_year
from test_research_organizations import page, web  # noqa: F401  (fixture)
from web_research import Candidate

PROJECT_PAGE = ("Cambodia Inclusive Livestock Value Chains Project (P180535). The Project will train village "
                "animal health workers and improve feed for cattle in Takeo. Closing Date 30-Jun-2030. "
                "The project uses the Livestock Information System (LIS) to record vaccinations.")


def project_answer(**changes) -> ProjectAssessment:
    data = dict(decision="confirmed", reason="Ongoing livestock project",
                project_name="Cambodia Inclusive Livestock Value Chains Project", project_id="World Bank P180535",
                end_date="2030-06-30", components=["animal health workers", "feed"],
                digital_elements=["Livestock Information System (LIS)", "mobile phones"],
                evidence=[{"field": "components", "claim": "Trains VAHWs", "source": 1,
                           "supporting_text": "The Project will train village animal health workers"}])
    data.update(changes)
    return ProjectAssessment.model_validate(data)


def setup_project(web):
    web["Projects"] = [Candidate("Cambodia Inclusive Livestock Value Chains Project", origins={"sources"})]
    web["results"] = [{"link": "https://worldbank.org/p180535", "title": "Cambodia Inclusive Livestock Value Chains",
                       "snippet": "Cambodia Inclusive Livestock Value Chains Project, cattle"}]
    web["pages"] = {"https://worldbank.org/p180535": page(PROJECT_PAGE)}


def test_project_verified_with_self_reference_and_checked_id(web):
    ws = Workspace.for_country("Cambodia")
    setup_project(web)
    web["answers"]["Cambodia Inclusive Livestock Value Chains Project"] = project_answer()
    counts = research_projects.research_projects(ws, gap_round=False)
    assert counts["verified"] == 1
    [result] = json.loads(ws.extractions_file("Projects").read_text())
    assert result["projects"][0]["project_id"] == "World Bank P180535"  # printed on the page: kept
    rows = merge_projects.table_rows(merge_projects.run_merge(ws)[0])
    assert rows[0]["Verification"] == "Verified"


def test_invented_project_id_is_dropped_and_old_projects_left_out(web):
    ws = Workspace.for_country("Cambodia")
    setup_project(web)
    web["answers"]["Cambodia Inclusive Livestock Value Chains Project"] = project_answer(project_id="ADB 99999-001")
    research_projects.research_projects(ws, gap_round=False)
    [result] = json.loads(ws.extractions_file("Projects").read_text())
    assert result["projects"][0]["project_id"] is None and "project ID ADB 99999-001" in result["dropped"]

    ws2 = Workspace.for_session("Cambodia", "old")
    web["answers"]["Cambodia Inclusive Livestock Value Chains Project"] = project_answer(
        decision="out_of_period", reason=f"Closed in {cutoff_year() - 5}")
    assert research_projects.research_projects(ws2, gap_round=False, use_cache=False)["rejected"] == 1
    assert merge_projects.run_merge(ws2)[0] == []


def test_registry_keeps_recent_and_undated_projects():
    since = cutoff_year()
    assert project_registries.ended_before({"end_date": f"{since - 1}-12-31"}, since)
    assert not project_registries.ended_before({"end_date": f"{since}-01-01"}, since)
    assert not project_registries.ended_before({"end_date": None}, since)


def test_digital_checks_tools_found_by_projects_and_reports_thin_themes(web):
    ws = Workspace.for_country("Cambodia")
    setup_project(web)
    web["answers"]["Cambodia Inclusive Livestock Value Chains Project"] = project_answer()
    research_projects.research_projects(ws, gap_round=False)

    handed = research_digital.from_projects(ws)
    assert [c.name for c in handed] == ["Livestock Information System (LIS)"]  # "mobile phones" is not a tool

    web["answers"]["Livestock Information System (LIS)"] = ToolAssessment.model_validate(dict(
        decision="confirmed", reason="Records vaccinations in Cambodia", name="Livestock Information System (LIS)",
        tool_type="Government information system", website="https://lis-invented.gov.kh",
        evidence=[{"field": "description", "claim": "Records vaccinations", "source": 1,
                   "supporting_text": "uses the Livestock Information System (LIS) to record vaccinations"}]))
    counts = research_digital.research_digital(ws, gap_round=False)
    assert counts["verified"] == 1
    assert "Advisory apps, SMS and hotlines" in counts["thin"]  # searched, nothing verified
    tools, _ = research_digital.run_merge(ws)
    assert [t["name"] for t in tools] == ["Livestock Information System (LIS)"]
    assert tools[0]["website"] == []  # not on any page read: dropped
    assert tools[0]["origin"] == merge_digital.FROM_SOURCE

    notes = wr.coverage_notes(ws)
    assert any(n.startswith("Digital: little or no evidence found for Advisory apps") for n in notes)
    wb, _ = export_sheets.build_workbook({"Digital": tools}, "Cambodia", notes=notes)
    about = " ".join(str(c.value) for c in wb["About"]["A"])
    assert "little or no evidence found" in about


def test_pipeline_runs_all_three_sheets_on_the_web(web, monkeypatch, fake_gemini):
    import pipeline
    setup_project(web)
    web["answers"]["Cambodia Inclusive Livestock Value Chains Project"] = project_answer()
    web["answers"]["Livestock Information System (LIS)"] = ToolAssessment.model_validate(dict(
        decision="confirmed", reason="ok", name="Livestock Information System (LIS)",
        evidence=[{"field": "description", "claim": "Records vaccinations", "source": 1,
                   "supporting_text": "uses the Livestock Information System (LIS) to record vaccinations"}]))
    monkeypatch.setattr(pipeline.country_profile, "ensure_profile", lambda *a: (None, {}, False))
    monkeypatch.setattr(pipeline.source_discovery, "discover_sources", lambda *a, **k: [])

    ws = Workspace.for_session("Cambodia", "all-web")
    summary = pipeline.run_research(pipeline.ResearchParams(
        "Cambodia", categories=["Organizations", "Projects", "Digital"], use_registries=False), ws)
    assert fake_gemini.calls == 0  # no document read end to end
    assert summary["categories"]["Projects"]["rows"] == 1
    assert summary["categories"]["Digital"]["rows"] == 1


def test_registry_rows_in_the_projects_file_do_not_break_the_step(web):
    ws = Workspace.for_country("Cambodia")
    output = ws.extractions_file("Projects")
    output.parent.mkdir(parents=True, exist_ok=True)
    registry = {"source_url": "https://projects.worldbank.org/P1", "document_kind": "registry",
                "projects": [{"project_name": "Registry Livestock Project", "verification_status": "verified"}]}
    output.write_text(json.dumps([registry]))
    setup_project(web)
    web["answers"]["Cambodia Inclusive Livestock Value Chains Project"] = project_answer()
    counts = research_projects.research_projects(ws, gap_round=False)
    assert counts["verified"] == 1
    saved = json.loads(output.read_text())
    assert any(r.get("document_kind") == "registry" for r in saved)  # registry rows kept
