"""Shared SerpAPI search with pagination and an on-disk cache."""

import hashlib
import json
import os
import sys
import time

import requests
from common.paths import CACHE_DIR

SERPAPI_URL = "https://serpapi.com/search"
SEARCH_CACHE = os.path.join(CACHE_DIR, "search")
STATS = {"cache_hits": 0, "api_calls": 0}


def _cache_path(params: dict) -> str:
    clean = {k: v for k, v in params.items() if k != "api_key"}
    key = hashlib.sha256(json.dumps(clean, sort_keys=True).encode()).hexdigest()
    return os.path.join(SEARCH_CACHE, key + ".json")


def _search_page(params: dict, session: requests.Session,
                 retries: int, use_cache: bool):
    path = _cache_path(params)
    if use_cache and os.path.exists(path):
        STATS["cache_hits"] += 1
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    for attempt in range(1, retries + 1):
        try:
            STATS["api_calls"] += 1
            r = session.get(SERPAPI_URL, params=params, timeout=60)
            if r.status_code in (400, 401, 403):
                r.raise_for_status()
            if r.status_code == 429 or r.status_code >= 500:
                if attempt == retries:
                    r.raise_for_status()
                try:
                    wait = float(r.headers.get("Retry-After"))
                except (TypeError, ValueError):
                    wait = 2 ** attempt
                print(f"  ! HTTP {r.status_code}; retry in {wait}s", file=sys.stderr)
                time.sleep(wait)
                continue
            r.raise_for_status()
            data = r.json()
            if data.get("error"):
                # "no results" is a valid empty answer, not a failure
                if "hasn't returned any results" in data["error"]:
                    return []
                raise RuntimeError(data["error"])
            results = data.get("organic_results", [])
            os.makedirs(SEARCH_CACHE, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(results, f)
            return results
        except requests.RequestException as error:
            if attempt == retries:
                print(f"  ! Search failed: {error}", file=sys.stderr)
                return []
            time.sleep(2 ** attempt)
        except (ValueError, RuntimeError) as error:
            print(f"  ! API error: {error}", file=sys.stderr)
            return []
    return []


def serpapi_search(query: str, api_key: str, session: requests.Session,
                   max_results: int = 10, language: str = "en",
                   retries: int = 3, use_cache: bool = True,
                   page_size: int = 10) -> list[dict]:
    """Search Google via SerpAPI, paginating with `start` for >10 results."""
    results = []
    for start in range(0, max_results, page_size):
        n = min(page_size, max_results - start)
        params = {"engine": "google", "q": query, "api_key": api_key,
                  "num": n, "start": start, "hl": language}
        page = _search_page(params, session, retries, use_cache)
        for i, item in enumerate(page):
            item["position"] = start + i + 1  # overall rank, not per page
        results.extend(page)
        if len(page) < n:
            break
        time.sleep(0.3)
    return results[:max_results]