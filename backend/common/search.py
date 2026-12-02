"""Shared SerpAPI search with pagination and an on-disk cache.

Safe to call from several threads at once (discovery runs its queries in parallel): the
counters are updated under a lock and cache files are written atomically. The API key is
only ever sent to SerpAPI; it is left out of cache keys and never logged.

Optional setting: SERPAPI_MAX_CONCURRENT (default 4), the most searches discovery runs at
once. It changes speed only; the number of searches (what SerpAPI bills) stays the same.
"""

import hashlib
import json
import os
import sys
import tempfile
import threading
import time

import requests
from common.paths import CACHE_DIR

SERPAPI_URL = "https://serpapi.com/search"
SEARCH_CACHE = os.path.join(CACHE_DIR, "search")
STATS = {"cache_hits": 0, "api_calls": 0}
_stats_lock = threading.Lock()
DEFAULT_MAX_CONCURRENT = 4


def max_concurrent_searches() -> int:
    """SERPAPI_MAX_CONCURRENT from the environment (at least 1)."""
    try:
        return max(1, int(os.environ.get("SERPAPI_MAX_CONCURRENT", DEFAULT_MAX_CONCURRENT)))
    except ValueError:
        return DEFAULT_MAX_CONCURRENT


def _count(stat: str) -> None:
    with _stats_lock:
        STATS[stat] += 1


def _write_atomic(path: str, data) -> None:
    """Write JSON to a temporary file, then rename it into place, so a reader (or a second
    thread running the same query) never sees a half-written cache file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def _cache_path(params: dict) -> str:
    clean = {k: v for k, v in params.items() if k != "api_key"}
    key = hashlib.sha256(json.dumps(clean, sort_keys=True).encode()).hexdigest()
    return os.path.join(SEARCH_CACHE, key + ".json")


class SearchUnavailable(RuntimeError):
    """SerpAPI refuses all searches: out of credits, rate-limited, or the key is invalid.
    Callers that ask for it (raise_unavailable=True) stop instead of carrying on without
    search results."""


OUT_OF_CREDIT = ("run out of searches", "invalid api key", "your account")


def _redact(error, params: dict) -> str:
    """An error message without the API key (requests puts the full URL, key included, in it)."""
    text = str(error)
    key = params.get("api_key")
    return text.replace(key, "***") if key else text


def _search_page(params: dict, session: requests.Session,
                 retries: int, use_cache: bool, raise_unavailable: bool = False):
    path = _cache_path(params)
    if use_cache and os.path.exists(path):
        _count("cache_hits")
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    for attempt in range(1, retries + 1):
        try:
            _count("api_calls")
            r = session.get(SERPAPI_URL, params=params, timeout=60)
            if raise_unavailable and r.status_code in (401, 403):
                raise SearchUnavailable(f"SerpAPI refused the search (HTTP {r.status_code}): check SERPAPI_API_KEY")
            if r.status_code in (400, 401, 403):
                r.raise_for_status()
            if r.status_code == 429 or r.status_code >= 500:
                if attempt == retries:
                    if raise_unavailable and r.status_code == 429:
                        raise SearchUnavailable("SerpAPI: too many requests or out of searches (HTTP 429)")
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
                if raise_unavailable and any(w in data["error"].lower() for w in OUT_OF_CREDIT):
                    raise SearchUnavailable(f"SerpAPI: {data['error']}")
                raise RuntimeError(data["error"])
            results = data.get("organic_results", [])
            _write_atomic(path, results)
            return results
        except SearchUnavailable:
            raise
        except requests.RequestException as error:
            if attempt == retries:
                print(f"  ! Search failed: {_redact(error, params)}", file=sys.stderr)
                return []
            time.sleep(2 ** attempt)
        except (ValueError, RuntimeError) as error:
            print(f"  ! API error: {_redact(error, params)}", file=sys.stderr)
            return []
    return []


def is_cached(query: str, max_results: int = 10, language: str = "en") -> bool:
    """True if serpapi_search(query, ...) would be answered from the cache (costs no search)."""
    params = {"engine": "google", "q": query, "num": min(10, max_results), "start": 0, "hl": language}
    return os.path.exists(_cache_path(params))


def serpapi_search(query: str, api_key: str, session: requests.Session,
                   max_results: int = 10, language: str = "en",
                   retries: int = 3, use_cache: bool = True,
                   page_size: int = 10, raise_unavailable: bool = False) -> list[dict]:
    """Search Google via SerpAPI, paginating with `start` for >10 results.

    A failed search returns [] (discovery carries on with the other queries). With
    raise_unavailable, a refused key or exhausted credits raise SearchUnavailable instead,
    so a caller can stop rather than continue without results."""
    results = []
    for start in range(0, max_results, page_size):
        n = min(page_size, max_results - start)
        params = {"engine": "google", "q": query, "api_key": api_key,
                  "num": n, "start": start, "hl": language}
        page = _search_page(params, session, retries, use_cache, raise_unavailable)
        for i, item in enumerate(page):
            item["position"] = start + i + 1  # overall rank, not per page
        results.extend(page)
        if len(page) < n:
            break
        time.sleep(0.3)
    return results[:max_results]