#!/usr/bin/env python3
"""Organizations by web research: find candidates widely, then confirm each one on real pages.

The shared engine (web_research.py) does the finding, page opening, checking and caching;
this file says what an organization row is:
    - themes for the search questions: government, development partners, NGOs, research and
      training, private sector, associations, consultancies;
    - what the model is asked about each organization (does it do sector work in the country;
      type, focus, activities, general contacts and in-country contact people);
    - extra checks: every email, phone and website must appear in the pages read, and a
      contact person must be named in connection with the country (a country director, not
      a global CEO).

Run from backend/ (uses the session's discovered sources, if any):
    python src/research_organizations.py --country Cambodia --session web-orgs
"""

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # so `common` imports work
from common.env import load_env
from common.paths import Workspace
from common.progress import Reporter, use_reporter

import merge_organizations
import web_research
from read_document import ContactDetails, ContactPerson, OrganizationType
from web_research import MAX_CANDIDATES, Candidate, WebSpec, _digits, checked_website

# The kinds of organization a country assessment covers.
ORG_GROUPS = [
    {"key": "government", "label": "Government",
     "ask": "government ministries, departments, provincial offices and public veterinary, "
            "research or extension agencies working on {sector}",
     "query": "ministry department {sector}"},
    {"key": "partners", "label": "Development partners",
     "ask": "development banks, bilateral donors, foundations and UN agencies that fund or run "
            "{sector} work",
     "query": "{sector} development partners donors"},
    {"key": "ngos", "label": "NGOs",
     "ask": "international and local NGOs and non-profits working on {sector}",
     "query": "{sector} NGO"},
    {"key": "research", "label": "Research and training",
     "ask": "universities, research institutes and agricultural or veterinary training schools "
            "working on {sector}",
     "query": "{sector} research institute university"},
    {"key": "private", "label": "Private sector",
     "ask": "private companies in {sector}: feed mills and feed suppliers, veterinary medicine and "
            "vaccine suppliers, breeding and genetics, slaughterhouses, meat and dairy processors",
     "query": "{sector} feed company veterinary supplier"},
    {"key": "associations", "label": "Associations and cooperatives",
     "ask": "{sector} producer associations, cooperatives, farmer organizations and professional "
            "(e.g. veterinary) associations",
     "query": "{sector} association cooperative"},
    {"key": "consultancies", "label": "Consultancies and service providers",
     "ask": "consulting firms and technical service providers working on {sector} projects",
     "query": "{sector} consulting firm"},
]

# Which theme each organization type covers (for the gap round).
TYPE_GROUP = {"Government": "government", "Development bank": "partners", "Donor": "partners",
              "UN agency": "partners", "NGO": "ngos", "Research institute": "research",
              "Private company": "private", "Association or cooperative": "associations"}


class FoundEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claim: str
    source: int = Field(description="Number of the source the quote is from")
    supporting_text: str = Field(description="One continuous passage copied exactly from that source")


class Assessment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["confirmed", "not_confirmed"]
    reason: str = Field(description="One sentence: why")
    country_not_shown: bool = Field(False, description=(
        "With not_confirmed: true only if the reason is that these sources don't show its work in the "
        "country (e.g. only global or other countries' pages); false for any other reason"))
    organization_name: str
    organization_type: Optional[OrganizationType] = None
    relevance: Optional[Literal["direct", "indirect"]] = None
    focus_area: Optional[str] = None
    activities: list[str] = Field(default_factory=list)
    contact_details: ContactDetails = Field(default_factory=ContactDetails)
    contact_people: list[ContactPerson] = Field(default_factory=list)
    evidence: list[FoundEvidence] = Field(default_factory=list)


def _instructions(name: str, country: str, sector: str) -> str:
    s = sector.lower()
    return f"""decision:
- "confirmed" only if the sources show this organization doing {s}-related work in {country}
  itself: funding, implementing, regulating, researching, training, advising, supplying or
  running {s} programmes, services or businesses there (past ~5 years or ongoing).
- "not_confirmed" if it is only named in passing, works on {s} only in other countries, does
  unrelated work in {country}, or the sources are about a different organization.

Then fill in what the sources support:
- organization_name: its full official name, with acronym in parentheses if the sources give one.
- relevance: "direct" if it does {s} work itself; "indirect" if only through broader work.
- focus_area: one sentence on what it does in {s} in {country}. activities: specific activities.
- contact_details: the organization's general email, phone and website, as written in the
  sources; prefer its {country} office's. Leave empty when not in the sources; never construct one.
- contact_people: only people the sources name in a role in {country}: its country director or
  representative, head of its {country} office, or the lead of its {s}/agriculture work in
  {country}; for an organization based in {country}, its head or the head of its {s} unit.
  Not global or headquarters leaders. Copy name, title, email and phone exactly as written."""


PERSON_WINDOW = 400  # characters around a contact's name that must name the country


def _in_country_person(name: str, pages: list[tuple[str, str]], country: str) -> bool:
    """True if a page names the person close to the country's name, or the page itself is about
    the country (its URL names it). Keeps a country director, drops a global CEO."""
    target, place = " ".join(name.lower().split()), country.lower()
    for url, text in pages:
        flat = " ".join(text.lower().split())
        at = flat.find(target)
        while at >= 0:
            if place in flat[max(0, at - PERSON_WINDOW): at + len(target) + PERSON_WINDOW] or place in url.lower():
                return True
            at = flat.find(target, at + 1)
    return False


def _near_country(pattern: str, pages: list[tuple[str, str]], country: str) -> bool:
    """True if a page shows the value (a regex) close to the country's name, or the page itself
    is about the country (its URL names it). Keeps a country office's number, drops a
    headquarters' number given on its global contact page."""
    place = country.lower()
    for url, text in pages:
        flat = " ".join(text.lower().split())
        for match in re.finditer(pattern, flat):
            if place in url.lower() or place in flat[max(0, match.start() - PERSON_WINDOW): match.end() + PERSON_WINDOW]:
                return True
    return False


def _phone_pattern(phone: str) -> str:
    """The phone's digits in order, allowing spaces, dashes, dots or brackets between them."""
    return r"\D{0,3}".join(_digits(phone))


def check_contacts(assessment: dict, page_text: str, page_urls: list[str],
                   pages: Optional[list[tuple[str, str]]] = None, country: str = "") -> list[str]:
    """Drop every contact value that does not appear in the pages read, and contact people not
    named in connection with the country. Returns what was dropped."""
    dropped = []
    lowered, digits = page_text.lower(), _digits(page_text)
    details = assessment["contact_details"]
    if details.get("email") and details["email"].lower() not in lowered:
        dropped.append(f"email {details['email']}")
        details["email"] = None
    if details.get("phone") and (len(_digits(details["phone"])) < 6 or _digits(details["phone"]) not in digits):
        dropped.append(f"phone {details['phone']}")
        details["phone"] = None
    if details.get("website"):
        site = checked_website(details["website"], page_text, page_urls)
        if not site:
            dropped.append(f"website {details['website']}")
        details["website"] = site
    # The organization's general email and phone must be its office in the country.
    if pages and country:
        if details.get("email") and not _near_country(re.escape(details["email"].lower()), pages, country):
            dropped.append(f"email {details['email']} (not given for {country})")
            details["email"] = None
        if details.get("phone") and not _near_country(_phone_pattern(details["phone"]), pages, country):
            dropped.append(f"phone {details['phone']} (not given for {country})")
            details["phone"] = None
    people = []
    for person in assessment["contact_people"]:
        if " ".join(person["name"].lower().split()) not in " ".join(lowered.split()):
            dropped.append(f"person {person['name']}")
            continue
        if pages and country and not _in_country_person(person["name"], pages, country):
            dropped.append(f"person {person['name']} (not named in connection with {country})")
            continue
        if person.get("email") and person["email"].lower() not in lowered:
            person["email"] = None
        if person.get("phone") and _digits(person["phone"]) not in digits:
            person["phone"] = None
        people.append(person)
    assessment["contact_people"] = people
    return dropped


def _to_entry(data: dict, candidate: Candidate, country: str) -> dict:
    return {
        "organization_name": data["organization_name"],
        "organization_type": data.get("organization_type") or (candidate.type_hint if candidate.type_hint in TYPE_GROUP else None),
        "country_coverage": country,
        "focus_area": data.get("focus_area"),
        "relevance": data.get("relevance") or "direct",
        "activities": data.get("activities") or [],
        "contact_details": data["contact_details"],
        "contact_people": data["contact_people"],
    }


SPEC = WebSpec(
    category="Organizations", items_key="organizations", name_field="organization_name",
    noun="organization", groups=ORG_GROUPS,
    listing="organization the results suggest may work on {sector} in {country}: government bodies, "
            "donors, development banks, UN agencies, NGOs, research and training institutes, companies, "
            "associations, cooperatives, consultancies. Skip people, projects, publications and websites "
            "that are not organizations.",
    question_keys='"type" (one of: Government, Development bank, Donor, UN agency, NGO, Research institute, '
                  'Private company, Association or cooperative, Other) and "website" (its official website '
                  'if you found it, else "")',
    assessment=Assessment, instructions=_instructions, to_entry=_to_entry,
    keys=merge_organizations.name_keys,
    group_of=lambda entry: TYPE_GROUP.get(entry.get("organization_type") or ""),
    check=check_contacts, contact_page=True,
    not_this="a person, project, publication, event or website, not an organization",
    screen_keep="donors, development banks, UN agencies and international NGOs active in the region, even when their {sector} work is not shown",
    version="1", cache_dir="org_research")


def research_organizations(workspace: Workspace, sector: str = "Livestock",
                           seed_orgs: Optional[list[str]] = None, max_candidates: int = MAX_CANDIDATES,
                           reporter: Optional[Reporter] = None, **options) -> dict:
    """The Organizations step: web research for the Organizations sheet (see web_research)."""
    seeds = [Candidate(name, origins={"seed"}) for name in seed_orgs or []]
    return web_research.research_category(SPEC, workspace, sector, seeds, max_candidates=max_candidates,
                                          reporter=reporter, **options)


def cli(what: str, run, merge) -> None:
    """Shared command line for the three research_* scripts."""
    load_env()
    parser = argparse.ArgumentParser(description=f"Research {what} on the web and verify each.")
    parser.add_argument("--country", required=True)
    parser.add_argument("--sector", default="Livestock")
    parser.add_argument("--session", help="session workspace id (default: the country folder)")
    parser.add_argument("--max-candidates", type=int, default=MAX_CANDIDATES)
    parser.add_argument("--no-search-questions", action="store_true")
    parser.add_argument("--no-cache", action="store_true", help="re-check candidates checked before")
    parser.add_argument("--refresh-candidates", action="store_true",
                        help="ask the search questions again instead of reusing the country's candidate list")
    args = parser.parse_args()
    workspace = (Workspace.for_session(args.country, args.session) if args.session
                 else Workspace.for_country(args.country))
    reporter = Reporter()
    with use_reporter(reporter):
        counts = run(workspace, args.sector, max_candidates=args.max_candidates, reporter=reporter,
                     search_questions=not args.no_search_questions, use_cache=not args.no_cache,
                     refresh_candidates=args.refresh_candidates)
    records, _ = merge(workspace)
    tokens = {k: v for k, v in reporter.counters.items() if k.startswith("tokens_") and "_" not in k[7:]}
    print(json.dumps({"counts": counts, "rows": len(records), "tokens": tokens,
                      "searches": {k: reporter.counters.get(k, 0) for k in ("web_searches", "grounded_searches")}},
                     indent=2))


if __name__ == "__main__":
    cli("organizations", research_organizations, merge_organizations.run_merge)
