#!/usr/bin/env python3
"""Step 1.8 (projects): projects from donors' official registries, without reading documents.

Many donor project pages refuse automated access (ADB, IFAD and UNDP returned 403 in the
Mongolia run). The same projects are published as structured data through official APIs:

    World Bank Projects API   public, no key        https://search.worldbank.org/api/v2/projects
    IATI Datastore v3         free key (IATI_API_KEY) https://api.iatistandard.org/datastore
                              (ADB, IFAD, FAO, UNDP and most donors publish to IATI)

Each registry project becomes a "registry" result in the session's projects extraction file,
shaped exactly like a document result, so merging, tables and export treat it like any other
source: the same project found in a document and in a registry becomes one row (matched by
donor ID, then by name). Registry data costs no Gemini tokens.

Evidence rules still hold: every filled field cites the registry record it came from (the
record's API URL), quoting the field as published, e.g. "closingdate: 12/31/2017". Nothing is
inferred or computed: a field the registry does not give stays empty, and IATI budgets
split over several periods are not added up.

Which projects count (the record must be for the country):
    direct    its title names the sector (e.g. "Khovsgol Dairy Project"), or the sector makes
              up at least MAIN_SHARE_PERCENT of its sector split
    indirect  the sector is tagged but only as a small share (e.g. budget support or a
              multi-country programme listing livestock among many sectors); kept, flagged
    dropped   neither

Run from backend/ (or anywhere):
    python src/project_registries.py --country Mongolia
    python src/project_registries.py --country Mongolia --session demo
"""

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote, urlsplit

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # so `common` imports work
from common.env import load_env
from common.paths import CACHE_DIR, Workspace
from read_document import SECTOR_TERMS, _save, load_results

USER_AGENT = "aim4scale-research-agent/0.1"  # we identify ourselves honestly to every API
TIMEOUT_SECONDS = 30
REGISTRY_KIND = "registry"  # document_kind of registry results

WORLD_BANK_PROJECTS = "https://search.worldbank.org/api/v2/projects"
WORLD_BANK_COUNTRIES = "https://api.worldbank.org/v2/country"
IATI_ACTIVITIES = "https://api.iatistandard.org/datastore/activity/select"

# OECD-DAC sector codes per sector, as used in IATI "sector" elements (vocabulary 1).
# Add a sector here to search IATI by its codes; without codes, titles are searched.
DAC_SECTOR_CODES = {
    "livestock": ["31163", "31195"],  # Livestock; Livestock/veterinary services
}

# Registry status words -> the extraction schema's status values.
WORLD_BANK_STATUS = {"active": "implementing", "closed": "completed", "pipeline": "pipeline",
                     "dropped": "cancelled"}
IATI_STATUS = {"1": "pipeline", "2": "implementing", "3": "completed", "4": "completed", "5": "cancelled"}
IATI_DATE_TYPES = {"1": "start_date", "2": "start_date", "3": "end_date", "4": "end_date"}  # planned/actual
IATI_ROLE_FUNDING, IATI_ROLE_IMPLEMENTING = "1", "4"
IATI_FIELDS = [
    "iati_identifier", "title_narrative", "description_narrative", "reporting_org_narrative",
    "participating_org_narrative", "participating_org_role", "activity_status_code",
    "activity_date_type", "activity_date_iso_date", "budget_value", "budget_value_currency",
    "default_currency", "sector_code", "sector_narrative", "sector_percentage", "sector_vocabulary",
    "recipient_country_code", "recipient_country_percentage", "document_link_url",
]
IATI_MAX_ROWS = 100
# Public pages for the links in the sheet: the API URLs need a key (IATI) or show raw JSON.
IATI_PUBLIC_PAGE = "https://d-portal.iatistandard.org/ctrack.html#view=act&aid="  # IATI's own viewer, no key
WORLD_BANK_PAGE = "https://projects.worldbank.org/en/projects-operations/project-detail/"
MAX_DOCUMENT_LINKS = 3  # the publisher's own documents or project pages kept per IATI activity
SHARED_LINK_LIMIT = 3   # a link given by more activities than this is boilerplate (general conditions etc.)
MAIN_SHARE_PERCENT = 20  # sector share (%) from which the sector counts as a main component
# An "indirect" activity spread over many countries is a global programme (e.g. a donor's
# private-sector fund in 80 countries), not country work: dropped when it lists more than
# MAX_INDIRECT_COUNTRIES recipient countries or gives the country under MIN_COUNTRY_SHARE %.
MAX_INDIRECT_COUNTRIES = 5
MIN_COUNTRY_SHARE = 10
# Sector words too ambiguous to mark a title on their own ("Feed 80 homeless people").
# "animal feed" still matches through "animal".
AMBIGUOUS_TITLE_TERMS = {"feed"}


class RegistryError(RuntimeError):
    """A registry could not be queried (network, HTTP error, unexpected response)."""


# ─── HTTP ────────────────────────────────────────────────────────────────────────────────


def _get_json(url: str, params: dict, headers: Optional[dict] = None, attempts: int = 3):
    """GET a JSON API, retrying rate limits and server errors with backoff."""
    for attempt in range(1, attempts + 1):
        try:
            response = httpx.get(url, params=params, timeout=TIMEOUT_SECONDS,
                                 headers={"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})})
        except httpx.HTTPError as error:
            if attempt == attempts:
                raise RegistryError(f"{type(error).__name__}: {error}") from error
        else:
            if response.status_code < 400:
                return response.json()
            if response.status_code not in (429, 500, 502, 503, 504) or attempt == attempts:
                # Never include request headers here: they may carry the API key.
                raise RegistryError(f"HTTP {response.status_code} from {url}")
        time.sleep(2 ** attempt)
    raise AssertionError("unreachable")


# ─── Shared helpers ──────────────────────────────────────────────────────────────────────


def sector_terms(sector: str, extra_terms: Optional[list[str]] = None) -> list[str]:
    """Words that mark a record as being about the sector (same list page selection uses)."""
    return SECTOR_TERMS.get(sector.lower(), [sector.lower()]) + [t.lower() for t in extra_terms or []]


def title_terms(terms: list[str]) -> list[str]:
    """Sector terms reliable enough to classify a project by its title alone."""
    return [t for t in terms if t.strip().lower() not in AMBIGUOUS_TITLE_TERMS]


def classify(title: str, terms: list[str], sector_share: Optional[float], tagged: bool) -> Optional[str]:
    """direct / indirect / None (not a sector project), from the title and the sector split.

    sector_share: % of the project tagged with the sector, None if the registry gives no split.
    tagged: the sector appears among the project's sectors at all.
    """
    if _mentions(title, title_terms(terms)):
        return "direct"
    if tagged and sector_share is not None and sector_share >= MAIN_SHARE_PERCENT:
        return "direct"
    if tagged:
        return "indirect"
    return None


def _mentions(text: str, terms: list[str]) -> bool:
    """A sector term starts a word in text ("cattle" matches "Cattle", not "scattle")."""
    text = (text or "").lower()
    return any(re.search(rf"\b{re.escape(term.strip())}", text) for term in terms if term.strip())


def country_code(country: str) -> Optional[str]:
    """ISO 3166 alpha-2 code for a country name, from the World Bank's country list (cached).

    Matching ignores case; "Viet Nam"-style official names also match on the short name the
    user typed if one contains the other. Returns None if the name isn't recognized.
    """
    cache = Path(CACHE_DIR) / "registries" / "world_bank_countries.json"
    if cache.exists():
        countries = json.loads(cache.read_text(encoding="utf-8"))
    else:
        data = _get_json(WORLD_BANK_COUNTRIES, {"format": "json", "per_page": 400})
        countries = {c["name"]: c["iso2Code"] for c in data[1] if c.get("iso2Code")}
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(countries, ensure_ascii=False), encoding="utf-8")
    wanted = country.strip().lower()
    for name, code in countries.items():
        if name.lower() == wanted:
            return code
    partial = [code for name, code in countries.items() if wanted in name.lower() or name.lower() in wanted]
    return partial[0] if len(partial) == 1 else None


def _evidence(field: str, label: str, value, url: str) -> dict:
    """An evidence item quoting one field of a registry record as published."""
    return {"field": field, "claim": f"{label}: {value}", "source_url": url, "page": None,
            "supporting_text": f"{label}: {value}", "found": True, "mentions_entity": True,
            "origin": REGISTRY_KIND}


def _result(url: str, title: str, registry: str, project: dict) -> dict:
    """A registry project shaped like one document's extraction result."""
    return {"source_url": url, "document_title": f"{registry}: {title}", "document_kind": REGISTRY_KIND,
            "registry": registry, "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "projects": [{**project, "unmatched_evidence_count": 0, "unsupported_evidence_count": 0,
                          # A donor's own published record, with its link: as good as a quote.
                          "verification_status": "verified"}],
            "unmatched_evidence_count": 0}


def _empty_project() -> dict:
    return {"project_name": None, "project_id": None, "category": None, "funders": [], "implementers": [],
            "status": None, "status_as_of": None, "approval_date": None, "start_date": None, "end_date": None,
            "financing_amount": None, "currency": None, "financing_note": None, "locations": [],
            "components": [], "digital_elements": [], "relevance": None, "evidence": []}


def _iso_date(text: Optional[str]) -> Optional[str]:
    """'12/31/2017 12:00:00 AM' or '2017-12-31T00:00:00Z' -> '2017-12-31' (None if unreadable)."""
    if not text:
        return None
    for pattern in ("%m/%d/%Y %I:%M:%S %p", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text.strip(), pattern).date().isoformat()
        except ValueError:
            continue
    return None


def _amount(text) -> Optional[float]:
    """'11,490,000' -> 11490000.0; zero or unreadable -> None."""
    try:
        value = float(str(text).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return value or None


# ─── World Bank ──────────────────────────────────────────────────────────────────────────


def world_bank_projects(country_iso2: str, sector: str, terms: list[str]) -> list[dict]:
    """Sector projects in the country from the World Bank Projects API, as registry results."""
    data = _get_json(WORLD_BANK_PROJECTS, {"format": "json", "countrycode_exact": country_iso2,
                                           "qterm": sector, "rows": 200})
    results = []
    for record in (data.get("projects") or {}).values():
        result = world_bank_result(record, sector, terms)
        if result:
            results.append(result)
    return results


def world_bank_result(record: dict, sector: str, terms: list[str]) -> Optional[dict]:
    """One World Bank API record -> a registry result, or None if it isn't a sector project."""
    project_id, name = record.get("id"), record.get("project_name")
    if not project_id or not name:
        return None
    sectors = [s.get("Name") or s.get("name") for s in record.get("sector") or [] if isinstance(s, dict)]
    tagged = any(_mentions(s, [sector.lower()]) for s in sectors if s)
    # sector1, sector2, ... carry {"Name", "Percent"}: the share of the project in each sector.
    shares = [record[k] for k in record if re.fullmatch(r"sector\d+", k) and isinstance(record[k], dict)]
    share = sum(_amount(s.get("Percent")) or 0 for s in shares if _mentions(s.get("Name", ""), [sector.lower()])) \
        if shares else None
    relevance = classify(name, terms, share, tagged)
    if relevance is None:
        return None  # matched the search only through its documents; not evidently a sector project

    url = WORLD_BANK_PAGE + quote(project_id, safe="")
    project = _empty_project()
    evidence = project["evidence"]
    project.update(project_name=name, project_id=f"World Bank {project_id}", relevance=relevance,
                   category="; ".join(s for s in sectors if s) or None, funders=["World Bank"])
    evidence.append(_evidence("project_name", "project_name", name, url))
    evidence.append(_evidence("project_id", "id", project_id, url))

    status = WORLD_BANK_STATUS.get(str(record.get("status") or "").strip().lower())
    if status:
        project.update(status=status, status_as_of=date.today().isoformat())
        evidence.append(_evidence("status", "status", record["status"], url))
    for field, key in (("approval_date", "boardapprovaldate"), ("end_date", "closingdate")):
        value = _iso_date(record.get(key))
        if value:
            project[field] = value
            evidence.append(_evidence(field, key, record[key], url))
    if record.get("impagency"):
        project["implementers"] = [record["impagency"]]
        evidence.append(_evidence("implementers", "impagency", record["impagency"], url))

    cost, commitment = _amount(record.get("lendprojectcost")), _amount(record.get("totalcommamt"))
    if cost:
        project.update(financing_amount=cost, currency="USD", financing_note="Total project cost (World Bank API)")
        evidence.append(_evidence("financing", "lendprojectcost", record["lendprojectcost"], url))
    elif commitment:
        project.update(financing_amount=commitment, currency="USD", financing_note="World Bank commitment")
        evidence.append(_evidence("financing", "totalcommamt", record["totalcommamt"], url))
    return _result(url, name, "World Bank Projects API", project)


# ─── IATI ────────────────────────────────────────────────────────────────────────────────


def iati_projects(country_iso2: str, sector: str, terms: list[str], api_key: str) -> list[dict]:
    """Sector activities in the country from the IATI Datastore v3, as registry results."""
    codes = DAC_SECTOR_CODES.get(sector.lower(), [])
    words = " OR ".join(f'"{t.strip()}"' for t in title_terms(terms) if t.strip() and " " not in t.strip()) \
        or f'"{sector}"'
    conditions = [f"title_narrative:({words})"] + ([f"sector_code:({' OR '.join(codes)})"] if codes else [])
    query = f"recipient_country_code:{country_iso2} AND ({' OR '.join(conditions)})"
    data = _get_json(IATI_ACTIVITIES, {"q": query, "fl": ",".join(IATI_FIELDS), "rows": IATI_MAX_ROWS, "wt": "json"},
                     headers={"Ocp-Apim-Subscription-Key": api_key})
    groups: dict[tuple, list[dict]] = {}
    for record in (data.get("response") or {}).get("docs", []):
        result = iati_result(record, sector, terms, country_iso2)
        if result:
            key = (_title_key(result["projects"][0]["project_name"]), _first(record.get("reporting_org_narrative")) or "")
            groups.setdefault(key, []).append(result)
    results = [_combine(group) for group in groups.values()]
    _drop_shared_links([r["projects"][0] for r in results])
    return results


def _title_key(title: str) -> str:
    return " ".join(re.findall(r"\w+", title.lower()))


def _combine(results: list[dict]) -> dict:
    """One registry result for IATI activities that share a title and publisher (a donor's
    loans, grants and tranches of one project, or its "project" and "output" records). Every
    identifier stays, with its own public page as evidence. Amounts are not added up: tranches
    and loans of one programme overlap."""
    if len(results) == 1:
        return results[0]
    # The project-level record leads (not an output or a later tranche), then the earliest start.
    results = sorted(results, key=lambda r: ("OUTPUT" in (r["projects"][0]["project_id"] or "").upper(),
                                             r["projects"][0].get("start_date") or "9999"))
    lead = {**results[0], "projects": [dict(results[0]["projects"][0])]}
    project = lead["projects"][0]
    others = [r["projects"][0] for r in results[1:]]
    project["project_id"] = "; ".join(dict.fromkeys(p["project_id"] for p in [project] + others))
    for field in ("funders", "implementers", "locations"):
        project[field] = list(dict.fromkeys(x for p in [project] + others for x in p.get(field) or []))
    project["document_links"] = list(dict.fromkeys(u for p in [project] + others for u in p.get("document_links") or []))
    starts = [p["start_date"] for p in [project] + others if p.get("start_date")]
    ends = [p["end_date"] for p in [project] + others if p.get("end_date")]
    project["start_date"] = min(starts) if starts else None
    project["end_date"] = max(ends) if ends else None
    if sum(1 for p in [project] + others if p.get("financing_amount")) > 1:
        project.update(financing_amount=None, currency=None,
                       financing_note=f"{len(results)} IATI activities (loans, grants or tranches); amounts not added up")
    seen = {(e["field"], e["claim"], e["source_url"]) for e in project["evidence"]}
    evidence = list(project["evidence"])
    for p in others:
        for e in p["evidence"]:
            if e["field"] != "project_name" and (e["field"], e["claim"], e["source_url"]) not in seen:
                seen.add((e["field"], e["claim"], e["source_url"]))
                evidence.append(e)
    project["evidence"] = evidence
    return lead


def _document_links(record: dict) -> list[str]:
    """The documents and pages the publisher links to the activity (reports, appraisals, its
    own project page), in the publisher's order. Site landing pages ("ifad.org/en/iati") are
    skipped: they don't lead to the project."""
    links = []
    for url in dict.fromkeys(str(u).strip() for u in _as_list(record.get("document_link_url"))):
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            continue
        if not re.search(r"\d", parts.path + parts.query) and parts.path.strip("/").count("/") < 2:
            continue
        links.append(url)
    return links


def _drop_shared_links(projects: list[dict]) -> None:
    """Keep each activity's first few own links; drop links that many activities share."""
    counts = Counter(url for p in projects for url in p.get("document_links", []))
    for p in projects:
        p["document_links"] = [u for u in p.get("document_links", []) if counts[u] <= SHARED_LINK_LIMIT][:MAX_DOCUMENT_LINKS]


def _first(value) -> Optional[str]:
    """Solr returns multi-valued fields as lists; take the first value."""
    if isinstance(value, list):
        return str(value[0]) if value else None
    return str(value) if value not in (None, "") else None


def _as_list(value) -> list:
    return value if isinstance(value, list) else ([] if value in (None, "") else [value])


def _iati_sector_share(record: dict, sector: str) -> tuple[Optional[float], bool]:
    """(% of the activity in the sector's DAC codes or None if unknown, tagged at all).

    sector_code and sector_percentage are parallel lists; when their lengths differ (some
    sectors published without a percentage) the split can't be trusted, so it's unknown.
    """
    codes = set(DAC_SECTOR_CODES.get(sector.lower(), []))
    sector_codes = [str(c) for c in _as_list(record.get("sector_code"))]
    tagged = bool(codes & set(sector_codes))
    percentages = _as_list(record.get("sector_percentage"))
    if not tagged or len(percentages) != len(sector_codes):
        return (100.0 if tagged and len(sector_codes) == 1 else None), tagged
    return sum(_amount(p) or 0 for c, p in zip(sector_codes, percentages) if c in codes), tagged


def _global_programme(record: dict, country_code: str) -> bool:
    """The activity covers many countries, or gives this country only a small share of it."""
    countries = [str(c).upper() for c in _as_list(record.get("recipient_country_code"))]
    if len(countries) > MAX_INDIRECT_COUNTRIES:
        return True
    shares = _as_list(record.get("recipient_country_percentage"))
    if len(countries) > 1 and len(shares) == len(countries) and country_code.upper() in countries:
        share = _amount(shares[countries.index(country_code.upper())]) or 0
        return share < MIN_COUNTRY_SHARE
    return False


def iati_result(record: dict, sector: str, terms: list[str], country_code: str = "") -> Optional[dict]:
    """One IATI activity -> a registry result, or None if it isn't a sector project."""
    identifier, name = _first(record.get("iati_identifier")), _first(record.get("title_narrative"))
    if not identifier or not name:
        return None
    relevance = classify(name, terms, *_iati_sector_share(record, sector))
    if relevance is None or (relevance == "indirect" and _global_programme(record, country_code)):
        return None

    url = IATI_PUBLIC_PAGE + quote(identifier, safe="")
    project = _empty_project()
    project["document_links"] = _document_links(record)
    evidence = project["evidence"]
    project.update(project_name=name, project_id=identifier, relevance=relevance)
    sector_names = [str(s) for s in _as_list(record.get("sector_narrative"))]
    project["category"] = "; ".join(dict.fromkeys(sector_names)) or None
    evidence.append(_evidence("project_name", "title", name, url))
    evidence.append(_evidence("project_id", "iati-identifier", identifier, url))

    status = IATI_STATUS.get(_first(record.get("activity_status_code")) or "")
    if status:
        project.update(status=status, status_as_of=date.today().isoformat())
        evidence.append(_evidence("status", "activity-status code", _first(record.get("activity_status_code")), url))

    # activity-date: types and dates are parallel lists. Actual dates (2, 4) win over planned (1, 3).
    types, dates_ = _as_list(record.get("activity_date_type")), _as_list(record.get("activity_date_iso_date"))
    chosen: dict[str, tuple[str, str]] = {}  # field -> (date type, published value)
    for date_type, value in sorted(zip(map(str, types), dates_), key=lambda pair: pair[0] in ("2", "4")):
        field = IATI_DATE_TYPES.get(date_type)
        if field and _iso_date(str(value)):
            chosen[field] = (date_type, str(value))  # sorted planned first, so actual overwrites
    for field, (date_type, value) in chosen.items():
        project[field] = _iso_date(value)
        evidence.append(_evidence(field, f"activity-date type {date_type}", value, url))

    # participating-org: names and roles are parallel lists.
    names, roles = _as_list(record.get("participating_org_narrative")), _as_list(record.get("participating_org_role"))
    for org, role in zip(names, map(str, roles)):
        field = {IATI_ROLE_FUNDING: "funders", IATI_ROLE_IMPLEMENTING: "implementers"}.get(role)
        if field and org not in project[field]:
            project[field].append(org)
            evidence.append(_evidence(field, f"participating-org role {role}", org, url))
    reporter = _first(record.get("reporting_org_narrative"))
    if reporter and not project["funders"]:
        project["funders"] = [reporter]
        evidence.append(_evidence("funders", "reporting-org", reporter, url))

    # Only a single budget is reported as the financing; several periods are not added up.
    budgets = _as_list(record.get("budget_value"))
    if len(budgets) == 1 and _amount(budgets[0]):
        currency = _first(record.get("budget_value_currency")) or _first(record.get("default_currency"))
        project.update(financing_amount=_amount(budgets[0]), currency=currency, financing_note="IATI budget")
        evidence.append(_evidence("financing", "budget value", budgets[0], url))
    elif len(budgets) > 1:
        project["financing_note"] = f"{len(budgets)} budget periods in the IATI record (not added up)"
    return _result(url, name, "IATI Datastore", project)


# ─── Step for the pipeline ───────────────────────────────────────────────────────────────


def ended_before(project: dict, since_year: Optional[int]) -> bool:
    """True if the project's end (or closing) date is before since_year. Projects with no end
    date are kept: they are usually ongoing or pipeline."""
    end = project.get("end_date") or ""
    return bool(since_year and end[:4].isdigit() and int(end[:4]) < since_year)


def fetch_registry_projects(workspace: Workspace, sector: str, extra_terms: Optional[list[str]] = None,
                            log: Callable[[str], None] = print, since_year: Optional[int] = None) -> dict:
    """Query every available registry and store the projects in the workspace's projects
    extraction file (replacing earlier registry results). One registry failing never stops
    the others or the run. since_year: leave out projects that ended before it.
    Returns {"World Bank": n, "IATI": n or a reason, ...}."""
    code = country_code(workspace.country)
    if not code:
        log(f"Registries: '{workspace.country}' isn't a country name the World Bank list recognizes; skipped")
        return {}
    terms = sector_terms(sector, extra_terms)
    sources: dict[str, Callable[[], list[dict]]] = {
        "World Bank": lambda: world_bank_projects(code, sector, terms)}
    api_key = os.environ.get("IATI_API_KEY", "").strip()
    if api_key:
        sources["IATI"] = lambda: iati_projects(code, sector, terms, api_key)
    else:
        log("Registries: IATI skipped (set IATI_API_KEY in backend/.env to include ADB, IFAD, FAO, UNDP projects)")

    found, counts = [], {}
    for name, fetch in sources.items():
        try:
            results = fetch()
        except RegistryError as error:
            log(f"Registries: {name} unavailable ({error}); continuing without it")
            counts[name] = f"failed: {error}"
            continue
        old = [r for r in results if ended_before(r["projects"][0], since_year)]
        if old:
            log(f"Registries: {name}: {len(old)} projects ended before {since_year}; left out")
            results = [r for r in results if r not in old]
        direct = sum(1 for r in results if r["projects"][0]["relevance"] == "direct")
        log(f"Registries: {name}: {len(results)} {sector.lower()} projects ({direct} direct)")
        counts[name] = len(results)
        found += results

    # Keep document results; replace earlier registry results with today's.
    output = workspace.extractions_file("Projects")
    kept = [r for r in load_results(output) if r.get("document_kind") != REGISTRY_KIND]
    if found or len(kept) != len(load_results(output)):
        _save(kept + found, output, single=False)
    return counts


def main() -> None:
    load_env()
    parser = argparse.ArgumentParser(description="Fetch sector projects from donor registries.")
    parser.add_argument("--country", required=True)
    parser.add_argument("--sector", default="Livestock")
    parser.add_argument("--session", help="session workspace id (default: the country folder itself)")
    args = parser.parse_args()
    workspace = (Workspace.for_session(args.country, args.session) if args.session
                 else Workspace.for_country(args.country))
    print(json.dumps(fetch_registry_projects(workspace, args.sector), indent=2))


if __name__ == "__main__":
    main()
