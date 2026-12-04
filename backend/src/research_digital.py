#!/usr/bin/env python3
"""Digital systems by web research: find candidate tools widely, then confirm each on real pages.

The shared engine (web_research.py) does the finding, page opening, checking and caching;
this file says what a digital row is:
    - themes for the search questions: advisory apps / SMS / hotlines, AI advisories,
      government information systems (animal ID, traceability, surveillance, registries),
      tools for vets and animal health workers, marketplaces and market information, feed
      and farm management tools, databases and data platforms, digital finance;
    - candidates handed over by the other sheets: named tools that verified projects build or
      use, and digital services that verified organizations run (an agritech company, a
      ministry's information system, an NGO's hotline);
    - what the model is asked about each tool: is it a specific digital system used, piloted
      or planned for the sector (or for farmers, including the sector's) in the country; type,
      what it does, users, operator, funders, linked projects, status, launch, scale, website;
    - extra check: the website must appear in the pages read.
When a theme has nothing verified, the workbook says so ("little or no evidence found").

Run from backend/ (after Organizations and Projects, to use what they found):
    python src/research_digital.py --country Cambodia --session web-orgs
"""

import sys
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # so `common` imports work
from common.env import triage_model
from common.paths import Workspace
from common.progress import Reporter

import merge_digital
import read_document
import web_research
from extract_digital import DATE_HINT, ToolField, ToolStatus, ToolType
from research_organizations import cli
from web_research import MAX_CANDIDATES, Candidate, WebSpec, checked_website

DIGITAL_GROUPS = [
    {"key": "advisory", "label": "Advisory apps, SMS and hotlines",
     "ask": "digital advisory and extension services for {sector} farmers: mobile apps, SMS or voice "
            "advisories, hotlines and call centres",
     "query": "{sector} farmers mobile app SMS advisory"},
    {"key": "ai", "label": "AI advisories and chatbots",
     "ask": "AI-based advisory tools and chatbots for farmers, {sector} keepers or veterinarians",
     "query": "AI chatbot farmers advisory"},
    {"key": "government", "label": "Government information systems",
     "ask": "government {sector} information systems: animal identification and traceability, disease "
            "surveillance and reporting, {sector} registries and census databases",
     "query": "{sector} information system animal disease surveillance database"},
    {"key": "vet", "label": "Tools for vets and animal health workers",
     "ask": "digital tools for veterinarians and animal health workers: case reporting apps, "
            "telemedicine, e-learning",
     "query": "veterinary app animal health workers digital"},
    {"key": "markets", "label": "Marketplaces and market information",
     "ask": "digital {sector} marketplaces, market price information and e-commerce platforms for farmers",
     "query": "{sector} market price platform farmers online"},
    {"key": "farm", "label": "Feed, ration and farm management tools",
     "ask": "digital feed and ration formulation tools, farm management and record-keeping apps for {sector}",
     "query": "feed ration app farm management {sector}"},
    {"key": "data", "label": "Databases and data platforms",
     "ask": "databases, dashboards and data platforms with {sector} data (statistics, surveys, census)",
     "query": "{sector} statistics database dashboard"},
    {"key": "finance", "label": "Digital finance and insurance",
     "ask": "digital finance, payments, credit or insurance services for {sector} farmers",
     "query": "{sector} insurance digital finance farmers"},
]

# Which theme each tool type covers (for the gap round).
TYPE_GROUP = {"Mobile app": "advisory", "SMS, voice or hotline advisory": "advisory",
              "Government information system": "government", "Web platform or marketplace": "markets",
              "Digital payments or finance": "finance"}


class ToolFoundEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: ToolField = Field(description="The tool field this quote supports")
    claim: str
    source: int = Field(description="Number of the source the quote is from")
    supporting_text: str = Field(description="One continuous passage copied exactly from that source")


class ToolAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["confirmed", "not_confirmed"]
    reason: str = Field(description="One sentence: why")
    country_not_shown: bool = Field(False, description=(
        "With not_confirmed: true only if the reason is that these sources don't show its work in the "
        "country (e.g. only global or other countries' pages); false for any other reason"))
    name: str = Field(description='Name with acronym if given, e.g. "Livestock Information System (LIS)"')
    tool_type: Optional[ToolType] = None
    description: Optional[str] = Field(None, description="What it does, in one or two sentences")
    users: list[str] = Field(default_factory=list)
    operator: Optional[str] = Field(None, description="Organization that runs or owns it")
    funders: list[str] = Field(default_factory=list)
    linked_projects: list[str] = Field(default_factory=list)
    status: Optional[ToolStatus] = None
    status_as_of: Optional[str] = Field(None, description=f"Date the stated status refers to. {DATE_HINT}")
    launch_date: Optional[str] = Field(None, description=DATE_HINT)
    scale: Optional[str] = Field(None, description='Reach as stated, e.g. "1,200 farmers in 3 provinces"')
    locations: list[str] = Field(default_factory=list)
    website: Optional[str] = None
    relevance: Optional[Literal["direct", "indirect"]] = None
    evidence: list[ToolFoundEvidence] = Field(default_factory=list)


def _instructions(name: str, country: str, sector: str) -> str:
    s = sector.lower()
    return f"""decision:
- "confirmed" only if the sources show this is a specific digital tool, system, service or data
  platform (an app, SMS/voice service, hotline, AI advisory, information system, registry,
  database, marketplace, digital finance service) that is used, piloted or planned in
  {country} for {s}, or for farmers or veterinarians in a way that covers {s}.
- "not_confirmed" if it is a general technology ("mobile phones", "social media"), an
  organization or project rather than a tool, not in {country}, unrelated to {s} and farming,
  or the sources are about something else.

Then fill in what the sources support (leave the rest empty):
- name: the tool's own name, acronym in parentheses if given.
- relevance: "direct" if built for {s} or {s} is a main use (including general farmer
  advisories that cover {s}); "indirect" if {s} barely features.
- status only as the sources state it (planned, pilot, operational, discontinued); never infer it.
- scale: reach as stated, with its numbers; never estimate. website only if the sources give it.
- every evidence item names the field it supports."""


def check_tool(data: dict, page_text: str, page_urls: list[str], pages=None, country: str = "") -> list[str]:
    """A website that isn't in the pages read is dropped."""
    if data.get("website") and not checked_website(data["website"], page_text, page_urls):
        dropped = [f"website {data['website']}"]
        data["website"] = None
        return dropped
    data["website"] = checked_website(data.get("website"), page_text, page_urls) if data.get("website") else None
    return []


def _to_entry(data: dict, candidate: Candidate, country: str) -> dict:
    fields = ["name", "tool_type", "description", "users", "operator", "funders", "linked_projects", "status",
              "status_as_of", "launch_date", "scale", "locations", "website", "relevance"]
    entry = {f: data.get(f) for f in fields}
    entry["relevance"] = entry["relevance"] or "direct"
    return entry


SPEC = WebSpec(
    category="Digital", items_key="tools", name_field="name", noun="digital tool or system",
    groups=DIGITAL_GROUPS,
    listing="digital tool, system or service the results name that serves {sector} or farmers in "
            "{country}: apps, SMS/voice services, hotlines, AI advisories, information systems, "
            "registries, databases, marketplaces, digital finance. Skip general technologies "
            "(\"mobile phones\") and organizations or projects that are not tools.",
    question_keys='"type" (kind of tool), "operator" (who runs it, if found) and "website" (its website '
                  'or app link if found, else "")',
    assessment=ToolAssessment, instructions=_instructions, to_entry=_to_entry,
    keys=merge_digital.tool_keys, words=merge_digital.tool_words, group_of=lambda entry: TYPE_GROUP.get(entry.get("tool_type") or ""),
    check=check_tool,
    not_this="an organization, project or programme, or a general technology such as mobile "
             "phones, not a specific digital tool",
    screen_keep="digital finance, banking, payment and insurance services farmers can use, and government information systems",
    version="1", cache_dir="digital_research")


# ─── Candidates handed over by the other sheets ──────────────────────────────────────────


def from_projects(workspace: Workspace) -> list[Candidate]:
    """Named tools that verified (or unconfirmed) projects build or use."""
    found = []
    for result in read_document.load_results(workspace.extractions_file("Projects")):
        for project in result.get("projects", []):
            # The project's own pages: the check reads them first (they named the tool).
            pages = [{"url": url, "title": "", "snippet": "", "names_it": True}
                     for url in dict.fromkeys(e["source_url"] for e in project.get("evidence", []) if e.get("source_url"))]
            for element in project.get("digital_elements") or []:
                if merge_digital.is_named_tool(element):
                    found.append(Candidate(element, origins={"project"}, mentions=pages,
                                           hints={"linked project": project.get("project_name")}))
    return found


class OrgTool(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(description="The tool or service's own name")
    operator: str = Field(description="The organization that runs it")


class OrgTools(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tools: list[OrgTool] = Field(default_factory=list)


def from_organizations(workspace: Workspace, sector: str, model: Optional[str] = None,
                       reporter: Optional[Reporter] = None) -> list[Candidate]:
    """Digital services that organizations found by web research run, named in their rows
    (one cheap call over every organization's focus and activities). An agritech company's
    platform, a ministry's information system or an NGO's hotline becomes a Digital candidate."""
    orgs = [(r, o) for r in read_document.load_results(workspace.extractions_file("Organizations"))
            for o in r.get("organizations", [])]
    if not orgs:
        return []
    lines = "\n".join(f"[{i}] {o['organization_name']}: {o.get('focus_area') or ''} "
                      f"Activities: {'; '.join(o.get('activities') or [])}" for i, (_, o) in enumerate(orgs, 1))
    prompt = f"""{lines}

These organizations work on {sector.lower()} in {workspace.country}. List every specific digital
tool, platform or service the descriptions say one of them runs, builds or offers (apps,
SMS/voice services, hotlines, AI advisories, information systems, registries, databases,
online marketplaces, digital finance). If an organization is itself a digital service (e.g.
an agritech platform company), list its platform. Give the tool's name and its operator.
Only tools the descriptions mention; nothing from memory. An empty list is fine."""
    try:
        answer = read_document._call_with_retry(
            lambda: web_research._ask_structured(model or triage_model(), prompt, OrgTools), reporter)
    except Exception as error:
        if reporter:
            reporter.failure("digital services of organizations", f"{type(error).__name__}: {error}")
        return []
    by_name = {o["organization_name"].lower(): (r, o) for r, o in orgs}
    found = []
    for tool in answer.tools:
        result, org = by_name.get(tool.operator.lower(), (None, None))
        pages = [{"url": url, "title": "", "snippet": "", "names_it": True}
                 for url in dict.fromkeys(e["source_url"] for e in (org or {}).get("evidence", []) if e.get("source_url"))]
        found.append(Candidate(tool.name, origins={"organization"}, mentions=pages,
                               hints={"operator": tool.operator}))
    return found


def research_digital(workspace: Workspace, sector: str = "Livestock", max_candidates: int = MAX_CANDIDATES,
                     reporter: Optional[Reporter] = None, **options) -> dict:
    """The Digital step: web research for the Digital sheet, with tools handed over by the
    Organizations and Projects steps (run those first)."""
    handed_over = from_projects(workspace) + from_organizations(workspace, sector, reporter=reporter)
    return web_research.research_category(SPEC, workspace, sector, handed_over,
                                          max_candidates=max_candidates, reporter=reporter, **options)


def run_merge(workspace: Workspace, include_indirect: bool = False):
    """Digital merge for web research: project tools were already checked one by one as
    candidates, so they are not added again unchecked."""
    return merge_digital.run_merge(workspace, include_indirect, project_elements=False)


if __name__ == "__main__":
    cli("digital systems", research_digital, run_merge)
