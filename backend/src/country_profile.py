#!/usr/bin/env python3
"""
Script 0: Country Profile (auto-generated, cached, editable)
============================================================

Input: country + sector only. No config file needed from the user.

It runs a few web searches, asks Gemini (Vertex AI) to extract country-specific
facts ONLY from the search results, and writes data/countries/<Country>/profile_<sector>.json.
Script 1 reads that file to build better queries (agency names, local-language
terms, government domains, the frontline worker role, key donors).

Review and edit the JSON before the full run. Fields the model filled from
general knowledge instead of search results are listed in "needs_review".

Run:
    python country_profile.py --country Tajikistan --sector Livestock
    python country_profile.py --country Cambodia --sector Livestock --refresh
"""

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone

import requests
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.llm import generate_json
from common.search import serpapi_search
from common.env import load_env
from common.paths import profile_path, show

PROFILE_QUERIES = [
    "{country} ministry government agency responsible for {sector}",
    "{country} {sector} department animal health production directorate",
    "{country} {sector} community animal health workers extension agents",
    "{country} {sector} major donors development partners projects",
    "{country} official language national language",
    "{country} {sector} associations NGOs universities",
]

SYSTEM = (
    "You extract country facts for a sector research team. Use ONLY the numbered "
    "search results provided, except for official languages and local-language "
    "terms, where you may use general knowledge. Never invent names, acronyms "
    "or URLs. If something is not supported, use null or an empty list. "
    "List in needs_review any field you filled from general knowledge or are "
    "unsure about. Return JSON only."
)

SCHEMA_HINT = """
Return JSON with exactly these keys:
{
  "government_agencies": [{"name": str, "acronym": str|null, "role": str, "website": str|null}],
  "government_domains": [str],            // e.g. "maff.gov.kh" (domains only)
  "languages": [{"name": str, "code": str}],   // ISO 639-1 codes, official/major languages
  "local_sector_terms": [{"term": str, "language_code": str, "meaning": str}],
  "frontline_worker_term": {"term": str, "description": str} | null,
  "key_donors": [str],
  "known_organizations": [str],           // organizations named in the results
  "needs_review": [str],
  "notes": str
}
"""


def build_profile(country: str, sector: str, api_key: str) -> dict:
    snippets, evidence = [], []
    with requests.Session() as session:
        for q in PROFILE_QUERIES:
            query = q.format(country=country, sector=sector.lower())
            print(f"  search: {query}")
            for r in serpapi_search(query, api_key, session, max_results=6):
                url, title = r.get("link", ""), r.get("title", "")
                snippet = " ".join((r.get("snippet") or "").split())
                if url and snippet:
                    snippets.append(f"[{len(snippets)+1}] {title} | {url}\n{snippet}")
                    evidence.append(url)

    if not snippets:
        raise RuntimeError("No search results found; cannot build a profile.")

    prompt = (
        f"Country: {country}\nSector: {sector}\n\nSearch results:\n\n"
        + "\n\n".join(snippets[:60])
        + "\n\n" + SCHEMA_HINT
    )
    data = generate_json(prompt, system=SYSTEM)

    data.update({
        "country": country,
        "sector": sector,
        "evidence_urls": sorted(set(evidence)),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "status": "auto-generated: review and edit before use",
    })
    return data


def ensure_profile(country: str, sector: str, refresh: bool = False) -> tuple[Path, dict, bool]:
    """Step 0 for the pipeline: the saved profile, or a new one when missing (or refresh).

    Profiles are shared by every session of a country, so this costs search and Gemini
    calls only once per country and sector. Returns (path, profile, built_now).
    """
    path = profile_path(country, sector)
    if path.exists() and not refresh:
        return path, json.loads(path.read_text(encoding="utf-8")), False
    api_key = os.environ.get("SERPAPI_API_KEY")
    if not api_key:
        raise RuntimeError("SERPAPI_API_KEY is not set in backend/.env")
    profile = build_profile(country, sector, api_key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(profile, indent=2, ensure_ascii=False), encoding="utf-8")
    return path, profile, True


def main():
    load_env()
    p = argparse.ArgumentParser(description="Build a country profile for research queries.")
    p.add_argument("--country", required=True)
    p.add_argument("--sector", required=True)
    p.add_argument("--output", help="profile path (default: data/countries/<Country>/profile_<sector>.json)")
    p.add_argument("--refresh", action="store_true", help="Rebuild even if cached")
    args = p.parse_args()

    api_key = os.environ.get("SERPAPI_API_KEY")
    if not api_key:
        sys.exit("Error: SERPAPI_API_KEY not found in .env")

    path = Path(args.output) if args.output else profile_path(args.country, args.sector)
    if os.path.exists(path) and not args.refresh:
        print(f"Profile already exists: {show(path)} (use --refresh to rebuild)")
        return

    print(f"Building profile for {args.country} / {args.sector}")
    try:
        profile = build_profile(args.country, args.sector, api_key)
    except RuntimeError as error:
        sys.exit(str(error))

    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(profile, f, indent=2, ensure_ascii=False)

    print(f"\nSaved: {show(path)}")
    print("Agencies:", [a.get("acronym") or a.get("name") for a in profile.get("government_agencies", [])])
    print("Languages:", [l.get("code") for l in profile.get("languages", [])])
    print("Frontline worker term:", (profile.get("frontline_worker_term") or {}).get("term"))
    print("Needs review:", profile.get("needs_review"))
    print("\nOpen the JSON, correct anything wrong, then run source_discovery.py.")


if __name__ == "__main__":
    main()