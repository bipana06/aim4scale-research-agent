#!/usr/bin/env python3
"""Projects by web research: find candidate projects widely, then confirm each on real pages.

The shared engine (web_research.py) does the finding, page opening, checking and caching;
this file says what a project row is:
    - themes for the search questions: animal health and vaccination, village animal health
      workers and extension, feed and rations, value chains and markets, One Health,
      breeding and genetics, climate and crop-livestock systems, research, policy;
    - what the model is asked about each project: is it a sector project in the country that
      is ongoing, approved or ended in the last RECENT_YEARS years; funders, implementers,
      status, dates, financing, locations, components and the digital tools it uses
      (those become Digital candidates);
    - extra check: a donor project ID must appear in the pages read.
Donor registry projects (project_registries.py) are written to the same extraction file and
merged with these by ID and name.

Run from backend/:
    python src/research_projects.py --country Cambodia --session web-orgs
"""

import re
import sys
from datetime import date
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # so `common` imports work
from common.paths import Workspace
from common.progress import Reporter

import merge_organizations
import merge_projects
import web_research
from extract_projects import DATE_HINT, ProjectField, ProjectStatus
from research_organizations import cli
from web_research import MAX_CANDIDATES, Candidate, WebSpec, checked_id

RECENT_YEARS = 3  # projects that ended before this many years ago are out of scope


def cutoff_year(recent_years: int = RECENT_YEARS) -> int:
    return date.today().year - recent_years


PROJECT_GROUPS = [
    {"key": "animal_health", "label": "Animal health and vaccination",
     "ask": "{sector} projects and programmes on animal health, vaccination and disease control",
     "query": "{sector} vaccination animal health project"},
    {"key": "vahw", "label": "Animal health workers and extension",
     "ask": "projects that train or support village animal health workers, community "
            "veterinarians or {sector} extension services",
     "query": "village animal health workers project"},
    {"key": "feed", "label": "Feed, fodder and rations",
     "ask": "projects on animal feed, fodder, forage, pasture or ration formulation for {sector}",
     "query": "{sector} feed fodder forage project"},
    {"key": "value_chains", "label": "Value chains and markets",
     "ask": "{sector} value chain, market access, processing and agribusiness projects",
     "query": "{sector} value chain project"},
    {"key": "one_health", "label": "One Health and zoonoses",
     "ask": "One Health, zoonotic disease, antimicrobial resistance and pandemic preparedness "
            "projects with an animal health component",
     "query": "One Health zoonotic disease project"},
    {"key": "breeding", "label": "Breeding and productivity",
     "ask": "{sector} breeding, genetics and productivity projects (cattle, pigs, poultry, small ruminants)",
     "query": "{sector} breeding genetics project"},
    {"key": "climate", "label": "Climate and crop-livestock systems",
     "ask": "climate resilience, natural resource or crop-livestock integration projects with a "
            "{sector} component",
     "query": "climate resilience crop-livestock project"},
    {"key": "research", "label": "Research projects",
     "ask": "{sector} research projects run by research centres, universities or research funders",
     "query": "{sector} research project ACIAR ILRI"},
    {"key": "policy", "label": "Policy and institutions",
     "ask": "{sector} policy, legislation, strategy and institutional strengthening projects",
     "query": "{sector} policy strategy support project"},
]

# Words that put a verified project under a theme (for the gap round).
GROUP_WORDS = {
    "animal_health": ["vaccin", "animal health", "disease", "veterinar"],
    "vahw": ["animal health worker", "vahw", "extension", "paravet"],
    "feed": ["feed", "fodder", "forage", "ration", "pasture"],
    "value_chains": ["value chain", "market", "agribusiness", "processing"],
    "one_health": ["one health", "zoono", "antimicrobial", "pandemic", "amr"],
    "breeding": ["breed", "genetic", "productivity"],
    "climate": ["climate", "resilien", "crop-livestock", "natural resource"],
    "research": ["research"],
    "policy": ["policy", "legislation", "strategy", "institution"],
}


class ProjectFoundEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: ProjectField = Field(description="The project field this quote supports")
    claim: str
    source: int = Field(description="Number of the source the quote is from")
    supporting_text: str = Field(description="One continuous passage copied exactly from that source")


class ProjectAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["confirmed", "not_confirmed", "out_of_period"]
    reason: str = Field(description="One sentence: why")
    country_not_shown: bool = Field(False, description=(
        "With not_confirmed: true only if the reason is that these sources don't show its work in the "
        "country (e.g. only global or other countries' pages); false for any other reason"))
    project_name: str
    project_id: Optional[str] = Field(None, description='Donor ID with the donor as written, e.g. "World Bank P180535"')
    category: Optional[str] = Field(None, description='Short theme, e.g. "Animal health; vaccination"')
    funders: list[str] = Field(default_factory=list)
    implementers: list[str] = Field(default_factory=list, description="Executing and implementing agencies")
    status: Optional[ProjectStatus] = None
    status_as_of: Optional[str] = Field(None, description=f"Date the stated status refers to. {DATE_HINT}")
    approval_date: Optional[str] = Field(None, description=DATE_HINT)
    start_date: Optional[str] = Field(None, description=DATE_HINT)
    end_date: Optional[str] = Field(None, description=f"Closing or end date. {DATE_HINT}")
    financing_amount: Optional[float] = Field(None, description="Total financing as a plain number (US$20 million -> 20000000)")
    currency: Optional[str] = None
    financing_note: Optional[str] = Field(None, description='What the amount covers, e.g. "IDA credit 15M + government 2M"')
    locations: list[str] = Field(default_factory=list, description="Provinces, districts or regions in the country")
    components: list[str] = Field(default_factory=list, description="Main components or activities")
    digital_elements: list[str] = Field(default_factory=list,
                                        description="Named digital systems, apps or platforms the project builds or uses")
    relevance: Optional[Literal["direct", "indirect"]] = None
    evidence: list[ProjectFoundEvidence] = Field(default_factory=list)


def _instructions(name: str, country: str, sector: str) -> str:
    s, since = sector.lower(), cutoff_year()
    return f"""decision:
- "confirmed" only if the sources show a project or programme in {country} (or a regional one
  covering {country}) that is about {s} or has a real {s} component (animal health, vaccination,
  animal health workers, feed, breeding, value chains, One Health, ...), and that is ongoing,
  approved or planned, or ended in {since} or later.
- "out_of_period" if it ended before {since}.
- "not_confirmed" if it is not a project (an organization, a report, a general programme with
  no {s} component), is not in {country}, or the sources are about something else.

Then fill in what the sources support (leave the rest empty):
- project_name: the project's full name, acronym in parentheses if given. project_id: the donor
  ID only if the sources print it; never invent one.
- relevance: "direct" if {s} is the project's subject or a main component; "indirect" if minor.
- status only as the sources state it; never infer it from dates. Dates as precise as given.
- financing_amount: total financing as a plain number with its currency as stated; say in
  financing_note what it covers (and whether a regional amount is {country}'s share).
- components: main components or activities, especially feed, rations, vaccination, animal
  health workers, One Health, policy. digital_elements: named digital tools it builds or uses.
- every evidence item names the field it supports; data-sheet lines ("Closing Date
  30-Jun-2030") are good evidence: quote label and value together."""


def check_project(data: dict, page_text: str, page_urls: list[str], pages=None, country: str = "") -> list[str]:
    """A donor ID that isn't printed in the pages read is dropped."""
    if data.get("project_id") and not checked_id(data["project_id"], page_text):
        dropped = [f"project ID {data['project_id']}"]
        data["project_id"] = None
        return dropped
    return []


def _year(value: Optional[str]) -> Optional[int]:
    match = re.match(r"(\d{4})", value or "")
    return int(match.group(1)) if match else None


def _to_entry(data: dict, candidate: Candidate, country: str) -> dict:
    fields = ["project_name", "project_id", "category", "funders", "implementers", "status", "status_as_of",
              "approval_date", "start_date", "end_date", "financing_amount", "currency", "financing_note",
              "locations", "components", "digital_elements", "relevance"]
    entry = {f: data.get(f) for f in fields}
    entry["relevance"] = entry["relevance"] or "direct"
    return entry


def _group_of(entry: dict) -> Optional[str]:
    text = " ".join([entry.get("category") or "", entry.get("project_name") or ""] + entry.get("components", [])).lower()
    return next((key for key, words in GROUP_WORDS.items() if any(w in text for w in words)), None)


def project_keys(name: str, country: Optional[str] = None) -> set:
    """Projects share a key if their names do (the merge step's name keys)."""
    return merge_organizations.name_keys(name, country)


SPEC = WebSpec(
    category="Projects", items_key="projects", name_field="project_name", noun="project",
    groups=PROJECT_GROUPS,
    listing="{sector} project or programme in {country} the results name (donor-funded projects, "
            "government programmes, research projects, NGO projects). Skip organizations, reports "
            "and events that are not projects.",
    question_keys='"type" (its theme in a few words), "funders" (who funds it, if found) and "id" '
                  '(its donor project ID if found, else "")',
    assessment=ProjectAssessment, instructions=_instructions, to_entry=_to_entry,
    keys=project_keys, group_of=_group_of, check=check_project, self_reference=True,
    search_with_sector=False,
    not_this="an organization, report, event, law or policy document, not a project or programme",
    screen_extra=lambda: f"is a project its name or snippet shows ended before {cutoff_year()}",
    version="1", cache_dir="project_research")


def research_projects(workspace: Workspace, sector: str = "Livestock", max_candidates: int = MAX_CANDIDATES,
                      reporter: Optional[Reporter] = None, **options) -> dict:
    """The Projects step: web research for the Projects sheet (see web_research)."""
    return web_research.research_category(SPEC, workspace, sector, max_candidates=max_candidates,
                                          reporter=reporter, **options)


if __name__ == "__main__":
    cli("projects", research_projects, merge_projects.run_merge)
