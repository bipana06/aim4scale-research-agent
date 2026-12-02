"""Organizations by web research: candidates are checked on their own pages, and only what
the pages show reaches the sheet. No network or Gemini: search results, pages and model
answers are fakes, while page choice, quote checks, contact checks, status, caching, merging
and export run for real."""

import json

import pytest

import export_sheets
import merge_organizations
import read_document
import research_organizations as ro
import web_research as wr
from common.paths import Workspace
from research_organizations import Assessment
from web_research import Candidate

COUNTRY_PAGE = ("Heifer International Cambodia supports smallholder cattle and poultry farmers in Takeo "
                "province with animal health training.\nContact: cambodia@heifer.org, +855 23 123 456.\n"
                "Mr. Sok Dara, Country Director, Heifer International Cambodia.")
GLOBAL_PAGE = "Heifer International works in 21 countries. Our CEO is Jane Global."


def page(text: str, kind: str = "webpage") -> dict:
    return {"kind": kind, "title": "page", "pages": [{"page": None if kind == "webpage" else 1, "text": text}]}


@pytest.fixture
def web(monkeypatch, data_dir):
    """Fake search results, pages and model answers; returns a dict the test fills in."""
    fake = {"pages": {}, "results": [], "answers": {}, "asked": [], "listed": [], "questions": []}

    def load_document(workspace, url, local_file=None, use_cache=True):
        if url not in fake["pages"]:
            raise read_document.BlockedBySite(url)
        return fake["pages"][url]

    def assess(spec, model, candidate, sources, country, sector):
        fake["asked"].append((candidate.name, [s["url"] for s in sources]))
        return fake["answers"][candidate.name]

    monkeypatch.setattr(read_document, "load_document", load_document)
    monkeypatch.setattr(wr, "ask_assessment", assess)
    monkeypatch.setattr(wr, "serpapi_search", lambda query, *a, **k: list(fake["results"]))
    monkeypatch.setattr(wr, "find_related_pages", lambda url, country, contact=True: [])
    monkeypatch.setattr(wr, "candidates_from_sources",
                        lambda spec, rows, country, sector, model, reporter=None:
                        list(fake["listed"]) if spec.category == "Organizations" else list(fake.get(spec.category, [])))
    monkeypatch.setattr(wr, "candidates_from_search_question",
                        lambda spec, group, country, sector, model, reporter=None:
                        [c for c in fake["questions"] if group["key"] in c.groups and spec.category == "Organizations"])
    monkeypatch.setenv("SERPAPI_API_KEY", "test-key")
    return fake


def heifer_answer(**changes) -> Assessment:
    data = dict(
        decision="confirmed", reason="Runs cattle and poultry training in Takeo",
        organization_name="Heifer International", organization_type="NGO", relevance="direct",
        focus_area="Smallholder livestock development", activities=["animal health training"],
        contact_details={"email": "cambodia@heifer.org", "phone": "+855 23 123 456",
                         "website": "https://www.heifer.org/cambodia"},
        contact_people=[{"name": "Sok Dara", "title": "Country Director"},
                        {"name": "Jane Global", "title": "CEO"}],
        evidence=[{"claim": "Supports cattle farmers in Cambodia", "source": 1,
                   "supporting_text": "Heifer International Cambodia supports smallholder cattle and poultry farmers"}])
    data.update(changes)
    return Assessment.model_validate(data)


def run(workspace, **kwargs):
    kwargs.setdefault("gap_round", False)
    return ro.research_organizations(workspace, "Livestock", **kwargs)


def test_verified_row_keeps_only_contacts_on_its_pages(web):
    ws = Workspace.for_country("Cambodia")
    web["listed"] = [Candidate("Heifer International", "NGO", origins={"sources"})]
    web["results"] = [{"link": "https://www.heifer.org/cambodia", "title": "Heifer Cambodia",
                       "snippet": "Heifer International in Cambodia: livestock for smallholders"},
                      {"link": "https://www.heifer.org/about", "title": "About Heifer", "snippet": "Heifer International"}]
    web["pages"] = {"https://www.heifer.org/cambodia": page(COUNTRY_PAGE), "https://www.heifer.org/about": page(GLOBAL_PAGE)}
    web["answers"]["Heifer International"] = heifer_answer(
        contact_details={"email": "info@heifer-invented.org", "phone": "+855 23 123 456",
                         "website": "https://www.heifer.org/cambodia"})

    counts = run(ws)
    assert counts["verified"] == 1
    [result] = json.loads(ws.extractions_file("Organizations").read_text())
    org = result["organizations"][0]
    assert org["verification_status"] == "verified"
    assert org["contact_details"]["email"] is None            # not on any page read: dropped
    assert org["contact_details"]["phone"] == "+855 23 123 456"
    assert [p["name"] for p in org["contact_people"]] == ["Sok Dara"]  # the CEO isn't on the pages read
    assert org["evidence"][0]["found"] and org["evidence"][0]["source_url"] == "https://www.heifer.org/cambodia"
    assert web["asked"][0][1][0] == "https://www.heifer.org/cambodia"  # own page about the country first

    records, _ = merge_organizations.run_merge(ws)
    row = merge_organizations.table_rows(records)[0]
    assert row["Verification"] == "Verified"
    assert "https://www.heifer.org/cambodia" in row["Sources"]


def test_unproven_quote_requires_verification_and_shows_red(web, tmp_path):
    ws = Workspace.for_country("Cambodia")
    web["listed"] = [Candidate("Heifer International", "NGO", origins={"sources"})]
    web["results"] = [{"link": "https://www.heifer.org/cambodia", "title": "Heifer Cambodia", "snippet": "Heifer International Cambodia"}]
    web["pages"] = {"https://www.heifer.org/cambodia": page(COUNTRY_PAGE)}
    web["answers"]["Heifer International"] = heifer_answer(evidence=[
        {"claim": "Vaccinates cattle", "source": 1, "supporting_text": "Heifer vaccinated two million cattle"}])

    assert run(ws)["requires_verification"] == 1
    records, _ = merge_organizations.run_merge(ws)
    assert records[0]["verification_status"] == "requires_verification"
    wb, _ = export_sheets.build_workbook({"Organizations": records}, "Cambodia")
    sheet = wb["Organizations"]
    column = [c.value for c in sheet[1]].index("Verification") + 1
    cell = sheet.cell(row=2, column=column)
    assert cell.value == "REQUIRES VERIFICATION" and cell.font.color.rgb.endswith("C00000")


def test_not_confirmed_is_left_out(web):
    ws = Workspace.for_country("Cambodia")
    web["listed"] = [Candidate("Heifer International", origins={"sources"})]
    web["results"] = [{"link": "https://www.heifer.org/about", "title": "About", "snippet": "Heifer International"}]
    web["pages"] = {"https://www.heifer.org/about": page(GLOBAL_PAGE)}
    web["answers"]["Heifer International"] = heifer_answer(decision="not_confirmed", reason="No work in Cambodia shown")

    assert run(ws)["rejected"] == 1
    records, _ = merge_organizations.run_merge(ws)
    assert records == []


def test_snippets_alone_never_verify(web):
    ws = Workspace.for_country("Cambodia")
    web["listed"] = [Candidate("Heifer International", origins={"sources"})]
    snippet = "Heifer International Cambodia supports smallholder cattle and poultry farmers"
    web["results"] = [{"link": "https://blocked.example/heifer", "title": "Heifer Cambodia", "snippet": snippet}]
    web["answers"]["Heifer International"] = heifer_answer(evidence=[
        {"claim": "Supports cattle farmers", "source": 1, "supporting_text": snippet}])

    run(ws)
    [result] = json.loads(ws.extractions_file("Organizations").read_text())
    assert result["status"] == "requires_verification"
    assert result["organizations"][0]["evidence"][0]["origin"] == "search snippet"


def test_results_are_cached_and_earlier_results_kept(web):
    ws = Workspace.for_country("Cambodia")
    web["listed"] = [Candidate("Heifer International", origins={"sources"})]
    web["results"] = [{"link": "https://www.heifer.org/cambodia", "title": "Heifer Cambodia", "snippet": "Heifer International Cambodia"}]
    web["pages"] = {"https://www.heifer.org/cambodia": page(COUNTRY_PAGE)}
    web["answers"]["Heifer International"] = heifer_answer()
    run(ws)
    run(ws)
    assert len(web["asked"]) == 1  # the second run reused the first's answer

    web["listed"] = [Candidate("CelAgrid", origins={"sources"})]  # a follow-up run finds someone else
    web["answers"]["CelAgrid"] = heifer_answer(decision="not_confirmed", organization_name="CelAgrid")
    run(ws)
    candidates = {r["candidate"] for r in json.loads(ws.extractions_file("Organizations").read_text())}
    assert candidates == {"Heifer International", "CelAgrid"}


def test_candidates_from_all_routes_are_merged_and_capped(web):
    ws = Workspace.for_country("Cambodia")
    web["listed"] = [Candidate("Food and Agriculture Organization (FAO)", origins={"sources"}),
                     Candidate("Small Org", origins={"sources"})]
    web["questions"] = [Candidate("FAO", groups={"partners"}, origins={"search question"})]
    for name in ("Food and Agriculture Organization (FAO)", "Small Org"):
        web["answers"][name] = heifer_answer(decision="not_confirmed", organization_name=name)
    web["results"] = [{"link": "https://example.org/x", "title": "FAO Small Org", "snippet": "FAO Small Org Cambodia"}]
    web["pages"] = {"https://example.org/x": page("FAO and Small Org in Cambodia")}

    counts = run(ws, max_candidates=1)
    assert counts["candidates"] == 1
    assert web["asked"][0][0] == "Food and Agriculture Organization (FAO)"  # found twice: checked first


def test_check_contacts_matches_phone_digits_and_names():
    data = {"contact_details": {"email": "A@B.org", "phone": "(855) 23-123-456", "website": "heifer.org"},
            "contact_people": [{"name": "Sok  Dara", "title": "Director", "email": None, "phone": "999"}]}
    dropped = ro.check_contacts(data, "Write to a@b.org or call +855 23 123 456. Sok Dara, Director", [])
    assert data["contact_details"]["email"] == "A@B.org" and data["contact_details"]["phone"]
    assert data["contact_details"]["website"] is None and "website heifer.org" in dropped
    assert data["contact_people"][0]["phone"] is None  # a number not on the page is removed


def test_pdf_is_skimmed_to_pages_naming_the_organization():
    pdf = {"kind": "pdf", "pages": [{"page": n, "text": f"page {n} about cattle"} for n in range(1, 30)]}
    pdf["pages"][11]["text"] = "Heifer International trains VAHWs in Cambodia"
    text = wr.excerpt(pdf, read_document._name_patterns(["Heifer International"]), "Cambodia", ["cattle"])
    assert text == "[Page 12]\nHeifer International trains VAHWs in Cambodia"


def test_pipeline_uses_web_research_for_organizations(web, monkeypatch, fake_gemini):
    import pipeline
    web["listed"] = [Candidate("Heifer International", origins={"sources"})]
    web["results"] = [{"link": "https://www.heifer.org/cambodia", "title": "Heifer Cambodia", "snippet": "Heifer International Cambodia"}]
    web["pages"] = {"https://www.heifer.org/cambodia": page(COUNTRY_PAGE)}
    web["answers"]["Heifer International"] = heifer_answer()
    monkeypatch.setattr(pipeline.country_profile, "ensure_profile", lambda *a: (None, {}, False))
    monkeypatch.setattr(pipeline.source_discovery, "discover_sources", lambda *a, **k: [])

    ws = Workspace.for_session("Cambodia", "web")
    summary = pipeline.run_research(pipeline.ResearchParams("Cambodia", categories=["Organizations"]), ws)
    assert summary["categories"]["Organizations"]["verified"] == 1
    assert fake_gemini.calls == 0  # no document was read for Organizations
    assert summary["categories"]["Organizations"]["rows"] == 1


def test_names_differing_by_country_or_company_suffix_merge():
    keys = lambda n: merge_organizations.name_keys(n, "Cambodia")
    assert keys("Heifer International Cambodia") & keys("Heifer International (Heifer Cambodia)")
    assert keys("CamCow Co., Ltd.") & keys("CamCow")
    assert not keys("Cambodian Veterinary Association") & keys("Veterinary Association")


def test_mixed_case_acronym_and_fallback_search(web, monkeypatch):
    ws = Workspace.for_country("Cambodia")
    name = "Centre for Livestock and Agriculture Development (CelAgrid)"
    web["listed"] = [Candidate(name, origins={"sources"})]
    queries = []

    def search(query, *a, **k):
        queries.append(query)
        if query.startswith('"CelAgrid"'):
            return [{"link": "https://celagrid.org/about", "title": "About CelAgrid", "snippet": "CelAgrid in Cambodia"}]
        return [{"link": "https://facebook.com/groups/x", "title": "Agriculture group", "snippet": "farming"}]
    monkeypatch.setattr(wr, "serpapi_search", search)
    web["pages"] = {"https://celagrid.org/about": page("CelAgrid trains pig and cattle farmers across Cambodia.")}
    web["answers"][name] = heifer_answer(organization_name=name, contact_details={}, contact_people=[], evidence=[
        {"claim": "Trains farmers", "source": 1, "supporting_text": "CelAgrid trains pig and cattle farmers across Cambodia"}])

    run(ws)
    assert queries == ['"Centre for Livestock and Agriculture Development" Cambodia Livestock', '"CelAgrid" Cambodia']
    [result] = json.loads(ws.extractions_file("Organizations").read_text())
    assert result["status"] == "verified"


def test_search_out_of_credit_stops_the_step_and_saves_nothing_wrong(web, monkeypatch):
    from common.search import SearchUnavailable
    ws = Workspace.for_country("Cambodia")
    web["listed"] = [Candidate("Heifer International", origins={"sources"}), Candidate("CARE", origins={"sources"})]

    def refused(*a, **k):
        raise SearchUnavailable("SerpAPI: Your account has run out of searches.")
    monkeypatch.setattr(wr, "serpapi_search", refused)

    counts = run(ws)
    assert counts["search_stopped"] and counts["thin"] == []  # nothing is called "thin" when search was down
    assert web["asked"] == []                                  # no model call without search results
    assert json.loads(ws.extractions_file("Organizations").read_text()) == []
    assert not list((ws.country_root / "cache" / "org_research").glob("*.json"))


def test_search_errors_never_print_the_api_key(monkeypatch, capsys):
    import requests
    from common import search

    class Session:
        def get(self, url, params, timeout):
            raise requests.ConnectionError(f"failed for {url}?q=x&api_key={params['api_key']}")
    monkeypatch.setattr(search.time, "sleep", lambda s: None)
    assert search.serpapi_search("x", "SECRET123", Session(), use_cache=False) == []
    assert "SECRET123" not in capsys.readouterr().err


def test_free_pages_first_then_search_only_within_budget(web, monkeypatch):
    ws = Workspace.for_country("Cambodia")
    searches = []
    monkeypatch.setattr(wr, "serpapi_search", lambda query, *a, **k: searches.append(query) or list(web["results"]))
    # Heifer: its own website (from a search question) shows it in Cambodia -> no search at all.
    heifer = Candidate("Heifer International", website="https://www.heifer.org/cambodia", origins={"search question"})
    # Ghost: the page the search question cited doesn't name it -> ignored; then budget 0 -> no search.
    ghost = Candidate("Ghost Org", origins={"search question"},
                      mentions=[{"url": "https://example.org/other", "title": "", "snippet": "", "lead": True}])
    web["listed"] = [heifer, ghost]
    web["pages"] = {"https://www.heifer.org/cambodia": page(COUNTRY_PAGE),
                    "https://example.org/other": page("A page about something else in Cambodia")}
    web["answers"]["Heifer International"] = heifer_answer()

    counts = run(ws, search_budget=0)
    assert searches == [] and counts["new_searches"] == 0
    results = {r["candidate"]: r for r in json.loads(ws.extractions_file("Organizations").read_text())}
    assert results["Heifer International"]["status"] == "verified"
    assert results["Ghost Org"]["organizations"] == []  # nothing to read, no search allowed: no row


def test_search_spent_only_when_free_pages_fall_short(web, monkeypatch):
    ws = Workspace.for_country("Cambodia")
    searches = []
    monkeypatch.setattr(wr, "serpapi_search", lambda query, *a, **k: searches.append(query) or list(web["results"]))
    web["listed"] = [Candidate("Heifer International", origins={"sources"})]
    web["results"] = [{"link": "https://www.heifer.org/cambodia", "title": "Heifer Cambodia", "snippet": "Heifer International Cambodia"}]
    web["pages"] = {"https://www.heifer.org/cambodia": page(COUNTRY_PAGE)}
    web["answers"]["Heifer International"] = heifer_answer()
    counts = run(ws, search_budget=5)
    assert len(searches) == 1 and counts["new_searches"] == 1 and counts["verified"] == 1
