#!/usr/bin/env python3
"""
Script 1: Web Research and Source Discovery
===========================================
Takes a research request (country, sector, category, mode), generates search
queries, searches the web with the Tavily API, classifies and de-duplicates the
results, and saves them to discovered_sources.csv (+ .json).
Optionally downloads discovered PDFs into a folder.

Setup:
    pip install requests
    export TAVILY_API_KEY="tvly-..."      (Windows PowerShell: $env:TAVILY_API_KEY="tvly-...")

Run:
    python discover_sources.py
    python discover_sources.py --download-pdfs
    python discover_sources.py --country Tajikistan --category Projects --mode quick
"""

import argparse
import csv
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlparse, urlunparse, parse_qsl, urlencode

import requests

TAVILY_URL = "https://api.tavily.com/search"

# --------------------------------------------------------------------------- #
# 1. Research request (edit here or override with command-line flags)
# --------------------------------------------------------------------------- #
research_request = {
    "country": "Cambodia",
    "sector": "Livestock",
    "category": "Organizations",
    "research_mode": "comprehensive",   # quick | standard | comprehensive
}

# --------------------------------------------------------------------------- #
# 2. Query templates per category. {country} and {sector} are filled in.
#    Add or edit templates freely; this is the main thing to tune.
# --------------------------------------------------------------------------- #
QUERY_TEMPLATES = {
    "Organizations": [
        "{country} {sector} organizations",
        "{country} ministry of agriculture {sector} department",
        "{country} {sector} NGOs and development partners",
        "{country} {sector} producer associations cooperatives",
        "{country} {sector} private sector companies",
        "{country} {sector} research institutes universities",
        "FAO {country} {sector}",
        "{country} {sector} veterinary services animal health",
    ],
    "Projects": [
        "{country} {sector} development project",
        "{country} {sector} project World Bank ADB IFAD",
        "{country} {sector} donor funded program",
        "{country} {sector} project evaluation report pdf",
        "{country} {sector} value chain project",
        "{country} {sector} USAID GIZ FAO project",
    ],
    "Digital Infrastructure": [
        "{country} {sector} digital platform",
        "{country} {sector} animal traceability identification system",
        "{country} {sector} animal health information system",
        "{country} {sector} mobile app farmers",
        "{country} agriculture digital infrastructure data platform",
        "{country} {sector} e-registry database",
    ],
    "Digital Advisory": [
        "{country} {sector} digital advisory services farmers",
        "{country} {sector} extension services mobile SMS",
        "{country} {sector} agritech startup",
        "{country} {sector} telemedicine veterinary app",
        "{country} {sector} farmer helpline hotline advisory",
    ],
    "Policy": [
        "{country} {sector} policy",
        "{country} {sector} strategy national plan",
        "{country} {sector} law regulation animal health",
        "{country} agriculture digital strategy policy",
        "{country} {sector} development roadmap pdf",
    ],
}

# Mode controls how many queries, results and which Tavily depth are used.
MODES = {
    "quick":         {"max_queries": 3,  "results_per_query": 8,  "depth": "basic"},
    "standard":      {"max_queries": 6,  "results_per_query": 10, "depth": "basic"},
    "comprehensive": {"max_queries": 99, "results_per_query": 15, "depth": "advanced"},
}

# --------------------------------------------------------------------------- #
# Source classification
# --------------------------------------------------------------------------- #
MULTILATERAL_DOMAINS = [
    "worldbank.org", "adb.org", "fao.org", "ifad.org", "undp.org", "unicef.org",
    "wfp.org", "woah.org", "oie.int", "afdb.org", "iadb.org", "ebrd.com",
    "cgiar.org", "ilri.org", "usaid.gov", "giz.de", "jica.go.jp", "ec.europa.eu",
    "gatesfoundation.org", "un.org", "oecd.org", "aimforscale.org", "gsma.com",
]
ACADEMIC_HINTS = ["edu", "ac.", "researchgate.net", "sciencedirect.com", "springer.com",
                  "tandfonline.com", "mdpi.com", "nih.gov", "jstor.org", "scholar.google"]
NEWS_HINTS = ["news", "times", "post", "reuters.com", "bbc.", "khmer", "bloomberg.com",
              "theguardian.com", "aljazeera.com", "devex.com"]
GOV_PATTERN = re.compile(r"(\.gov(\.[a-z]{2})?$)|(\.go\.[a-z]{2}$)|(\.gouv\.)|(\.gob\.)|(^|\.)moa\.|(^|\.)maff\.")


def normalize_url(url: str) -> str:
    """Canonical form used only for de-duplication."""
    p = urlparse(url.strip())
    host = p.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = p.path.rstrip("/") or "/"
    drop = ("utm_", "fbclid", "gclid", "ref", "source")
    query = [(k, v) for k, v in parse_qsl(p.query) if not k.lower().startswith(drop)]
    return urlunparse((p.scheme.lower(), host, path, "", urlencode(sorted(query)), ""))


def is_pdf(url: str) -> bool:
    return urlparse(url).path.lower().endswith(".pdf")


def classify_source(url: str) -> str:
    host = urlparse(url).netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    if GOV_PATTERN.search(host):
        return "Government"
    if any(host == d or host.endswith("." + d) for d in MULTILATERAL_DOMAINS):
        return "Multilateral / Donor"
    if any(h in host for h in ACADEMIC_HINTS):
        return "Academic / Research"
    if any(h in host for h in NEWS_HINTS):
        return "News / Media"
    if host.endswith(".org"):
        return "NGO / Non-profit"
    if host.endswith(".com") or host.endswith(".io") or host.endswith(".co"):
        return "Private / Commercial"
    return "Other"


def is_official(source_type: str) -> bool:
    return source_type in ("Government", "Multilateral / Donor")


DATE_PATTERNS = [
    re.compile(r"\b(20\d{2})[-/](0[1-9]|1[0-2])[-/](0[1-9]|[12]\d|3[01])\b"),
    re.compile(r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+(?:\d{1,2},?\s+)?(20\d{2})\b", re.I),
    re.compile(r"\b(20\d{2})\b"),
]


def extract_date(result: dict) -> tuple[str, str]:
    """Return (date, date_source). Prefer Tavily's published_date, else guess a year."""
    if result.get("published_date"):
        return str(result["published_date"]), "tavily"
    text = " ".join([result.get("title", ""), result.get("content", ""), result.get("url", "")])
    for pat in DATE_PATTERNS:
        m = pat.search(text)
        if m:
            return m.group(0), "inferred_from_text"
    return "", ""


# --------------------------------------------------------------------------- #
# Query generation
# --------------------------------------------------------------------------- #
def generate_queries(req: dict) -> list[str]:
    category = req["category"]
    if category not in QUERY_TEMPLATES:
        raise ValueError(f"Unknown category '{category}'. Choose from: {list(QUERY_TEMPLATES)}")
    mode = MODES[req["research_mode"]]
    queries = [t.format(country=req["country"], sector=req["sector"].lower())
               for t in QUERY_TEMPLATES[category]]
    if req["research_mode"] == "comprehensive":
        # Extra queries aimed at documents, which feed the later extraction scripts.
        queries += [
            f'{req["country"]} {req["sector"].lower()} {category.lower()} report filetype:pdf',
            f'{req["country"]} {req["sector"].lower()} {category.lower()} annual report',
        ]
    return queries[: mode["max_queries"]]


# --------------------------------------------------------------------------- #
# Tavily search
# --------------------------------------------------------------------------- #
def tavily_search(query: str, api_key: str, max_results: int, depth: str, retries: int = 3) -> list[dict]:
    payload = {
        "query": query,
        "search_depth": depth,          # "basic" or "advanced" (advanced costs more credits)
        "max_results": max_results,
        "include_answer": False,
        "include_raw_content": False,
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    for attempt in range(1, retries + 1):
        try:
            r = requests.post(TAVILY_URL, json=payload, headers=headers, timeout=60)
            if r.status_code == 429 or r.status_code >= 500:
                raise requests.HTTPError(f"HTTP {r.status_code}")
            r.raise_for_status()
            return r.json().get("results", [])
        except (requests.RequestException, ValueError) as e:
            if attempt == retries:
                print(f"  ! giving up on '{query}': {e}", file=sys.stderr)
                return []
            wait = 2 ** attempt
            print(f"  ! {e}; retrying in {wait}s", file=sys.stderr)
            time.sleep(wait)
    return []


# --------------------------------------------------------------------------- #
# Collect, classify, de-duplicate
# --------------------------------------------------------------------------- #
def collect_sources(req: dict, api_key: str) -> list[dict]:
    mode = MODES[req["research_mode"]]
    queries = generate_queries(req)
    print(f"Generated {len(queries)} queries for {req['country']} / {req['sector']} / {req['category']}")

    seen: dict[str, dict] = {}
    raw_count = 0
    for i, q in enumerate(queries, 1):
        print(f"[{i}/{len(queries)}] {q}")
        results = tavily_search(q, api_key, mode["results_per_query"], mode["depth"])
        raw_count += len(results)
        for res in results:
            url = res.get("url", "")
            if not url:
                continue
            key = normalize_url(url)
            if key in seen:
                # Same URL found by another query: keep the best score, record the query.
                prev = seen[key]
                prev["queries_matched"].append(q)
                prev["relevance_score"] = max(prev["relevance_score"], round(res.get("score", 0), 4))
                continue
            date, date_src = extract_date(res)
            stype = classify_source(url)
            seen[key] = {
                "title": (res.get("title") or "").strip(),
                "url": url,
                "snippet": " ".join((res.get("content") or "").split())[:500],
                "source_type": stype,
                "is_official": is_official(stype),
                "is_pdf": is_pdf(url),
                "domain": urlparse(url).netloc.lower().removeprefix("www."),
                "date": date,
                "date_source": date_src,
                "relevance_score": round(res.get("score", 0), 4),
                "queries_matched": [q],
                "country": req["country"],
                "sector": req["sector"],
                "category": req["category"],
                "local_path": "",
                "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
        time.sleep(0.3)  # be polite to the API

    rows = list(seen.values())
    # Official sources and PDFs first, then by relevance.
    rows.sort(key=lambda r: (not r["is_official"], not r["is_pdf"], -r["relevance_score"]))
    print(f"Collected {raw_count} raw results -> {len(rows)} unique URLs "
          f"({raw_count - len(rows)} duplicates removed)")
    return rows


# --------------------------------------------------------------------------- #
# Optional PDF download
# --------------------------------------------------------------------------- #
def safe_filename(text: str, maxlen: int = 80) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("_")[:maxlen] or "document"


def download_pdfs(rows: list[dict], folder: str, max_mb: int = 50) -> None:
    os.makedirs(folder, exist_ok=True)
    pdfs = [r for r in rows if r["is_pdf"]]
    print(f"Downloading {len(pdfs)} PDFs into '{folder}/' ...")
    headers = {"User-Agent": "Mozilla/5.0 (research-agent; source discovery)"}
    for n, row in enumerate(pdfs, 1):
        name = f"{n:03d}_{safe_filename(row['domain'])}_{safe_filename(os.path.basename(urlparse(row['url']).path))}"
        if not name.lower().endswith(".pdf"):
            name += ".pdf"
        path = os.path.join(folder, name)
        try:
            with requests.get(row["url"], headers=headers, timeout=60, stream=True) as r:
                r.raise_for_status()
                size = 0
                with open(path, "wb") as f:
                    for chunk in r.iter_content(8192):
                        size += len(chunk)
                        if size > max_mb * 1024 * 1024:
                            raise ValueError(f"larger than {max_mb} MB")
                        f.write(chunk)
            row["local_path"] = path
            print(f"  ok  {name}")
        except (requests.RequestException, ValueError) as e:
            if os.path.exists(path):
                os.remove(path)
            print(f"  fail {row['url']}: {e}", file=sys.stderr)


# --------------------------------------------------------------------------- #
# Save
# --------------------------------------------------------------------------- #
CSV_FIELDS = ["title", "url", "snippet", "source_type", "is_official", "is_pdf", "domain",
              "date", "date_source", "relevance_score", "country", "sector", "category",
              "queries_matched", "local_path", "retrieved_at"]


def save_results(rows: list[dict], csv_path: str, json_path: str) -> None:
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:  # utf-8-sig opens cleanly in Excel
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            out = dict(r)
            out["queries_matched"] = " | ".join(r["queries_matched"])
            w.writerow(out)
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=2, ensure_ascii=False)
    print(f"Saved {len(rows)} sources to {csv_path} and {json_path}")


# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser(description="Discover web sources for a country/sector/category.")
    ap.add_argument("--country")
    ap.add_argument("--sector")
    ap.add_argument("--category", choices=list(QUERY_TEMPLATES))
    ap.add_argument("--mode", choices=list(MODES))
    ap.add_argument("--output", default="discovered_sources.csv")
    ap.add_argument("--docs-folder", default="downloaded_documents")
    ap.add_argument("--download-pdfs", action="store_true", help="download discovered PDFs")
    args = ap.parse_args()

    req = dict(research_request)
    if args.country: req["country"] = args.country
    if args.sector: req["sector"] = args.sector
    if args.category: req["category"] = args.category
    if args.mode: req["research_mode"] = args.mode

    api_key = os.environ.get("TAVILY_API_KEY")
    if not api_key:
        sys.exit("Set the TAVILY_API_KEY environment variable first.")

    rows = collect_sources(req, api_key)
    if args.download_pdfs:
        download_pdfs(rows, os.path.join(args.docs_folder, safe_filename(req["country"])))
    save_results(rows, args.output, os.path.splitext(args.output)[0] + ".json")


if __name__ == "__main__":
    main()


### initial serpAPI:

# #!/usr/bin/env python3
# """
# Script 1: Web Research and Source Discovery (SerpAPI Version)
# ============================================================
# Takes a research request (country, sector, category, mode), generates search
# queries, searches the web with SerpAPI (Google Search), classifies and de-duplicates
# the results, and saves them to discovered_sources.csv (+ .json).
# Optionally downloads discovered PDFs into a folder.

# Setup:
#     pip install requests python-dotenv

#     Create a .env file in the script directory:
#         SERPAPI_API_KEY="your_serpapi_key_here"

# Run:
#     python source_discovery.py
#     python source_discovery.py --download-pdfs
#     python source_discovery.py --country Tajikistan --category Projects --mode quick
# """

# import argparse
# import csv
# import json
# import os
# import re
# import sys
# import time
# from datetime import datetime, timezone
# from urllib.parse import urlparse, urlunparse, parse_qsl, urlencode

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
# # 2. Query templates per category. {country} and {sector} are filled in.
# #    Add or edit templates freely; this is the main thing to tune.
# # --------------------------------------------------------------------------- #
# QUERY_TEMPLATES = {
#     "Organizations": [
#         "{country} {sector} organizations",
#         "{country} ministry of agriculture {sector} department",
#         "{country} {sector} NGOs and development partners",
#         "{country} {sector} producer associations cooperatives",
#         "{country} {sector} private sector companies",
#         "{country} {sector} research institutes universities",
#         "FAO {country} {sector}",
#         "{country} {sector} veterinary services animal health",
#     ],
#     "Projects": [
#         "{country} {sector} development project",
#         "{country} {sector} project World Bank ADB IFAD",
#         "{country} {sector} donor funded program",
#         "{country} {sector} project evaluation report pdf",
#         "{country} {sector} value chain project",
#         "{country} {sector} USAID GIZ FAO project",
#     ],
#     "Digital Infrastructure": [
#         "{country} {sector} digital platform",
#         "{country} {sector} animal traceability identification system",
#         "{country} {sector} animal health information system",
#         "{country} {sector} mobile app farmers",
#         "{country} agriculture digital infrastructure data platform",
#         "{country} {sector} e-registry database",
#     ],
#     "Digital Advisory": [
#         "{country} {sector} digital advisory services farmers",
#         "{country} {sector} extension services mobile SMS",
#         "{country} {sector} agritech startup",
#         "{country} {sector} telemedicine veterinary app",
#         "{country} {sector} farmer helpline hotline advisory",
#     ],
#     "Policy": [
#         "{country} {sector} policy",
#         "{country} {sector} strategy national plan",
#         "{country} {sector} law regulation animal health",
#         "{country} agriculture digital strategy policy",
#         "{country} {sector} development roadmap pdf",
#     ],
# }

# # Mode controls how many queries and results per query are used.
# MODES = {
#     "quick":         {"max_queries": 3,  "results_per_query": 8},
#     "standard":      {"max_queries": 2,  "results_per_query": 10}, ## BIPANA: Changed max_queries to 6 here -- changed to 2 for testing
#     "comprehensive": {"max_queries": 99, "results_per_query": 15},
# }

# # --------------------------------------------------------------------------- #
# # Source classification
# # --------------------------------------------------------------------------- #
# MULTILATERAL_DOMAINS = [
#     "worldbank.org", "adb.org", "fao.org", "ifad.org", "undp.org", "unicef.org",
#     "wfp.org", "woah.org", "oie.int", "afdb.org", "iadb.org", "ebrd.com",
#     "cgiar.org", "ilri.org", "usaid.gov", "giz.de", "jica.go.jp", "ec.europa.eu",
#     "gatesfoundation.org", "un.org", "oecd.org", "aimforscale.org", "gsma.com",
# ]
# ACADEMIC_HINTS = ["edu", "ac.", "researchgate.net", "sciencedirect.com", "springer.com",
#                   "tandfonline.com", "mdpi.com", "nih.gov", "jstor.org", "scholar.google"]
# NEWS_HINTS = ["news", "times", "post", "reuters.com", "bbc.", "khmer", "bloomberg.com",
#               "theguardian.com", "aljazeera.com", "devex.com"]
# GOV_PATTERN = re.compile(r"(\.gov(\.[a-z]{2})?$)|(\.go\.[a-z]{2}$)|(\.gouv\.)|(\.gob\.)|(^|\.)moa\.|(^|\.)maff\.")


# def normalize_url(url: str) -> str:
#     """Canonical form used only for de-duplication."""
#     p = urlparse(url.strip())
#     host = p.netloc.lower()
#     if host.startswith("www."):
#         host = host[4:]
#     path = p.path.rstrip("/") or "/"
#     drop = ("utm_", "fbclid", "gclid", "ref", "source")
#     query = [(k, v) for k, v in parse_qsl(p.query) if not k.lower().startswith(drop)]
#     return urlunparse((p.scheme.lower(), host, path, "", urlencode(sorted(query)), ""))


# def is_pdf(url: str) -> bool:
#     return urlparse(url).path.lower().endswith(".pdf")


# def classify_source(url: str) -> str:
#     host = urlparse(url).netloc.lower()
#     if host.startswith("www."):
#         host = host[4:]
#     if GOV_PATTERN.search(host):
#         return "Government"
#     if any(host == d or host.endswith("." + d) for d in MULTILATERAL_DOMAINS):
#         return "Multilateral / Donor"
#     if any(h in host for h in ACADEMIC_HINTS):
#         return "Academic / Research"
#     if any(h in host for h in NEWS_HINTS):
#         return "News / Media"
#     if host.endswith(".org"):
#         return "NGO / Non-profit"
#     if host.endswith(".com") or host.endswith(".io") or host.endswith(".co"):
#         return "Private / Commercial"
#     return "Other"


# def is_official(source_type: str) -> bool:
#     return source_type in ("Government", "Multilateral / Donor")


# DATE_PATTERNS = [
#     re.compile(r"\b(20\d{2})[-/](0[1-9]|1[0-2])[-/](0[1-9]|[12]\d|3[01])\b"),
#     re.compile(r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+(?:\d{1,2},?\s+)?(20\d{2})\b", re.I),
#     re.compile(r"\b(20\d{2})\b"),
# ]


# def extract_date(result: dict) -> tuple[str, str]:
#     """Return (date, date_source). Prefer SerpAPI's published date, else guess a year."""
#     if result.get("date"):
#         return str(result["date"]), "serpapi"
#     text = " ".join([result.get("title", ""), result.get("snippet", ""), result.get("link", "")])
#     for pat in DATE_PATTERNS:
#         m = pat.search(text)
#         if m:
#             return m.group(0), "inferred_from_text"
#     return "", ""


# # --------------------------------------------------------------------------- #
# # Query generation
# # --------------------------------------------------------------------------- #
# def generate_queries(req: dict) -> list[str]:
#     category = req["category"]
#     if category not in QUERY_TEMPLATES:
#         raise ValueError(f"Unknown category '{category}'. Choose from: {list(QUERY_TEMPLATES)}")
#     mode = MODES[req["research_mode"]]
#     queries = [t.format(country=req["country"], sector=req["sector"].lower())
#                for t in QUERY_TEMPLATES[category]]
#     if req["research_mode"] == "comprehensive":
#         # Extra queries aimed at documents, which feed the later extraction scripts.
#         queries += [
#             f'{req["country"]} {req["sector"].lower()} {category.lower()} report filetype:pdf',
#             f'{req["country"]} {req["sector"].lower()} {category.lower()} annual report',
#         ]
#     return queries[: mode["max_queries"]]


# # --------------------------------------------------------------------------- #
# # SerpAPI search
# # --------------------------------------------------------------------------- #
# def serpapi_search(query: str, api_key: str, max_results: int, retries: int = 3) -> list[dict]:
#     params = {
#         "engine": "google",
#         "q": query,
#         "api_key": api_key,
#         "num": max_results,
#     }
#     for attempt in range(1, retries + 1):
#         try:
#             r = requests.get(SERPAPI_URL, params=params, timeout=60)
#             if r.status_code == 429 or r.status_code >= 500:
#                 raise requests.HTTPError(f"HTTP {r.status_code}")
#             r.raise_for_status()
#             return r.json().get("organic_results", [])
#         except (requests.RequestException, ValueError) as e:
#             if attempt == retries:
#                 print(f"  ! giving up on '{query}': {e}", file=sys.stderr)
#                 return []
#             wait = 2 ** attempt
#             print(f"  ! {e}; retrying in {wait}s", file=sys.stderr)
#             time.sleep(wait)
#     return []


# # --------------------------------------------------------------------------- #
# # Collect, classify, de-duplicate
# # --------------------------------------------------------------------------- #
# def collect_sources(req: dict, api_key: str) -> list[dict]:
#     mode = MODES[req["research_mode"]]
#     queries = generate_queries(req)
#     print(f"Generated {len(queries)} queries for {req['country']} / {req['sector']} / {req['category']}")

#     seen: dict[str, dict] = {}
#     raw_count = 0
#     for i, q in enumerate(queries, 1):
#         print(f"[{i}/{len(queries)}] {q}")
#         results = serpapi_search(q, api_key, mode["results_per_query"])
#         raw_count += len(results)
#         for res in results:
#             url = res.get("link", "")
#             if not url:
#                 continue
#             key = normalize_url(url)
#             position = res.get("position", 1)
#             score = round(1.0 / max(position, 1), 4)

#             if key in seen:
#                 # Same URL found by another query: keep the best score, record the query.
#                 prev = seen[key]
#                 prev["queries_matched"].append(q)
#                 prev["relevance_score"] = max(prev["relevance_score"], score)
#                 continue
#             date, date_src = extract_date(res)
#             stype = classify_source(url)
#             seen[key] = {
#                 "title": (res.get("title") or "").strip(),
#                 "url": url,
#                 "snippet": " ".join((res.get("snippet") or "").split())[:500],
#                 "source_type": stype,
#                 "is_official": is_official(stype),
#                 "is_pdf": is_pdf(url),
#                 "domain": urlparse(url).netloc.lower().removeprefix("www."),
#                 "date": date,
#                 "date_source": date_src,
#                 "relevance_score": score,
#                 "queries_matched": [q],
#                 "country": req["country"],
#                 "sector": req["sector"],
#                 "category": req["category"],
#                 "local_path": "",
#                 "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
#             }
#         time.sleep(0.3)  # be polite to the API

#     rows = list(seen.values())
#     # Official sources and PDFs first, then by relevance.
#     rows.sort(key=lambda r: (not r["is_official"], not r["is_pdf"], -r["relevance_score"]))
#     print(f"Collected {raw_count} raw results -> {len(rows)} unique URLs "
#           f"({raw_count - len(rows)} duplicates removed)")
#     return rows


# # --------------------------------------------------------------------------- #
# # Optional PDF download
# # --------------------------------------------------------------------------- #
# def safe_filename(text: str, maxlen: int = 80) -> str:
#     return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("_")[:maxlen] or "document"


# def download_pdfs(rows: list[dict], folder: str, max_mb: int = 50) -> None:
#     os.makedirs(folder, exist_ok=True)
#     pdfs = [r for r in rows if r["is_pdf"]]
#     print(f"Downloading {len(pdfs)} PDFs into '{folder}/' ...")
#     headers = {"User-Agent": "Mozilla/5.0 (research-agent; source discovery)"}
#     for n, row in enumerate(pdfs, 1):
#         name = f"{n:03d}_{safe_filename(row['domain'])}_{safe_filename(os.path.basename(urlparse(row['url']).path))}"
#         if not name.lower().endswith(".pdf"):
#             name += ".pdf"
#         path = os.path.join(folder, name)
#         try:
#             with requests.get(row["url"], headers=headers, timeout=60, stream=True) as r:
#                 r.raise_for_status()
#                 size = 0
#                 with open(path, "wb") as f:
#                     for chunk in r.iter_content(8192):
#                         size += len(chunk)
#                         if size > max_mb * 1024 * 1024:
#                             raise ValueError(f"larger than {max_mb} MB")
#                         f.write(chunk)
#             row["local_path"] = path
#             print(f"  ok  {name}")
#         except (requests.RequestException, ValueError) as e:
#             if os.path.exists(path):
#                 os.remove(path)
#             print(f"  fail {row['url']}: {e}", file=sys.stderr)


# # --------------------------------------------------------------------------- #
# # Save
# # --------------------------------------------------------------------------- #
# CSV_FIELDS = ["title", "url", "snippet", "source_type", "is_official", "is_pdf", "domain",
#               "date", "date_source", "relevance_score", "country", "sector", "category",
#               "queries_matched", "local_path", "retrieved_at"]


# def save_results(rows: list[dict], csv_path: str, json_path: str) -> None:
#     with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:  # utf-8-sig opens cleanly in Excel
#         w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
#         w.writeheader()
#         for r in rows:
#             out = dict(r)
#             out["queries_matched"] = " | ".join(r["queries_matched"])
#             w.writerow(out)
#     with open(json_path, "w", encoding="utf-8") as f:
#         json.dump(rows, f, indent=2, ensure_ascii=False)
#     print(f"Saved {len(rows)} sources to {csv_path} and {json_path}")


# # --------------------------------------------------------------------------- #
# def main():
#     load_dotenv()

#     ap = argparse.ArgumentParser(description="Discover web sources for a country/sector/category.")
#     ap.add_argument("--country")
#     ap.add_argument("--sector")
#     ap.add_argument("--category", choices=list(QUERY_TEMPLATES))
#     ap.add_argument("--mode", choices=list(MODES))
#     ap.add_argument("--output", default="discovered_sources.csv")
#     ap.add_argument("--docs-folder", default="downloaded_documents")
#     ap.add_argument("--download-pdfs", action="store_true", help="download discovered PDFs")
#     args = ap.parse_args()

#     req = dict(research_request)
#     if args.country: req["country"] = args.country
#     if args.sector: req["sector"] = args.sector
#     if args.category: req["category"] = args.category
#     if args.mode: req["research_mode"] = args.mode

#     api_key = os.environ.get("SERPAPI_API_KEY") or os.environ.get("SERP_API_KEY")
#     if not api_key:
#         sys.exit("Error: SERPAPI_API_KEY not found in .env file or environment variables.")

#     rows = collect_sources(req, api_key)
#     if args.download_pdfs:
#         download_pdfs(rows, os.path.join(args.docs_folder, safe_filename(req["country"])))
#     save_results(rows, args.output, os.path.splitext(args.output)[0] + ".json")


# if __name__ == "__main__":
#     main()

