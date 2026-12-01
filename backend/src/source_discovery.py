#!/usr/bin/env python3
"""
Script 1: Web Research and Source Discovery (SerpAPI)
=====================================================

Takes country + sector + category (+ optional country profile from script 0),
builds a query plan, searches Google through SerpAPI, classifies and
de-duplicates results, and saves discovered_sources.csv / .json plus a run log.

Categories match the three output sheets:
    Organizations | Projects | Digital   (Policy is optional context)

  - uses the country profile (agency, frontline worker term, local languages)
  - queries picked round-robin across themes (no theme is dropped by max_queries)
  - category-specific ranking, source_tier field
  - donor-database queries (site:) for Projects
  - local-language queries, seed-organization queries
  - cached, paginated search; run log
  - no country-specific hardcoding in domain rules

Run:
    python source_discovery.py --country Cambodia --sector Livestock --category Organizations
    python source_discovery.py --country Tajikistan --category Projects --mode quick
    python source_discovery.py --country Cambodia --category Organizations --seed-orgs "AVSF,CelAgrid"
"""

import argparse
import csv
import ipaddress
import json
import os
import re
import string
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse
import hashlib

import requests

from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common.env import load_env
from common.paths import (Workspace, downloads_dir, profile_path, relative_to_country, runs_dir, show,
                          sources_csv)

from common.search import max_concurrent_searches, serpapi_search, STATS

# --------------------------------------------------------------------------- #
# 1. Defaults
# --------------------------------------------------------------------------- #

research_request = {
    "country": "Cambodia",
    "sector": "Livestock",
    "category": "Organizations",
    "research_mode": "standard",   # quick | standard | comprehensive
}

# --------------------------------------------------------------------------- #
# 2. Query templates: (theme, template)
#
#    Placeholders: {country} {sector} {agency} {agency_acronym} {worker}
#    A template needing a placeholder the profile cannot fill is skipped.
#    Queries are picked round-robin across themes, so every theme gets a turn
#    before any theme gets a second query.
# --------------------------------------------------------------------------- #

QUERY_TEMPLATES = {
    "Organizations": [
        ("government", "{country} government agencies responsible for {sector}"),
        ("government", "{agency} {country} {sector}"),
        ("ngo", "{country} {sector} NGOs and INGOs"),
        ("partners", "{country} {sector} development partners"),
        ("research", "{country} {sector} research institutes and universities"),
        ("producers", "{country} {sector} producer associations and cooperatives"),
        ("private", "{country} {sector} private sector companies"),
        ("services", "{country} {sector} technical and advisory service providers"),
        ("frontline", "{country} {worker} programs organizations"),
        ("extension", "{country} {sector} extension organizations"),
        ("un", "FAO {country} {sector} organizations"),
    ],
    "Projects": [
        ("donor", "{country} {sector} projects World Bank ADB IFAD"),
        ("donor", "{country} {sector} donor funded programs"),
        ("government", "{agency} {country} {sector} project"),
        ("evaluation", "{country} {sector} project evaluation report pdf"),
        ("valuechain", "{country} {sector} value chain projects"),
        ("bilateral", "{country} {sector} USAID GIZ FAO JICA KOICA projects"),
        ("investment", "{country} {sector} government investment programs"),
        ("frontline", "{country} {worker} project training"),
        ("progress", "{country} {sector} project implementation progress report"),
    ],
    "Digital": [
        ("platforms", "{country} {sector} digital platforms"),
        ("registry", "{country} {sector} animal traceability identification system"),
        ("health_info", "{country} {sector} animal health information system"),
        ("apps", "{country} {sector} mobile applications for farmers"),
        ("advisory", "{country} {sector} digital advisory services farmers"),
        ("sms", "{country} {sector} extension services mobile SMS voice"),
        ("startups", "{country} {sector} agritech startups"),
        ("helpline", "{country} {sector} farmer helpline hotline advisory"),
        ("data", "{country} agriculture digital infrastructure data platform"),
        ("government", "{agency} {country} digital system"),
    ],
    "Policy": [
        ("policy", "{country} {sector} policy"),
        ("strategy", "{country} {sector} national strategy and development plan"),
        ("law", "{country} {sector} law regulation animal health"),
        ("digital", "{country} agriculture digital strategy policy"),
        ("roadmap", "{country} {sector} development roadmap pdf"),
    ],
}

# Donor project databases, searched with the site: operator (Projects only).
DONOR_SITES = [
    "projects.worldbank.org",
    "adb.org/projects",
    "ifad.org",
    "fao.org",
    "giz.de",
    "jica.go.jp",
]

# --------------------------------------------------------------------------- #
# 3. Modes
# --------------------------------------------------------------------------- #

MODES = {
    "quick":         {"max_queries": 4,  "results_per_query": 5,  "site_queries": 2, "local_queries": 1, "seed_queries": 3},
    "standard":      {"max_queries": 7,  "results_per_query": 10, "site_queries": 4, "local_queries": 2, "seed_queries": 8},
    "comprehensive": {"max_queries": 12, "results_per_query": 15, "site_queries": 6, "local_queries": 4, "seed_queries": 20},
}

COMPREHENSIVE_EXTRAS = [
    "{country} {sector} {category} report filetype:pdf",
    "{country} {sector} {category} annual report",
    "{country} {sector} government report pdf",
]

# --------------------------------------------------------------------------- #
# 4. Source classification (domain clues only, NOT verified organization types)
# --------------------------------------------------------------------------- #

MULTILATERAL_DOMAINS = [
    "worldbank.org", "adb.org", "fao.org", "ifad.org", "undp.org", "unicef.org",
    "wfp.org", "woah.org", "oie.int", "afdb.org", "iadb.org", "ebrd.com",
    "cgiar.org", "ilri.org", "usaid.gov", "giz.de", "jica.go.jp",
    "ec.europa.eu", "gatesfoundation.org", "un.org", "oecd.org", "gsma.com",
    "aiib.org", "iatiregistry.org",
]
ACADEMIC_DOMAINS = [
    "researchgate.net", "sciencedirect.com", "springer.com", "tandfonline.com",
    "mdpi.com", "nih.gov", "jstor.org", "scholar.google.com",
]
NEWS_DOMAINS = [
    "reuters.com", "bbc.com", "bbc.co.uk", "bloomberg.com", "theguardian.com",
    "aljazeera.com", "devex.com", "apnews.com",
]
GENERIC_GOV_RE = re.compile(r"(\.gov(\.[a-z]{2})?$)|(\.go\.[a-z]{2}$)|(\.gouv\.)|(\.gob\.)|(\.govt\.)")
ACADEMIC_RE = re.compile(r"(\.edu(\.[a-z]{2})?$)|(\.ac\.[a-z]{2}$)")
NEWS_TOKEN_RE = re.compile(r"(^|[.\-])(news|times|post|daily|gazette|herald)([.\-]|$)")

DATE_PATTERNS = [
    re.compile(r"\b(20\d{2})-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])\b"),
    re.compile(r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+(?:\d{1,2},?\s+)?20\d{2}\b", re.I),
    re.compile(r"\b20\d{2}\b"),
]
TRACKING_PARAMS = ("utm_", "fbclid", "gclid", "mc_cid", "mc_eid")


def host_matches(host: str, domains: list[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def classify_source(url: str, gov_domains: list[str]) -> str:
    """Provisional domain classification. Does NOT verify organization type."""
    host = urlparse(url).netloc.lower().removeprefix("www.")
    if GENERIC_GOV_RE.search(host) or host_matches(host, gov_domains):
        return "Government domain"
    if host_matches(host, MULTILATERAL_DOMAINS):
        return "Multilateral / donor domain"
    if ACADEMIC_RE.search(host) or host_matches(host, ACADEMIC_DOMAINS):
        return "Academic / research-associated domain"
    if host_matches(host, NEWS_DOMAINS) or NEWS_TOKEN_RE.search(host):
        return "News / media-associated domain"
    if host.endswith(".org"):
        return "Non-profit-associated domain"
    if host.endswith((".com", ".io", ".co")):
        return "Commercial-associated domain"
    return "Other / unknown"


def source_tier(domain_type: str) -> str:
    return "primary" if domain_type.startswith(("Government", "Multilateral")) else "secondary"


# --------------------------------------------------------------------------- #
# 5. URL helpers
# --------------------------------------------------------------------------- #

def normalize_url(url: str) -> str:
    try:
        p = urlparse(url.strip())
        host = p.netloc.lower().removeprefix("www.")
        path = p.path.rstrip("/") or "/"
        query = [(k, v) for k, v in parse_qsl(p.query)
                 if not k.lower().startswith(TRACKING_PARAMS)]
        return urlunparse(("https", host, path, "", urlencode(sorted(query)), ""))
    except Exception:
        return url.strip()


def is_valid_http_url(url: str) -> bool:
    try:
        p = urlparse(url)
        return p.scheme.lower() in ("http", "https") and bool(p.hostname)
    except Exception:
        return False


def is_safe_download_url(url: str) -> bool:
    """Basic SSRF safeguard: blocks localhost and literal private IPs."""
    if not is_valid_http_url(url):
        return False
    host = urlparse(url).hostname.lower()
    if host == "localhost":
        return False
    try:
        if not ipaddress.ip_address(host).is_global:
            return False
    except ValueError:
        pass
    return True


def is_pdf(url: str) -> bool:
    return urlparse(url).path.lower().endswith(".pdf")


def extract_date(result: dict) -> tuple[str, str]:
    if result.get("date"):
        return str(result["date"]), "search_result"
    text = " ".join([result.get("title", ""), result.get("snippet", "")])
    for pattern in DATE_PATTERNS:
        m = pattern.search(text)
        if m:
            return m.group(0), "inferred_from_text"
    return "", ""


# --------------------------------------------------------------------------- #
# 6. Country profile
# --------------------------------------------------------------------------- #

def safe_filename(text: str, maxlen: int = 80) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("_")[:maxlen] or "document"


def load_profile(req: dict, path: Optional[str]) -> dict:
    path = path or str(profile_path(req["country"], req["sector"]))
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            print(f"Using country profile: {show(path)}")
            return json.load(f)
    print("No country profile found. Run country_profile.py for better queries "
          "(continuing with generic queries).")
    return {}


def profile_context(req: dict, profile: dict) -> dict:
    ctx = {"country": req["country"], "sector": req["sector"].lower(),
           "category": req["category"].lower()}
    agencies = profile.get("government_agencies") or []
    if agencies:
        ctx["agency"] = agencies[0].get("name") or ""
        ctx["agency_acronym"] = agencies[0].get("acronym") or ""
    worker = profile.get("frontline_worker_term") or {}
    if worker.get("term"):
        ctx["worker"] = worker["term"]
    return {k: v for k, v in ctx.items() if v}


def render(template: str, ctx: dict) -> Optional[str]:
    """Fill a template, or return None if a placeholder is unavailable."""
    fields = [f for _, f, _, _ in string.Formatter().parse(template) if f]
    if any(f not in ctx for f in fields):
        return None
    return template.format(**ctx)


# --------------------------------------------------------------------------- #
# 7. Query plan
# --------------------------------------------------------------------------- #

def pick_round_robin(items: list[tuple[str, str]], n: int) -> list[str]:
    """Pick up to n queries, one per theme in turn."""
    themes: dict[str, list[str]] = {}
    for theme, q in items:
        themes.setdefault(theme, []).append(q)
    picked: list[str] = []
    while len(picked) < n and any(themes.values()):
        for theme in list(themes):
            if themes[theme] and len(picked) < n:
                picked.append(themes[theme].pop(0))
    return picked


def build_plan(req: dict, profile: dict, seed_orgs: list[str],
               extra_queries: Optional[list[str]] = None) -> list[dict]:
    """Return a list of {query, language, kind, results}.

    extra_queries: extra searches asked for by the user (e.g. when expanding research),
    run first so they are never cut by the mode's limits.
    """
    category, mode_name = req["category"], req["research_mode"]
    if category not in QUERY_TEMPLATES:
        raise ValueError(f"Unknown category '{category}'. Choose from: {list(QUERY_TEMPLATES)}")
    if mode_name not in MODES:
        raise ValueError(f"Unknown research mode: {mode_name}")
    mode = MODES[mode_name]
    ctx = profile_context(req, profile)
    country, sector = ctx["country"], ctx["sector"]

    rendered = [(t, r) for t, tpl in QUERY_TEMPLATES[category]
                if (r := render(tpl, ctx))]
    plan = [{"query": q.strip(), "language": "en", "kind": "user",
             "results": mode["results_per_query"]}
            for q in (extra_queries or []) if q.strip()]
    plan += [{"query": q, "language": "en", "kind": "template",
              "results": mode["results_per_query"]}
             for q in pick_round_robin(rendered, mode["max_queries"])]

    if mode_name == "comprehensive":
        for tpl in COMPREHENSIVE_EXTRAS:
            plan.append({"query": tpl.format(country=country, sector=sector, category=category.lower()),
                         "language": "en", "kind": "template", "results": mode["results_per_query"]})

    if category == "Projects":
        for site in DONOR_SITES[:mode["site_queries"]]:
            plan.append({"query": f"{country} {sector} site:{site}", "language": "en",
                         "kind": "donor_site", "results": 5})

    local = [t for t in (profile.get("local_sector_terms") or [])
             if t.get("language_code") and t["language_code"] != "en" and t.get("term")]
    for t in local[:mode["local_queries"]]:
        plan.append({"query": f"{t['term']} {country}", "language": t["language_code"],
                     "kind": "local_language", "results": 5})

    if category == "Organizations":
        orgs = list(dict.fromkeys(seed_orgs + (profile.get("known_organizations") or [])))
        for org in orgs[:mode["seed_queries"]]:
            plan.append({"query": f"{org} {country} {sector}", "language": "en",
                         "kind": "seed_org", "results": 3})

    seen, unique = set(), []
    for item in plan:
        key = (item["query"], item["language"])
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique


# --------------------------------------------------------------------------- #
# 8. Collect, classify, de-duplicate
# --------------------------------------------------------------------------- #

def rank_key(row: dict, category: str) -> tuple:
    pos = row["search_position"] or 999
    is_news = row["domain_type"].startswith("News")
    if category in ("Projects", "Policy"):
        return (row["source_tier"] != "primary", not row["is_pdf"], pos)
    if category == "Organizations":
        return (is_news, -row["query_match_count"], pos)
    return (is_news, -row["query_match_count"], pos)  # Digital


def collect_sources(req: dict, api_key: str, profile: dict, seed_orgs: list[str],
                    use_cache: bool, extra_queries: Optional[list[str]] = None) -> tuple[list[dict], list[dict]]:
    plan = build_plan(req, profile, seed_orgs, extra_queries)
    gov_domains = profile.get("government_domains") or []
    print(f"\n{len(plan)} queries for {req['country']} / {req['sector']} / {req['category']}\n")

    seen: dict[str, dict] = {}
    raw_count = 0

    # Run the searches in parallel (each is a network round trip of a second or more), then
    # merge their results in plan order, so the outcome is the same as running them one by
    # one. requests.Session is not guaranteed thread-safe, so each thread gets its own.
    local = threading.local()
    sessions: list[requests.Session] = []
    sessions_lock = threading.Lock()

    def search(step: dict) -> list[dict]:
        if not hasattr(local, "session"):
            local.session = requests.Session()
            with sessions_lock:
                sessions.append(local.session)
        return serpapi_search(step["query"], api_key, local.session, max_results=step["results"],
                              language=step["language"], use_cache=use_cache)

    try:
        with ThreadPoolExecutor(max_workers=max_concurrent_searches(), thread_name_prefix="search") as pool:
            all_results = list(pool.map(search, plan))  # map keeps plan order
    finally:
        for session in sessions:
            session.close()

    for i, (step, results) in enumerate(zip(plan, all_results), 1):
        print(f"[{i}/{len(plan)}] ({step['kind']}, {step['language']}) {step['query']}: {len(results)} results")
        raw_count += len(results)

        for result in results:
            url = result.get("link", "")
            if not is_valid_http_url(url):
                continue
            normalized = normalize_url(url)
            try:
                position = int(result.get("position"))
            except (TypeError, ValueError):
                position = None

            if normalized in seen:
                prev = seen[normalized]
                if step["query"] not in prev["queries_matched"]:
                    prev["queries_matched"].append(step["query"])
                prev["query_match_count"] = len(prev["queries_matched"])
                if position is not None and (prev["search_position"] is None
                                             or position < prev["search_position"]):
                    prev["search_position"] = position
                continue

            date, date_source = extract_date(result)
            domain_type = classify_source(url, gov_domains)
            seen[normalized] = {
                "title": (result.get("title") or "").strip(),
                "url": url,
                "normalized_url": normalized,
                "snippet": " ".join((result.get("snippet") or "").split())[:1000],
                "domain": urlparse(url).netloc.lower().removeprefix("www."),
                "domain_type": domain_type,
                "source_tier": source_tier(domain_type),
                "is_pdf": is_pdf(url),
                "content_type": "PDF (URL extension)" if is_pdf(url) else "Unknown",
                "search_position": position,
                "queries_matched": [step["query"]],
                "query_match_count": 1,
                "query_kind": step["kind"],
                "query_language": step["language"],
                "search_result_date": date if date_source == "search_result" else "",
                "date_inferred": date if date_source == "inferred_from_text" else "",
                "date_source": date_source,
                "country": req["country"],
                "sector": req["sector"],
                "category": req["category"],
                "discovery_status": "Discovered",
                "local_path": "",
                "retrieval_error": "",
                "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }

    rows = sorted(seen.values(), key=lambda r: rank_key(r, req["category"]))
    print(f"\nRaw results: {raw_count} | Unique URLs: {len(rows)} | "
          f"Duplicates removed: {raw_count - len(rows)}")
    return rows, plan


# --------------------------------------------------------------------------- #
# 9. Optional PDF download
# --------------------------------------------------------------------------- #
# file names by hash of the url to avoid re-downloads in different runs -- cheaper
def pdf_filename(url: str) -> str:
    h = hashlib.sha256(normalize_url(url).encode()).hexdigest()[:12]
    base = safe_filename(os.path.basename(urlparse(url).path))[:50] or "document"
    return f"{h}_{base}" if base.lower().endswith(".pdf") else f"{h}_{base}.pdf"

def download_pdfs(rows: list[dict], folder: str, country: str, max_mb: int = 50,
                  max_downloads: int = 20) -> None:
    """Download PDFs with redirect, size and %PDF- signature checks.

    local_path is stored relative to the country folder ("downloads/<file>.pdf") so the
    source list still works on another computer.
    """
    os.makedirs(folder, exist_ok=True)
    # is_pdf is a bool from step 1, or the text "True"/"False" when rows come from a CSV.
    pdfs = [r for r in rows if str(r.get("is_pdf")).lower() == "true"][:max_downloads]
    max_bytes = max_mb * 1024 * 1024
    print(f"\nDownloading up to {len(pdfs)} PDFs into '{show(folder)}/' ...")

    with requests.Session() as session:
        for number, row in enumerate(pdfs, 1):
            name = pdf_filename(row["url"])
            path = os.path.join(folder, name)
            if os.path.exists(path) and os.path.getsize(path) > 0:
                row.update(local_path=relative_to_country(country, path), content_type="PDF",
                        discovery_status="Downloaded", retrieval_error="")
                print(f"  SKIP (already downloaded) {name}")
                continue
            try:
                current = row["url"]
                for hop in range(6):
                    if not is_safe_download_url(current):
                        raise ValueError("Unsafe or invalid download URL")
                    resp = session.get(current, timeout=60, stream=True,
                                       allow_redirects=False,
                                       headers={"User-Agent": "LivestockResearchBot/0.1"})
                    if resp.is_redirect:
                        location = resp.headers.get("Location")
                        resp.close()
                        if not location:
                            raise ValueError("Redirect without Location header")
                        if hop == 5:
                            raise ValueError("Too many redirects")
                        current = urljoin(current, location)
                        continue
                    resp.raise_for_status()
                    break
                else:
                    raise ValueError("Could not resolve download URL")

                size, first = 0, True
                with open(path, "wb") as f:
                    for chunk in resp.iter_content(8192):
                        if not chunk:
                            continue
                        size += len(chunk)
                        if size > max_bytes:
                            raise ValueError(f"File exceeds {max_mb} MB limit")
                        if first:
                            if not chunk.startswith(b"%PDF-"):
                                raise ValueError("Response is not a PDF")
                            first = False
                        f.write(chunk)
                resp.close()
                if size == 0:
                    raise ValueError("Empty download")

                row.update(local_path=relative_to_country(country, path), content_type="PDF",
                           discovery_status="Downloaded", retrieval_error="")
                print(f"  OK   {name}")
            except (requests.RequestException, ValueError, OSError) as error:
                if os.path.exists(path):
                    os.remove(path)
                row["discovery_status"] = "Download failed"
                row["retrieval_error"] = str(error)
                print(f"  FAIL {row['url']}: {error}", file=sys.stderr)


# --------------------------------------------------------------------------- #
# 10. Save
# --------------------------------------------------------------------------- #

CSV_FIELDS = [
    "title", "url", "normalized_url", "snippet", "domain", "domain_type",
    "source_tier", "content_type", "is_pdf", "search_position",
    "query_match_count", "queries_matched", "query_kind", "query_language",
    "search_result_date", "date_inferred", "date_source", "country", "sector",
    "category", "discovery_status", "local_path", "retrieval_error", "retrieved_at",
]


def save_results(rows: list[dict], csv_path: str, json_path: str) -> None:
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            out = dict(row)
            out["queries_matched"] = " | ".join(row["queries_matched"])
            writer.writerow(out)
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=2, ensure_ascii=False)
    print(f"\nSaved {len(rows)} sources:\n  CSV:  {show(csv_path)}\n  JSON: {show(json_path)}")


def save_run_log(req: dict, plan: list[dict], rows: list[dict], args,
                 folder: Optional[Path] = None) -> None:
    """args: the parsed command line, or a dict of the pipeline's parameters."""
    folder = folder or runs_dir(req["country"])
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    path = folder / f"{stamp}_{req['category']}.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"request": req, "plan": plan, "unique_sources": len(rows),
                   "args": args if isinstance(args, dict) else vars(args)}, f, indent=2, ensure_ascii=False)
    print(f"  Run log: {show(path)}")


# --------------------------------------------------------------------------- #
# 11. Main
# --------------------------------------------------------------------------- #

def discover_sources(workspace: Workspace, sector: str, category: str, mode: str = "standard",
                     seed_orgs: Optional[list[str]] = None, extra_queries: Optional[list[str]] = None,
                     use_cache: bool = True, keep_existing: bool = True) -> list[dict]:
    """Step 1 for the pipeline: search, then save the source list in the workspace.

    keep_existing adds the new results to the workspace's earlier list instead of replacing
    it, so expanding research never forgets a source (or its triage score and extraction,
    which are matched by URL later). PDFs are not downloaded here: the pipeline downloads
    only the sources triage picks, which saves time and disk.
    Returns every source in the list, best first.
    """
    api_key = os.environ.get("SERPAPI_API_KEY") or os.environ.get("SERP_API_KEY")
    if not api_key:
        raise RuntimeError("SERPAPI_API_KEY is not set in backend/.env")
    req = {"country": workspace.country, "sector": sector, "category": category, "research_mode": mode}
    path = profile_path(workspace.country, sector)
    profile = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    rows, plan = collect_sources(req, api_key, profile, seed_orgs or [], use_cache, extra_queries)

    csv_path = workspace.sources_csv(category)
    json_path = csv_path.with_suffix(".json")
    if keep_existing and json_path.exists():
        earlier = json.loads(json_path.read_text(encoding="utf-8"))
        new_urls = {r["normalized_url"] for r in rows}
        rows = [r for r in earlier if r.get("normalized_url") not in new_urls] + rows
        rows.sort(key=lambda r: rank_key(r, category))
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    save_results(rows, str(csv_path), str(json_path))
    save_run_log(req, plan, rows, {"seed_orgs": seed_orgs or [], "extra_queries": extra_queries or [],
                                   "use_cache": use_cache}, folder=workspace.runs_dir)
    return rows


def main():
    load_env()
    p = argparse.ArgumentParser(description="Discover web sources for a country, sector and category.")
    p.add_argument("--country")
    p.add_argument("--sector")
    p.add_argument("--category", choices=list(QUERY_TEMPLATES))
    p.add_argument("--mode", choices=list(MODES))
    p.add_argument("--profile", help="Path to a country profile JSON (default: data/countries/<Country>/profile_<sector>.json)")
    p.add_argument("--seed-orgs", default="", help="Comma-separated organization names to look up directly")
    p.add_argument("--output", default=None, help="CSV path (default: data/countries/<Country>/sources/<category>_sources.csv)")
    p.add_argument("--docs-folder", default=None, help="PDF folder (default: data/countries/<Country>/downloads)")
    p.add_argument("--download-pdfs", action="store_true")
    p.add_argument("--no-cache", action="store_true", help="Ignore cached search results")
    args = p.parse_args()

    req = dict(research_request)
    if args.country: req["country"] = args.country
    if args.sector: req["sector"] = args.sector
    if args.category: req["category"] = args.category
    if args.mode: req["research_mode"] = args.mode

    output_path = Path(args.output) if args.output else sources_csv(req["country"], req["category"])
    output_path.parent.mkdir(parents=True, exist_ok=True)
    json_path = output_path.with_suffix(".json")  # set in both cases (was missing with --output)

    api_key = os.environ.get("SERPAPI_API_KEY") or os.environ.get("SERP_API_KEY")
    if not api_key:
        sys.exit("Error: SERPAPI_API_KEY not found. Check your .env file.")

    profile = load_profile(req, args.profile)
    seed_orgs = [o.strip() for o in args.seed_orgs.split(",") if o.strip()]

    rows, plan = collect_sources(req, api_key, profile, seed_orgs, use_cache=not args.no_cache)
    print(f"Searches: {STATS['api_calls']} SerpAPI calls, {STATS['cache_hits']} from cache")

    if args.download_pdfs:
        download_pdfs(rows, args.docs_folder or str(downloads_dir(req["country"])), req["country"])

    save_results(rows, str(output_path), str(json_path))
    save_run_log(req, plan, rows, args)


if __name__ == "__main__":
    main()



# #!/usr/bin/env python3
# """
# Script 1: Web Research and Source Discovery (SerpAPI Version)
# =============================================================

# Takes a research request (country, sector, category, mode), generates search
# queries, searches the web with SerpAPI (Google Search), classifies and
# de-duplicates results, and saves them to discovered_sources.csv (+ .json).

# Optionally downloads discovered PDFs into a folder.

# Setup:
#     pip install requests python-dotenv

#     Create a .env file in the script directory:
#         SERPAPI_API_KEY="your_serpapi_key_here"

# Run:
#     python source_discovery.py
#     python source_discovery.py --download-pdfs
#     python source_discovery.py --country Tajikistan --category Projects --mode quick
#     python source_discovery.py --country Cambodia --sector Livestock --mode standard

# Notes:
#     - No country-specific Google location parameter (gl) is set.
#     - English (hl=en) is the default search interface language.
#     - Source classifications are provisional, based on domain clues.
#     - Search position is not the same as actual source relevance.
# """

# import argparse
# import csv
# import ipaddress
# import json
# import os
# import re
# import sys
# import time

# from datetime import datetime, timezone
# from urllib.parse import (
#     urlparse,
#     urlunparse,
#     parse_qsl,
#     urlencode,
#     urljoin,
# )

# import requests
# from dotenv import load_dotenv


# SERPAPI_URL = "https://serpapi.com/search"


# # --------------------------------------------------------------------------- #
# # 1. Research request (edit here or override with command-line flags)
# # --------------------------------------------------------------------------- #

# research_request = {
#     "country": "Cambodia",
#     "sector": "Livestock",
#     "category": "Organizations",
#     "research_mode": "standard",   # quick | standard | comprehensive
# }


# # --------------------------------------------------------------------------- #
# # 2. Query templates per category
# #
# #    {country} and {sector} are filled in automatically.
# #    Add or edit templates freely. This is one of the main things to tune.
# # --------------------------------------------------------------------------- #

# QUERY_TEMPLATES = {

#     "Organizations": [
#         "{country} {sector} organizations",
#         "{country} government agencies responsible for {sector}",
#         "{country} {sector} NGOs and INGOs",
#         "{country} {sector} development partners",
#         "{country} {sector} research institutes and universities",
#         "{country} {sector} producer associations and cooperatives",
#         "{country} {sector} private sector companies",
#         "{country} animal health and veterinary organizations",
#         "{country} livestock extension organizations",
#         "FAO {country} {sector} organizations",
#     ],

#     "Projects": [
#         "{country} {sector} development projects",
#         "{country} {sector} projects World Bank ADB IFAD",
#         "{country} {sector} donor funded programs",
#         "{country} {sector} project evaluation report pdf",
#         "{country} {sector} value chain projects",
#         "{country} {sector} USAID GIZ FAO projects",
#         "{country} {sector} government investment programs",
#         "{country} {sector} development project implementation report",
#     ],

#     "Digital Infrastructure": [
#         "{country} {sector} digital platforms",
#         "{country} {sector} animal traceability identification system",
#         "{country} {sector} animal health information system",
#         "{country} {sector} mobile applications for farmers",
#         "{country} agriculture digital infrastructure data platform",
#         "{country} {sector} e-registry database",
#         "{country} livestock information management system",
#     ],

#     "Digital Advisory": [
#         "{country} {sector} digital advisory services farmers",
#         "{country} {sector} extension services mobile SMS",
#         "{country} {sector} agritech startups",
#         "{country} {sector} veterinary telemedicine applications",
#         "{country} {sector} farmer helpline hotline advisory",
#         "{country} {sector} digital extension platforms",
#     ],

#     "Policy": [
#         "{country} {sector} policy",
#         "{country} {sector} national strategy and development plan",
#         "{country} {sector} law regulation animal health",
#         "{country} agriculture digital strategy policy",
#         "{country} {sector} development roadmap pdf",
#         "{country} national livestock development policy",
#     ],
# }


# # --------------------------------------------------------------------------- #
# # 3. Research modes
# #
# #    These settings control the number of queries and results per query.
# #    They are initial testing limits, not guarantees of research completeness.
# # --------------------------------------------------------------------------- #

# MODES = {
#     "quick": {
#         "max_queries": 3,
#         "results_per_query": 5,
#     },

#     "standard": {
#         "max_queries": 6,
#         "results_per_query": 10,
#     },

#     "comprehensive": {
#         "max_queries": 12,
#         "results_per_query": 15,
#     },
# }


# # --------------------------------------------------------------------------- #
# # 4. Source classification
# #
# #    These are domain-based clues, NOT verified organization classifications.
# #    A website's domain does not necessarily tell us what kind of organization
# #    owns it. Actual organization classification should happen during extraction.
# # --------------------------------------------------------------------------- #

# MULTILATERAL_DOMAINS = [
#     "worldbank.org",
#     "adb.org",
#     "fao.org",
#     "ifad.org",
#     "undp.org",
#     "unicef.org",
#     "wfp.org",
#     "woah.org",
#     "oie.int",
#     "afdb.org",
#     "iadb.org",
#     "ebrd.com",
#     "cgiar.org",
#     "ilri.org",
#     "usaid.gov",
#     "giz.de",
#     "jica.go.jp",
#     "ec.europa.eu",
#     "gatesfoundation.org",
#     "un.org",
#     "oecd.org",
#     "aimforscale.org",
#     "gsma.com",
# ]

# ACADEMIC_HINTS = [
#     "edu",
#     "ac.",
#     "researchgate.net",
#     "sciencedirect.com",
#     "springer.com",
#     "tandfonline.com",
#     "mdpi.com",
#     "nih.gov",
#     "jstor.org",
#     "scholar.google",
# ]

# NEWS_HINTS = [
#     "news",
#     "times",
#     "post",
#     "reuters.com",
#     "bbc.",
#     "khmer",
#     "bloomberg.com",
#     "theguardian.com",
#     "aljazeera.com",
#     "devex.com",
# ]

# GOV_PATTERN = re.compile(
#     r"(\.gov(\.[a-z]{2})?$)"
#     r"|(\.go\.[a-z]{2}$)"
#     r"|(\.gouv\.)"
#     r"|(\.gob\.)"
#     r"|(^|\.)moa\."
#     r"|(^|\.)maff\."
# )


# # --------------------------------------------------------------------------- #
# # 5. Date patterns
# #
# #    Search-result dates and dates inferred from snippets are kept separate.
# #    An inferred year is NOT necessarily the publication date.
# # --------------------------------------------------------------------------- #

# DATE_PATTERNS = [
#     re.compile(
#         r"\b(20\d{2})-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])\b"
#     ),

#     re.compile(
#         r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)"
#         r"[a-z]*\.?\s+(?:\d{1,2},?\s+)?20\d{2}\b",
#         re.I,
#     ),

#     re.compile(r"\b20\d{2}\b"),
# ]


# # --------------------------------------------------------------------------- #
# # 6. URL normalization and validation
# # --------------------------------------------------------------------------- #

# TRACKING_PARAMS = (
#     "utm_",
#     "fbclid",
#     "gclid",
#     "mc_cid",
#     "mc_eid",
# )


# def normalize_url(url: str) -> str:
#     """
#     Create a canonical URL for deduplication.

#     - Lowercase the hostname.
#     - Remove www.
#     - Remove URL fragments.
#     - Remove common tracking parameters.
#     - Sort remaining query parameters.

#     The original URL is retained separately in the output.
#     """

#     try:
#         p = urlparse(url.strip())

#         host = p.netloc.lower()

#         if host.startswith("www."):
#             host = host[4:]

#         path = p.path.rstrip("/") or "/"

#         query = [
#             (k, v)
#             for k, v in parse_qsl(p.query)
#             if not k.lower().startswith(TRACKING_PARAMS)
#         ]

#         # Use HTTPS in the normalized key to identify HTTP/HTTPS variants.
#         return urlunparse(
#             (
#                 "https",
#                 host,
#                 path,
#                 "",
#                 urlencode(sorted(query)),
#                 "",
#             )
#         )

#     except Exception:
#         return url.strip()


# def is_valid_http_url(url: str) -> bool:
#     """Check that a URL uses HTTP/HTTPS and has a hostname."""

#     try:
#         parsed = urlparse(url)

#         return (
#             parsed.scheme.lower() in ("http", "https")
#             and bool(parsed.hostname)
#         )

#     except Exception:
#         return False


# def is_safe_download_url(url: str) -> bool:
#     """
#     Basic validation for PDF download URLs.

#     Blocks localhost and literal private/reserved IP addresses.
#     This is a basic safeguard, not a complete production-grade SSRF defense.
#     """

#     if not is_valid_http_url(url):
#         return False

#     parsed = urlparse(url)
#     host = parsed.hostname.lower()

#     if host in ("localhost",):
#         return False

#     try:
#         ip = ipaddress.ip_address(host)

#         if not ip.is_global:
#             return False

#     except ValueError:
#         # Host is a domain name rather than a literal IP address.
#         pass

#     return True


# def is_pdf(url: str) -> bool:
#     """Identify likely PDF URLs using their path."""

#     return urlparse(url).path.lower().endswith(".pdf")


# # --------------------------------------------------------------------------- #
# # 7. Domain-based source classification
# # --------------------------------------------------------------------------- #

# def classify_source(url: str) -> str:
#     """
#     Return a provisional domain classification.

#     This does NOT verify the actual organization type.
#     """

#     host = urlparse(url).netloc.lower()

#     if host.startswith("www."):
#         host = host[4:]

#     if GOV_PATTERN.search(host):
#         return "Government domain"

#     if any(
#         host == d or host.endswith("." + d)
#         for d in MULTILATERAL_DOMAINS
#     ):
#         return "Multilateral / donor domain"

#     if any(h in host for h in ACADEMIC_HINTS):
#         return "Academic / research-associated domain"

#     if any(h in host for h in NEWS_HINTS):
#         return "News / media-associated domain"

#     if host.endswith(".org"):
#         return "Non-profit-associated domain"

#     if host.endswith((".com", ".io", ".co")):
#         return "Commercial-associated domain"

#     return "Other / unknown"


# # --------------------------------------------------------------------------- #
# # 8. Date extraction
# # --------------------------------------------------------------------------- #

# def extract_date(result: dict) -> tuple[str, str]:
#     """
#     Return (date, date_source).

#     Prefer the date provided by SerpAPI.
#     Otherwise, infer a possible date from the title/snippet.

#     Inferred dates should be verified from the actual source.
#     """

#     if result.get("date"):
#         return str(result["date"]), "search_result"

#     text = " ".join(
#         [
#             result.get("title", ""),
#             result.get("snippet", ""),
#         ]
#     )

#     for pattern in DATE_PATTERNS:
#         match = pattern.search(text)

#         if match:
#             return match.group(0), "inferred_from_text"

#     return "", ""


# # --------------------------------------------------------------------------- #
# # 9. Query generation
# # --------------------------------------------------------------------------- #

# def generate_queries(req: dict) -> list[str]:
#     """
#     Generate queries based on country, sector, and research category.

#     Comprehensive mode adds searches aimed at finding reports and documents.
#     """

#     category = req["category"]

#     if category not in QUERY_TEMPLATES:
#         raise ValueError(
#             f"Unknown category '{category}'. "
#             f"Choose from: {list(QUERY_TEMPLATES)}"
#         )

#     if req["research_mode"] not in MODES:
#         raise ValueError(
#             f"Unknown research mode: {req['research_mode']}"
#         )

#     mode = MODES[req["research_mode"]]

#     country = req["country"].strip()
#     sector = req["sector"].strip().lower()

#     queries = [
#         template.format(country=country, sector=sector)
#         for template in QUERY_TEMPLATES[category]
#     ]

#     if req["research_mode"] == "comprehensive":

#         queries += [
#             f"{country} {sector} {category.lower()} report filetype:pdf",
#             f"{country} {sector} {category.lower()} annual report",
#             f"{country} {sector} government report pdf",
#         ]

#     return queries[:mode["max_queries"]]


# # --------------------------------------------------------------------------- #
# # 10. SerpAPI search
# # --------------------------------------------------------------------------- #

# def serpapi_search(
#     query: str,
#     api_key: str,
#     max_results: int,
#     session: requests.Session,
#     retries: int = 3,
#     language: str = "en",
# ) -> list[dict]:
#     """
#     Search Google through SerpAPI.

#     Retries temporary failures (429 and 5xx).
#     Does not repeatedly retry authentication or invalid-request errors.

#     No Google geographic location (gl) is specified.
#     """

#     params = {
#         "engine": "google",
#         "q": query,
#         "api_key": api_key,
#         "num": max_results,
#         "hl": language,
#     }

#     for attempt in range(1, retries + 1):

#         try:
#             response = session.get(
#                 SERPAPI_URL,
#                 params=params,
#                 timeout=60,
#             )

#             if response.status_code in (401, 403, 400):
#                 response.raise_for_status()

#             if response.status_code == 429 or response.status_code >= 500:

#                 if attempt == retries:
#                     response.raise_for_status()

#                 retry_after = response.headers.get("Retry-After")

#                 try:
#                     wait = float(retry_after)
#                 except (TypeError, ValueError):
#                     wait = 2 ** attempt

#                 print(
#                     f"  ! HTTP {response.status_code}; "
#                     f"retrying in {wait}s",
#                     file=sys.stderr,
#                 )

#                 time.sleep(wait)
#                 continue

#             response.raise_for_status()

#             data = response.json()

#             # SerpAPI can return an API-level error in a JSON response.
#             if data.get("error"):
#                 raise RuntimeError(data["error"])

#             return data.get("organic_results", [])

#         except requests.RequestException as error:

#             if attempt == retries:
#                 print(
#                     f"  ! Search failed for '{query}': {error}",
#                     file=sys.stderr,
#                 )
#                 return []

#             wait = 2 ** attempt

#             print(
#                 f"  ! {error}; retrying in {wait}s",
#                 file=sys.stderr,
#             )

#             time.sleep(wait)

#         except (ValueError, RuntimeError) as error:

#             print(
#                 f"  ! API response error for '{query}': {error}",
#                 file=sys.stderr,
#             )
#             return []

#     return []


# # --------------------------------------------------------------------------- #
# # 11. Collect, classify, and de-duplicate sources
# # --------------------------------------------------------------------------- #

# def collect_sources(req: dict, api_key: str) -> list[dict]:

#     mode = MODES[req["research_mode"]]
#     queries = generate_queries(req)

#     print(
#         f"\nGenerated {len(queries)} queries for "
#         f"{req['country']} / {req['sector']} / {req['category']}\n"
#     )

#     # Dictionary keyed by normalized URL.
#     seen = {}

#     raw_count = 0

#     # Reuse one HTTP session for all searches.
#     with requests.Session() as session:

#         for i, query in enumerate(queries, 1):

#             print(f"[{i}/{len(queries)}] {query}")

#             results = serpapi_search(
#                 query=query,
#                 api_key=api_key,
#                 max_results=mode["results_per_query"],
#                 session=session,
#             )

#             raw_count += len(results)

#             for result in results:

#                 url = result.get("link", "")

#                 if not is_valid_http_url(url):
#                     continue

#                 normalized = normalize_url(url)

#                 position = result.get("position")

#                 try:
#                     position = int(position)
#                 except (TypeError, ValueError):
#                     position = None

#                 # ----------------------------------------------------------- #
#                 # Duplicate URL found by another query
#                 # ----------------------------------------------------------- #

#                 if normalized in seen:

#                     previous = seen[normalized]

#                     if query not in previous["queries_matched"]:
#                         previous["queries_matched"].append(query)

#                     previous["query_match_count"] = len(
#                         previous["queries_matched"]
#                     )

#                     # Keep the best search position.
#                     if position is not None:
#                         old_position = previous["search_position"]

#                         if old_position is None or position < old_position:
#                             previous["search_position"] = position

#                     continue

#                 # ----------------------------------------------------------- #
#                 # New source
#                 # ----------------------------------------------------------- #

#                 date, date_source = extract_date(result)

#                 domain_type = classify_source(url)

#                 source = {
#                     "title": (result.get("title") or "").strip(),

#                     "url": url,
#                     "normalized_url": normalized,

#                     "snippet": " ".join(
#                         (result.get("snippet") or "").split()
#                     )[:1000],

#                     "domain": urlparse(url).netloc.lower().removeprefix("www."),

#                     # Provisional classification based on the domain.
#                     "domain_type": domain_type,

#                     "is_pdf": is_pdf(url),

#                     "content_type": (
#                         "PDF (URL extension)"
#                         if is_pdf(url)
#                         else "Unknown"
#                     ),

#                     # Search position is not a relevance score.
#                     "search_position": position,

#                     "queries_matched": [query],
#                     "query_match_count": 1,

#                     "search_result_date": (
#                         date if date_source == "search_result" else ""
#                     ),

#                     "date_inferred": (
#                         date if date_source == "inferred_from_text" else ""
#                     ),

#                     "date_source": date_source,

#                     "country": req["country"],
#                     "sector": req["sector"],
#                     "category": req["category"],

#                     "discovery_status": "Discovered",
#                     "local_path": "",
#                     "retrieval_error": "",

#                     "retrieved_at": datetime.now(
#                         timezone.utc
#                     ).isoformat(timespec="seconds"),
#                 }

#                 seen[normalized] = source

#             # Short delay between searches.
#             time.sleep(0.5)

#     rows = list(seen.values())

#     # --------------------------------------------------------------- #
#     # Initial ordering
#     #
#     # This is a presentation order, NOT a verified relevance ranking.
#     # --------------------------------------------------------------- #

#     rows.sort(
#         key=lambda row: (
#             not row["domain_type"].startswith(
#                 ("Government", "Multilateral")
#             ),
#             not row["is_pdf"],
#             row["search_position"] is None,
#             row["search_position"] or 999,
#         )
#     )

#     print("\nSearch summary:")
#     print(f"  Raw results collected: {raw_count}")
#     print(f"  Unique URLs: {len(rows)}")
#     print(f"  Duplicate results removed: {raw_count - len(rows)}")

#     return rows


# # --------------------------------------------------------------------------- #
# # 12. Optional PDF downloading
# # --------------------------------------------------------------------------- #

# def safe_filename(text: str, maxlen: int = 80) -> str:
#     """Convert a string into a filename-safe format."""

#     return (
#         re.sub(r"[^A-Za-z0-9._-]+", "_", text)
#         .strip("_")
#         [:maxlen]
#         or "document"
#     )


# def download_pdfs(
#     rows: list[dict],
#     folder: str,
#     max_mb: int = 50,
#     max_downloads: int = 20,
# ) -> None:
#     """
#     Optionally download discovered PDFs.

#     Validates:
#     - URL scheme and hostname
#     - Redirect destinations
#     - Response Content-Type or PDF file signature
#     - Maximum download size

#     Note: This provides basic safeguards, not complete production-grade
#     protection against malicious URLs or server-side request forgery.
#     """

#     os.makedirs(folder, exist_ok=True)

#     pdfs = [row for row in rows if row["is_pdf"]][:max_downloads]

#     print(
#         f"\nDownloading up to {len(pdfs)} PDFs into '{folder}/' ..."
#     )

#     max_bytes = max_mb * 1024 * 1024

#     with requests.Session() as session:

#         for number, row in enumerate(pdfs, 1):

#             parsed = urlparse(row["url"])

#             name = (
#                 f"{number:03d}_"
#                 f"{safe_filename(parsed.netloc)}_"
#                 f"{safe_filename(os.path.basename(parsed.path))}"
#             )

#             if not name.lower().endswith(".pdf"):
#                 name += ".pdf"

#             path = os.path.join(folder, name)

#             try:

#                 current_url = row["url"]

#                 # Manually validate each redirect destination.
#                 for redirect_count in range(6):

#                     if not is_safe_download_url(current_url):
#                         raise ValueError("Unsafe or invalid download URL")

#                     response = session.get(
#                         current_url,
#                         timeout=60,
#                         stream=True,
#                         allow_redirects=False,
#                         headers={
#                             "User-Agent": "AIM4ScaleResearchBot/0.1"
#                         },
#                     )

#                     if response.is_redirect:

#                         location = response.headers.get("Location")

#                         response.close()

#                         if not location:
#                             raise ValueError("Redirect without Location header")

#                         if redirect_count == 5:
#                             raise ValueError("Too many redirects")

#                         current_url = urljoin(current_url, location)
#                         continue

#                     response.raise_for_status()
#                     break

#                 else:
#                     raise ValueError("Could not resolve download URL")

#                 content_type = response.headers.get(
#                     "Content-Type", ""
#                 ).lower()

#                 size = 0
#                 first_chunk = True

#                 with open(path, "wb") as file:

#                     for chunk in response.iter_content(8192):

#                         if not chunk:
#                             continue

#                         size += len(chunk)

#                         if size > max_bytes:
#                             raise ValueError(
#                                 f"File exceeds {max_mb} MB limit"
#                             )

#                         if first_chunk:

#                             # A real PDF normally starts with %PDF-.
#                             if not chunk.startswith(b"%PDF-"):
#                                 raise ValueError(
#                                     "Response does not have a PDF signature"
#                                 )

#                             first_chunk = False

#                         file.write(chunk)

#                 response.close()

#                 if size == 0:
#                     raise ValueError("Empty download")

#                 row["local_path"] = path
#                 row["content_type"] = "PDF"
#                 row["discovery_status"] = "Downloaded"
#                 row["retrieval_error"] = ""

#                 print(f"  OK   {name}")

#             except (
#                 requests.RequestException,
#                 ValueError,
#                 OSError,
#             ) as error:

#                 if os.path.exists(path):
#                     os.remove(path)

#                 row["discovery_status"] = "Download failed"
#                 row["retrieval_error"] = str(error)

#                 print(
#                     f"  FAIL {row['url']}: {error}",
#                     file=sys.stderr,
#                 )


# # --------------------------------------------------------------------------- #
# # 13. Save results
# # --------------------------------------------------------------------------- #

# CSV_FIELDS = [
#     "title",
#     "url",
#     "normalized_url",
#     "snippet",
#     "domain",
#     "domain_type",
#     "content_type",
#     "is_pdf",
#     "search_position",
#     "query_match_count",
#     "queries_matched",
#     "search_result_date",
#     "date_inferred",
#     "date_source",
#     "country",
#     "sector",
#     "category",
#     "discovery_status",
#     "local_path",
#     "retrieval_error",
#     "retrieved_at",
# ]


# def save_results(
#     rows: list[dict],
#     csv_path: str,
#     json_path: str,
# ) -> None:
#     """Save results to CSV and JSON."""

#     with open(
#         csv_path,
#         "w",
#         newline="",
#         encoding="utf-8-sig",
#     ) as file:

#         writer = csv.DictWriter(
#             file,
#             fieldnames=CSV_FIELDS,
#             extrasaction="ignore",
#         )

#         writer.writeheader()

#         for row in rows:

#             output = dict(row)

#             output["queries_matched"] = " | ".join(
#                 row["queries_matched"]
#             )

#             writer.writerow(output)

#     with open(json_path, "w", encoding="utf-8") as file:

#         json.dump(
#             rows,
#             file,
#             indent=2,
#             ensure_ascii=False,
#         )

#     print(f"\nSaved {len(rows)} sources:")
#     print(f"  CSV:  {csv_path}")
#     print(f"  JSON: {json_path}")


# # --------------------------------------------------------------------------- #
# # 14. Main function
# # --------------------------------------------------------------------------- #

# def main():

#     load_dotenv()

#     parser = argparse.ArgumentParser(
#         description=(
#             "Discover web sources for a country, sector, and category."
#         )
#     )

#     parser.add_argument("--country")
#     parser.add_argument("--sector")

#     parser.add_argument(
#         "--category",
#         choices=list(QUERY_TEMPLATES),
#     )

#     parser.add_argument(
#         "--mode",
#         choices=list(MODES),
#     )

#     parser.add_argument(
#         "--output",
#         default="discovered_sources.csv",
#     )

#     parser.add_argument(
#         "--docs-folder",
#         default="downloaded_documents",
#     )

#     parser.add_argument(
#         "--download-pdfs",
#         action="store_true",
#         help="Download discovered PDFs",
#     )

#     args = parser.parse_args()

#     # Start with the default research request.
#     req = dict(research_request)

#     # Override defaults with command-line arguments.
#     if args.country:
#         req["country"] = args.country

#     if args.sector:
#         req["sector"] = args.sector

#     if args.category:
#         req["category"] = args.category

#     if args.mode:
#         req["research_mode"] = args.mode

#     # Retrieve API key from environment or .env.
#     api_key = (
#         os.environ.get("SERPAPI_API_KEY")
#         or os.environ.get("SERP_API_KEY")
#     )

#     if not api_key:
#         sys.exit(
#             "Error: SERPAPI_API_KEY not found. "
#             "Check your .env file."
#         )

#     # Collect sources.
#     rows = collect_sources(req, api_key)

#     # Optionally download PDFs.
#     if args.download_pdfs:

#         download_folder = os.path.join(
#             args.docs_folder,
#             safe_filename(req["country"]),
#         )

#         download_pdfs(
#             rows,
#             download_folder,
#         )

#     # Save CSV and JSON.
#     json_path = os.path.splitext(args.output)[0] + ".json"

#     save_results(
#         rows,
#         args.output,
#         json_path,
#     )


# # --------------------------------------------------------------------------- #
# # 15. Entry point
# # --------------------------------------------------------------------------- #

# if __name__ == "__main__":
#     main()
