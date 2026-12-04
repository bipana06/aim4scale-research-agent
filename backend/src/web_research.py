#!/usr/bin/env python3
"""Web research engine: find candidates widely, then confirm each one on real pages.

How a human researcher fills a sheet, done the same way for Organizations, Projects and
Digital systems. Each sheet is a WebSpec (research_organizations.py, research_projects.py,
research_digital.py): what to look for, what to ask about each candidate and how its answer
becomes a row. Everything else is shared:

    1. Candidates (cheap, wide). Names only, from
         - the titles and snippets of every source discovery found (all categories),
         - narrow Gemini + Google Search questions, one per theme of the sheet,
         - names handed over by another step (seed organizations; tools that verified
           organizations and projects run).
       The same entity under different names is merged with the sheet's merge rules.
    2. Verification (one candidate at a time, in parallel). For each candidate:
         - a Google search (SerpAPI, cached): the exact name with the country (and sector);
           if that finds no page naming it, one looser search (acronym or name + country);
         - open up to PAGES_PER_CANDIDATE of the best pages: its own website first, then pages
           whose snippet names it, the country and the sector. PDFs are skimmed: only the pages
           that name it are read. For organizations, also the contact page;
         - one call to a fast model, which reads only those pages, decides whether they show
           the candidate is real and in scope, and fills in the row with a quote per claim.
       Then, without the model:
         - every quote is checked against the page text (read_document.verify_evidence);
         - contact details, websites and donor IDs must appear in the pages read, or they are
           dropped (nothing is guessed);
         - "verified" only if a quote naming the candidate was found in a page that names the
           country. Otherwise "requires_verification" (red in the sheet). Out of scope:
           left out of the sheet, with the reason kept in the extraction file and the log.
    3. Gap round. Themes with nothing verified get one more targeted search; new names found
       there are verified the same way. Themes still empty are reported as such ("little or
       no evidence found"), so a thin area is said to be thin instead of padded.

Results are written in the shape document extraction writes, so the merge steps, the app's
tables and the Excel export work unchanged. Each candidate's result is cached per country, so
a re-run only pays for new names.
"""

import csv
import hashlib
import json
import os
import re
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urljoin, urlparse

import httpx
import requests
from bs4 import BeautifulSoup
from google.genai import types
from pydantic import BaseModel, ConfigDict, Field

from common.env import triage_model
from common.llm import get_client, structured_config
from common.paths import CATEGORIES, Workspace
from common.progress import Reporter, current_reporter, use_reporter
from common.search import SearchUnavailable, is_cached, serpapi_search

import merge_organizations
import read_document

DEFAULT_FAST_MODEL = "gemini-3-flash-preview"
DEFAULT_CHECK_THINKING = 1024  # thinking tokens per candidate check (WEB_THINKING_BUDGET)
MAX_CANDIDATES = 80           # cost ceiling per sheet and run: candidates verified (best supported first)
GAP_EXTRA = 20                # the gap round may check this many more
CANDIDATE_CACHE_DAYS = 30     # a country's candidate list is reused this long (refresh to ask again)
CACHE_MATCH_MIN = 6           # a cached check is reused for a name sharing a key this long (not bare acronyms)
PAGES_PER_CANDIDATE = 3       # pages opened per candidate, besides an organization's contact page
RECHECK_PAGES = 2             # extra pages a "not shown in the country" rejection may open from its search
PDF_PAGES_PER_DOCUMENT = 3    # pages of a PDF skimmed: those naming the candidate
EXCERPT_CHARS = 9_000         # most text sent per page (~2k tokens)
SNIPPET_BATCH = 60            # search results per name-listing call
WORKERS = 8                   # candidates verified at once (Gemini calls are capped globally too)
STOP_POLL_SECONDS = 1.0       # how often a wait on parallel work checks whether the user pressed Stop
WEB_RESEARCH_KIND = "web research"
VERIFIED, REQUIRES_VERIFICATION, REJECTED = "verified", "requires_verification", "rejected"


def fast_model() -> str:
    """Model for checking candidates: GEMINI_FAST_MODEL, else a flash model."""
    return os.environ.get("GEMINI_FAST_MODEL") or DEFAULT_FAST_MODEL


def checking_thinking_budget() -> Optional[int]:
    """Thinking tokens allowed per candidate check: WEB_THINKING_BUDGET, default
    DEFAULT_CHECK_THINKING; "auto" lets the model decide. The check is a short read-and-quote
    task whose quotes are verified by code: on 19 Cambodia candidates, capped checks gave the
    same verdicts as uncapped ones (one borderline case flips either way), with no thinking
    tokens and about 4x faster."""
    value = os.environ.get("WEB_THINKING_BUDGET", "").strip().lower()
    if value == "auto":
        return None
    try:
        return int(value) if value else DEFAULT_CHECK_THINKING
    except ValueError:
        return DEFAULT_CHECK_THINKING


# ─── What a sheet supplies ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class WebSpec:
    """One sheet's part of web research.

    groups: themes for the search questions and the gap round:
        [{"key", "label", "ask": what to search for, "query": Google words for the gap round}]
        ("{sector}" in them is filled in).
    listing: what to list from search-result snippets, e.g. "organizations (government
        bodies, donors, ...)"; the name-listing prompt is shared.
    question_keys: the JSON keys a search question returns besides "name", with descriptions.
    assessment: pydantic schema of the model's answer. Must have decision, reason, the name
        field and evidence items with "source" (the source number) and "supporting_text".
    instructions(name, country, sector) -> the sheet's part of the checking prompt.
    to_entry(data, candidate, country) -> the row entry (without evidence and status).
    check(data, pages_text, page_urls, pages, country) -> values dropped because the pages
        don't contain them (contacts, IDs, websites); may change data in place.
    keys(name, country) -> merge keys: candidates sharing one are the same entity.
    group_of(entry) -> the theme key a verified entry covers (for the gap round).
    """

    category: str
    items_key: str
    name_field: str
    noun: str
    groups: list
    listing: str
    question_keys: str
    assessment: type
    instructions: Callable[[str, str, str], str]
    to_entry: Callable[[dict, "Candidate", str], dict]
    keys: Callable[[str, Optional[str]], set]
    group_of: Callable[[dict], Optional[str]]
    check: Optional[Callable] = None
    contact_page: bool = False      # also open the contact page of its own website
    self_reference: bool = False    # "the Project" in a quote counts as naming it
    search_with_sector: bool = True  # add the sector to the exact-name search
    version: str = "1"              # bump when the prompt or checks change: cached results are redone
    cache_dir: str = ""
    not_this: str = ""              # what is NOT this sheet's kind of thing, for the pre-screen
    screen_extra: Optional[Callable[[], str]] = None  # extra pre-screen rule (e.g. a project's period)
    screen_keep: str = ""           # what the pre-screen must always keep ("{sector}" is filled in)
    # words(name, country) -> the words that say which entity a name is; two names sharing only
    # an acronym are the same entity only if these agree (merge_organizations.key_links).
    words: Callable[[str, Optional[str]], set] = merge_organizations.name_words


# ─── Candidates ──────────────────────────────────────────────────────────────────────────


@dataclass
class Candidate:
    name: str
    type_hint: str = ""
    website: str = ""
    origins: set = field(default_factory=set)       # "sources", "search question", "seed", "gap round", ...
    mentions: list = field(default_factory=list)    # pages {url, title, snippet} that name it
    groups: set = field(default_factory=set)        # theme keys it was found under
    hints: dict = field(default_factory=dict)       # e.g. {"operator": "..."} handed over by another step

    def support(self) -> int:
        """How well supported the name is before checking: more origins and mentions first."""
        return 3 * len(self.origins) + len(self.mentions)


class NamedItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(description="Full name, with its acronym in parentheses if known")
    type: Optional[str] = Field(None, description="What kind it is, in a few words")
    rows: list[int] = Field(default_factory=list, description="Numbers of the results that name it")


class NameList(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[NamedItem] = Field(default_factory=list)


def _listing_prompt(spec: WebSpec, rows: list[tuple[int, dict]], country: str, sector: str) -> str:
    lines = "\n".join(f"[{i}] {r.get('title', '')} — {r.get('snippet', '')} ({r.get('domain', '')})"
                      for i, r in rows)
    return f"""Below are Google search results about {sector.lower()} in {country}.

{lines}

List every {spec.listing.format(sector=sector.lower(), country=country)}
For each give its full name (with acronym in parentheses if shown), what kind it is, and the
numbers of the results that name it. Only names that appear in the results; skip generic
descriptions that name nothing specific."""


def _ask_structured(model: str, prompt: str, schema: type, thinking_budget: Optional[int] = None) -> BaseModel:
    response = get_client().models.generate_content(model=model, contents=prompt,
                                                    config=structured_config(schema, thinking_budget))
    parsed = response.parsed
    if not isinstance(parsed, schema):
        if not response.text:
            raise ValueError("empty answer")
        parsed = schema.model_validate_json(response.text)
    return parsed


def candidates_from_sources(spec: WebSpec, rows: list[dict], country: str, sector: str, model: str,
                            reporter: Optional[Reporter] = None, listed: Optional[set] = None) -> list[Candidate]:
    """Names in the titles and snippets of discovered sources (no page is opened). The URLs of
    the rows that were listed successfully are added to `listed` (for the candidate cache)."""
    found: list[Candidate] = []
    numbered = list(enumerate(rows, start=1))
    for start in range(0, len(numbered), SNIPPET_BATCH):
        batch = numbered[start:start + SNIPPET_BATCH]
        _stop_point(reporter)  # outside the try: a Stop is not a failed batch
        try:
            answer = read_document._call_with_retry(
                lambda: _ask_structured(model, _listing_prompt(spec, batch, country, sector), NameList), reporter)
        except Exception as error:  # a failed batch loses names, never the run
            if reporter:
                reporter.failure(f"listing {spec.noun}s in search results", f"{type(error).__name__}: {error}")
            continue
        by_number = dict(batch)
        if listed is not None:
            listed.update(r.get("url", "") for _, r in batch)
        for item in answer.items:
            mentions = [{k: by_number[n].get(k, "") for k in ("url", "title", "snippet")}
                        for n in item.rows if n in by_number]
            found.append(Candidate(item.name.strip(), item.type or "", origins={"sources"}, mentions=mentions))
    return found


SCREEN_BATCH = 60  # candidates per pre-screen call


class ScreenDrop(BaseModel):
    model_config = ConfigDict(extra="forbid")
    number: int
    reason: str = Field(description="A few words: why it is clearly out of scope")


class ScreenAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    drop: list[ScreenDrop] = Field(default_factory=list)


def _screen_line(number: int, candidate: Candidate) -> str:
    known = [f"type: {candidate.type_hint}"] if candidate.type_hint else []
    known += [f"{k}: {v}" for k, v in candidate.hints.items() if v]
    if candidate.website:
        known.append(f"website: {candidate.website}")
    seen = next((m for m in candidate.mentions if m.get("snippet") or m.get("title")), None)
    if seen:
        known.append(f'seen in: "{seen.get("title", "")} — {seen.get("snippet", "")}"'[:300])
    return f"[{number}] {candidate.name}" + (f" ({'; '.join(known)})" if known else "")


def screen_candidates(spec: WebSpec, candidates: list[Candidate], country: str, sector: str, model: str,
                      reporter: Optional[Reporter] = None) -> tuple[list[Candidate], list[tuple[Candidate, str]]]:
    """Drop names that are plainly out of scope before any page is opened or searched (one
    cheap call per SCREEN_BATCH names). Conservative: when unsure the model keeps a name, a
    failed call keeps the whole batch, and names the user typed in (seeds) are never dropped.
    Returns (kept, [(dropped, reason)])."""
    s = sector.lower()
    extra = spec.screen_extra() if spec.screen_extra else ""
    rules = [f"is not a {spec.noun} at all ({spec.not_this})" if spec.not_this else f"is not a {spec.noun} at all",
             f"works only in other countries, not in {country}",
             f"has nothing to do with {s} or farming (e.g. a pet charity, a sports body, a grocery shop)"]
    if extra:
        rules.append(extra)
    kept, dropped = [], []
    screened = [c for c in candidates if "seed" not in c.origins]
    kept += [c for c in candidates if "seed" in c.origins]
    for start in range(0, len(screened), SCREEN_BATCH):
        batch = screened[start:start + SCREEN_BATCH]
        _stop_point(reporter)
        lines = "\n".join(_screen_line(i, c) for i, c in enumerate(batch, start=1))
        prompt = f"""Candidate {spec.noun}s for a {s} assessment of {country}, with what is known about each:

{lines}

Which are CLEARLY out of scope? Drop a candidate only if what is shown makes it plain that it:
""" + "\n".join(f"- {r}" for r in rules) + f"""
""" + (f"Always keep {spec.screen_keep.format(sector=s)}.\n" if spec.screen_keep else "") + f"""When in doubt, keep it: every kept name is checked on its own pages afterwards. Give the number
and a short reason for each candidate to drop. An empty list is fine."""
        try:
            answer = read_document._call_with_retry(lambda: _ask_structured(model, prompt, ScreenAnswer), reporter)
        except Exception as error:  # keep the batch: screening is a saving, never a filter of record
            if reporter:
                reporter.failure(f"pre-screening {spec.noun}s", f"{type(error).__name__}: {error}")
            kept += batch
            continue
        reasons = {d.number: d.reason for d in answer.drop if 1 <= d.number <= len(batch)}
        for i, candidate in enumerate(batch, start=1):
            if i in reasons:
                dropped.append((candidate, reasons[i]))
            else:
                kept.append(candidate)
    order = {id(c): i for i, c in enumerate(candidates)}
    kept.sort(key=lambda c: order[id(c)])
    return kept, dropped


def _log_screened(label: str, dropped: list[tuple[Candidate, str]], reporter: Reporter) -> None:
    if not dropped:
        return
    reporter.add("web_screened_out", len(dropped))
    reporter.log(f"{label}: {len(dropped)} names left out before checking (clearly out of scope):")
    for candidate, reason in dropped:
        reporter.log(f"  · {candidate.name}: {reason}")


SEARCH_QUESTION = """Use Google Search to find {ask} in {country} ({sector}).
Search official, donor, NGO, company and news sources. List each one once.
Return ONLY a JSON array (no prose, no code fence) of objects with keys "name" (full name with
acronym in parentheses if known), {keys}, and "source" (the URL of the page where you found it).
Only items you found in search results."""


def _parse_json_array(text: str) -> list[dict]:
    match = re.search(r"\[.*\]", text or "", re.S)
    if not match:
        return []
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return []
    return [d for d in data if isinstance(d, dict) and str(d.get("name") or "").strip()]


def candidates_from_search_question(spec: WebSpec, group: dict, country: str, sector: str, model: str,
                                    reporter: Optional[Reporter] = None) -> Optional[list[Candidate]]:
    """Names from one narrow Gemini + Google Search question. Nothing here is trusted yet:
    every name is checked on real pages before it reaches the sheet. None if the call failed
    (so the candidate cache asks again next run)."""
    prompt = SEARCH_QUESTION.format(ask=group["ask"].format(sector=sector.lower()), sector=sector.lower(),
                                    country=country, keys=spec.question_keys)

    budget = checking_thinking_budget()  # a list-making task: the same cap as the checks

    def ask():
        response = get_client().models.generate_content(
            model=model, contents=prompt,
            config=types.GenerateContentConfig(
                tools=[types.Tool(google_search=types.GoogleSearch())],
                thinking_config=types.ThinkingConfig(thinking_budget=budget) if budget is not None else None))
        grounding = response.candidates[0].grounding_metadata if response.candidates else None
        if reporter:
            reporter.add("grounded_searches", len(getattr(grounding, "web_search_queries", None) or []))
        return _parse_json_array(response.text)

    try:
        items = read_document._call_with_retry(ask, reporter)
    except Exception as error:
        if reporter:
            reporter.failure(f"search question: {group['label']}", f"{type(error).__name__}: {error}")
        return None
    return [Candidate(str(d["name"]).strip(), str(d.get("type") or ""), _plain_site(d.get("website")),
                      origins={"search question"}, groups={group["key"]},
                      mentions=[{"url": _plain_site(d.get("source")), "title": "", "snippet": "", "lead": True}]
                      if _plain_site(d.get("source")) else [],
                      hints={k: v for k, v in d.items() if k not in ("name", "type", "website", "source") and v})
            for d in items]


def merge_candidates(spec: WebSpec, candidates: list[Candidate], country: Optional[str] = None) -> list[Candidate]:
    """One candidate per entity (the sheet's merge keys), best supported first."""
    groups = merge_organizations.group_entries(
        [{"name": c.name, "candidate": c} for c in candidates],
        lambda entry: spec.keys(entry["name"], country), name=lambda entry: entry["name"],
        words=lambda entry: spec.words(entry["name"], country))
    merged = []
    for group in groups:
        items = [g["candidate"] for g in group]
        hints: dict = {}
        for c in items:
            for k, v in c.hints.items():
                hints.setdefault(k, v)
        merged.append(Candidate(
            merge_organizations._best_name([c.name for c in items]),
            next((c.type_hint for c in items if c.type_hint), ""),
            next((c.website for c in items if c.website), ""),
            set().union(*(c.origins for c in items)),
            [m for c in items for m in c.mentions],
            set().union(*(c.groups for c in items)),
            hints))
    merged.sort(key=lambda c: (-c.support(), c.name.lower()))
    return merged


# ─── Candidate cache: the same country gets the same list ───────────────────────────────
#
# The search questions, the listing of discovery results and the pre-screen are asked once
# per country, sheet and sector, and their result is reused by later runs and sessions for
# CANDIDATE_CACHE_DAYS: Gemini words its answers differently each time, so asking again would
# only bring in re-worded names that all need checking. New discovery results (e.g. from a
# chat request) are still listed, and names handed over by other sheets or typed in are added.


def _candidate_to_dict(c: Candidate) -> dict:
    data = asdict(c)
    data["origins"], data["groups"] = sorted(c.origins), sorted(c.groups)
    return data


def _candidate_from_dict(d: dict) -> Candidate:
    return Candidate(d["name"], d.get("type_hint", ""), d.get("website", ""), set(d.get("origins", [])),
                     list(d.get("mentions", [])), set(d.get("groups", [])), dict(d.get("hints", {})))


def _candidate_cache_file(spec: WebSpec, workspace: Workspace, sector: str) -> Path:
    name = f"{spec.cache_dir or spec.items_key}_{re.sub(r'[^a-z0-9]+', '_', sector.lower())}.json"
    return workspace.country_root / "cache" / "candidates" / name


def empty_candidate_cache(spec: WebSpec) -> dict:
    return {"version": spec.version, "created": datetime.now(timezone.utc).isoformat(),
            "listed_urls": [], "questions": [], "candidates": [], "screened_out": {}}


def load_candidate_cache(spec: WebSpec, workspace: Workspace, sector: str) -> dict:
    """The saved candidate list, or an empty one if there is none, it is older than
    CANDIDATE_CACHE_DAYS or the sheet's definition changed (spec.version)."""
    empty = empty_candidate_cache(spec)
    path = _candidate_cache_file(spec, workspace, sector)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        created = datetime.fromisoformat(data["created"])
    except (OSError, ValueError, KeyError):
        return empty
    if data.get("version") != spec.version or datetime.now(timezone.utc) - created > timedelta(days=CANDIDATE_CACHE_DAYS):
        return empty
    return data


def save_candidate_cache(spec: WebSpec, workspace: Workspace, sector: str, data: dict) -> None:
    path = _candidate_cache_file(spec, workspace, sector)
    path.parent.mkdir(parents=True, exist_ok=True)
    _save(path, data)


HANDED_OVER = {"seed", "project", "organization"}  # added fresh each run, not cached


def _strong_keys(spec: WebSpec, name: str, country: Optional[str]) -> set:
    """Name keys long enough to identify an entity on their own (no bare acronyms: "AFD" is
    both Action for Development and Agence Française de Développement)."""
    return {k for k in spec.keys(name, country) if len(k) >= CACHE_MATCH_MIN}


# ─── Pages for one candidate ─────────────────────────────────────────────────────────────

_local = threading.local()


def _session() -> requests.Session:
    """One HTTP session per thread for SerpAPI (sessions are not thread-safe)."""
    if not hasattr(_local, "session"):
        _local.session = requests.Session()
    return _local.session


def _plain_site(url) -> str:
    url = read_document._plain_url(str(url or "").strip()) or ""
    return url if url.startswith("http") else ""


def name_patterns(name: str) -> list[re.Pattern]:
    """How a page can name the candidate: read_document's patterns (full name, upper-case
    acronyms) plus a mixed-case short name in brackets, e.g. "(CelAgrid)"."""
    patterns = read_document._name_patterns([name])
    for short in re.findall(r"\(([A-Za-z][A-Za-z0-9&.-]{2,14})\)", name):
        patterns.append(re.compile(rf"\b{re.escape(short.lower())}\b"))
    return patterns


def _acronym(name: str) -> str:
    match = re.search(r"\(([A-Za-z][A-Za-z0-9&.-]{1,14})\)", name or "")
    return match.group(1) if match else ""


def _plain_name(name: str) -> str:
    """The name without "(ACRONYM)", for an exact-phrase search."""
    return re.sub(r"\s*\([^)]*\)", "", name).strip() or name


def _queries(spec: WebSpec, candidate: Candidate, country: str, sector: str) -> list[str]:
    """The exact-name search, then a looser fallback (only run if the first finds nothing usable)."""
    plain = _plain_name(candidate.name)
    short = _acronym(candidate.name)
    first = f'"{plain}" {country}' + (f" {sector}" if spec.search_with_sector else "")
    fallback = f'"{short}" {country}' if short else f"{plain} {country}"
    return [first, fallback]


def _host(url: str) -> str:
    host = urlparse(url or "").netloc.lower()
    return host[4:] if host.startswith("www.") else host


def _name_tokens(name: str) -> set[str]:
    """Distinctive pieces of a name for recognizing its website: acronyms and long words."""
    acronyms = {a.lower() for a in re.findall(r"\(([A-Za-z0-9-]{2,12})\)", name)}
    words = {w.lower() for w in re.findall(r"[A-Za-z]{5,}", re.sub(r"\([^)]*\)", "", name))}
    generic = {"ministry", "department", "national", "international", "organization", "organisation",
               "association", "institute", "university", "development", "agriculture", "general",
               "foundation", "company", "limited", "cooperative", "council", "centre", "center",
               "project", "programme", "program", "livestock", "system", "information", "platform",
               "management", "improvement", "support", "sustainable", "health", "value", "chains"}
    return acronyms | (words - generic)


def _own_site(url: str, candidate: Candidate) -> bool:
    """True if url is (probably) on the candidate's own website."""
    host = _host(url)
    if not host:
        return False
    if candidate.website and _host(candidate.website) and (
            host == _host(candidate.website) or host.endswith("." + _host(candidate.website))):
        return True
    labels = set(re.split(r"[.-]", host))
    return bool(_name_tokens(candidate.name) & labels)


def _mentions(text: str, patterns: list[re.Pattern]) -> bool:
    lowered = (text or "").lower()
    return any(p.search(lowered) for p in patterns)


def choose_pages(candidate: Candidate, results: list[dict], country: str,
                 sector_terms: list[str]) -> list[dict]:
    """The pages worth opening, best first: {url, title, snippet}.

    Own-website pages that name the country come first (they carry the best description and
    contacts), then other pages whose snippet names the candidate, the country and the
    sector, then the rest that name it. Pages naming it neither in the snippet nor by
    their address are dropped. Duplicates are dropped.
    """
    patterns = name_patterns(candidate.name)
    pool, seen = [], set()
    for item in [{**m, "from_mentions": True} for m in candidate.mentions] + [
            {"url": r.get("link", ""), "title": r.get("title", ""), "snippet": r.get("snippet", "")}
            for r in results]:
        url = (item.get("url") or "").strip()
        if not url.startswith("http") or url in seen:
            continue
        seen.add(url)
        pool.append(item)

    def score(item: dict) -> tuple:
        text = f"{item.get('title', '')} {item.get('snippet', '')}"
        own = _own_site(item["url"], candidate)
        # Pages handed over by another step, or where a search question said it found the name,
        # are leads: opened, and kept only if their text names the candidate.
        names_it = _mentions(text, patterns) or own or bool(item.get("names_it") or item.get("lead"))
        in_country = country.lower() in text.lower() or country.lower() in item["url"].lower()
        on_sector = any(t in text.lower() for t in sector_terms)
        return (not (own and in_country), not (names_it and in_country and on_sector),
                not names_it, not in_country)

    ranked = sorted(pool, key=score)
    return [item for item in ranked if score(item)[2] is False]


CONTACT_WORDS = re.compile(r"contact|reach us|get in touch|offices?\b|where we work", re.I)


def find_related_pages(url: str, country: str, contact: bool = True) -> list[str]:
    """Pages linked from an own-website page that are worth reading too: its page about the
    country (e.g. /where-we-work/cambodia) and, for organizations, its contact page (one
    naming the country preferred). Same website only."""
    try:
        response = httpx.get(url, follow_redirects=True, timeout=read_document.REDIRECT_TIMEOUT_SECONDS,
                             headers={"User-Agent": read_document.USER_AGENT})
        if response.status_code >= 400 or "html" not in response.headers.get("content-type", ""):
            return []
    except httpx.HTTPError:
        return []
    soup = BeautifulSoup(response.text, "html.parser")
    place = country.lower()
    country_links, contact_links = [], []
    for a in soup.find_all("a", href=True):
        text = f"{a.get_text(' ', strip=True)} {a['href']}".lower()
        link = urljoin(str(response.url), a["href"]).split("#")[0]
        if not link.startswith("http") or _host(link) != _host(str(response.url)) or link == str(response.url):
            continue
        if place in text:
            country_links.append((len(link), link))
        if contact and CONTACT_WORDS.search(text):
            contact_links.append((place not in text, len(link), link))
    found = [min(country_links)[1]] if country_links else []
    if contact_links and min(contact_links)[2] not in found:
        found.append(min(contact_links)[2])
    return found


CONTACT_LINE = re.compile(r"@|\+?\d[\d\s().-]{6,}\d|\b(tel|phone|fax|e-?mail|contact|director|representative|"
                          r"head of|manager|coordinator|officer|address)\b", re.I)


def excerpt(document: dict, patterns: list[re.Pattern], country: str, sector_terms: list[str]) -> str:
    """The parts of a page worth sending, with page labels, at most EXCERPT_CHARS.

    PDFs are skimmed: only pages that name the candidate (up to PDF_PAGES_PER_DOCUMENT).
    Long web pages keep the lines that name the candidate, the country, the sector or a
    contact detail, with a little context around each.
    """
    pages = document["pages"]
    if document["kind"] == "pdf":
        hits = [p for p in pages if _mentions(str(p["text"]), patterns)]
        if not hits:
            return ""
        parts = [f"[Page {p['page']}]\n{p['text']}" for p in hits[:PDF_PAGES_PER_DOCUMENT]]
        return "\n\n".join(parts)[:EXCERPT_CHARS]
    text = "\n".join(str(p["text"]) for p in pages)
    if len(text) <= EXCERPT_CHARS:
        return text
    lines = text.splitlines()
    keep = set()
    for i, line in enumerate(lines):
        low = line.lower()
        if (_mentions(line, patterns) or country.lower() in low or CONTACT_LINE.search(line)
                or any(t in low for t in sector_terms)):
            keep.update(range(max(0, i - 2), min(len(lines), i + 3)))
    kept = "\n".join(lines[i] for i in sorted(keep)) or text
    return kept[:EXCERPT_CHARS]


# ─── Checks without the model ────────────────────────────────────────────────────────────


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text or "")


def checked_website(value, page_text: str, page_urls: list[str]) -> Optional[str]:
    """The website if the pages read show it (in their text or as one of their addresses)."""
    site = _plain_site(value)
    if site and (_host(site) in page_text.lower() or any(_host(u) == _host(site) for u in page_urls)):
        return site
    return None


def checked_id(value: Optional[str], page_text: str) -> Optional[str]:
    """A donor ID only if its digits (or its letters-and-digits code) appear in the pages read."""
    if not value:
        return None
    codes = re.findall(r"[A-Za-z]*\d[\w.-]*", value)
    flat = re.sub(r"\s+", "", page_text.lower())
    return value if codes and all(code.lower() in flat for code in codes) else None


# ─── Search budget ───────────────────────────────────────────────────────────────────────

DEFAULT_SEARCHES_PER_SHEET = 25


def searches_per_sheet() -> int:
    """WEB_SEARCHES_PER_SHEET: most new (uncached) SerpAPI searches web research may spend per
    sheet and run (default 25; 0 = none). Raise it on a paid plan."""
    try:
        return max(0, int(os.environ.get("WEB_SEARCHES_PER_SHEET", DEFAULT_SEARCHES_PER_SHEET)))
    except ValueError:
        return DEFAULT_SEARCHES_PER_SHEET


class SearchBudget:
    """Counts new SerpAPI searches against a limit. Cached searches are free and always allowed.
    Thread-safe: candidates are checked in parallel."""

    def __init__(self, limit: int, reporter: Optional[Reporter] = None):
        self.limit, self.used, self.reporter = limit, 0, reporter
        self._lock = threading.Lock()

    def take(self, query: str) -> bool:
        if is_cached(query):
            if self.reporter:
                self.reporter.add("web_searches_cached")
            return True
        with self._lock:
            if self.used >= self.limit:
                if self.reporter:
                    self.reporter.add("web_searches_skipped")
                return False
            self.used += 1
        if self.reporter:
            self.reporter.add("web_searches")
        return True


# ─── Checking one candidate ──────────────────────────────────────────────────────────────


def _assess_prompt(spec: WebSpec, candidate: Candidate, sources: list[dict], country: str, sector: str) -> str:
    blocks = "\n\n".join(f"<source number=\"{i}\" url=\"{src['url']}\" title=\"{src.get('title') or ''}\">\n"
                         f"{src['text']}\n</source>" for i, src in enumerate(sources, start=1))
    hints = "".join(f"\n(Another step suggests {k}: {v}. Use it only if the sources confirm it.)"
                    for k, v in candidate.hints.items())
    return f"""{blocks}

You are checking one {spec.noun} for a {sector.lower()} sector assessment of {country}: "{candidate.name}".{hints}
Use ONLY the sources above; never add facts from memory.

{spec.instructions(candidate.name, country, sector)}

country_not_shown: true only when you answer not_confirmed because these sources don't show
its work in {country} (they cover it globally or in other countries); false otherwise.

evidence: 1-4 items. Each has a claim, the number of its source and supporting_text copied
exactly from that source (one continuous passage, no "...", no changed words). At least one
should show it in {country}."""


def ask_assessment(spec: WebSpec, model: str, candidate: Candidate, sources: list[dict], country: str,
                   sector: str) -> BaseModel:
    """One model call: is this candidate real and in scope, and its row. Tests replace this."""
    return _ask_structured(model, _assess_prompt(spec, candidate, sources, country, sector), spec.assessment,
                           checking_thinking_budget())


_unopened_lock = threading.Lock()


def unopened_record(workspace: Workspace) -> Path:
    """The session's pages web research couldn't open: {url: {"status", "error", "categories"}}
    (listed in the Sources tab)."""
    return workspace.root / "unopened.json"


def _record_unopened(workspace: Workspace, url: str, category: Optional[str], status: str, error: str) -> None:
    path = unopened_record(workspace)
    with _unopened_lock:
        try:
            record = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except ValueError:
            record = {}
        entry = record.setdefault(url, {"status": status, "error": error, "categories": []})
        entry.update(status=status, error=error)
        if category and category not in entry["categories"]:
            entry["categories"].append(category)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


def _is_blocked(error: Exception) -> bool:
    """The site refused the reader (HTTP 401/403), now or when it was remembered as dead."""
    return isinstance(error, read_document.BlockedBySite) or (
        isinstance(error, httpx.HTTPStatusError) and error.response.status_code in read_document.BLOCKED_CODES)


def _open(workspace: Workspace, url: str, reporter: Optional[Reporter], category: Optional[str] = None) -> Optional[dict]:
    """A page's text through the shared text cache; None if it can't be read (then it's
    recorded for the Sources tab, and counted once for the "Failed to open" card)."""
    try:
        document = read_document.load_document(workspace, url)
        if reporter:
            reporter.add("pages_opened")
        return document
    except Exception as error:
        blocked = _is_blocked(error)
        if reporter:
            reporter.add("documents_blocked" if blocked
                         else "dead_links_skipped" if isinstance(error, read_document.DeadLink) else "pages_failed")
            reporter.add_unique("links_unopened", url)
        _record_unopened(workspace, url, category, "blocked" if blocked else "failed",
                         f"{type(error).__name__}: {error}"[:300])
    return None


def _cache_file(spec: WebSpec, workspace: Workspace, candidate: Candidate, sector: str, model: str) -> Path:
    key = "|".join([spec.version, model, sector.lower(), " ".join(sorted(spec.keys(candidate.name, None)))])
    return (workspace.country_root / "cache" / (spec.cache_dir or f"{spec.items_key}_research")
            / (hashlib.sha256(key.encode()).hexdigest()[:24] + ".json"))


_index_lock = threading.Lock()
_indexes: dict = {}


def _index_file(spec: WebSpec, workspace: Workspace, sector: str, model: str) -> Path:
    key = "|".join([spec.version, model, sector.lower()])
    return _cache_file(spec, workspace, Candidate("x"), sector, model).parent / \
        f"index_{hashlib.sha256(key.encode()).hexdigest()[:12]}.json"


def _check_index(spec: WebSpec, workspace: Workspace, sector: str, model: str) -> dict:
    """{strong name key: cache file name} for one sheet, model and sector. Built from the
    cached results the first time (their file name proves which model and version made them)."""
    path = _index_file(spec, workspace, sector, model)
    with _index_lock:
        if str(path) in _indexes:
            return _indexes[str(path)]
        index: dict = {}
        if path.exists():
            try:
                index = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                index = {}
        else:
            for file in path.parent.glob("*.json") if path.parent.exists() else []:
                if file.name.startswith("index_"):
                    continue
                try:
                    name = json.loads(file.read_text(encoding="utf-8")).get("candidate")
                except (OSError, ValueError):
                    continue
                if name and _cache_file(spec, workspace, Candidate(name), sector, model) == file:
                    for key in _strong_keys(spec, name, workspace.country):
                        index.setdefault(key, file.name)
        _indexes[str(path)] = index
        return index


def _remember_check(spec: WebSpec, workspace: Workspace, sector: str, model: str, path: Path, names: list[str]) -> None:
    index = _check_index(spec, workspace, sector, model)
    with _index_lock:
        changed = False
        for name in names:
            for key in _strong_keys(spec, name, workspace.country):
                if key not in index:
                    index[key], changed = path.name, True
        if changed:
            _save(_index_file(spec, workspace, sector, model), index)


def cached_check(spec: WebSpec, workspace: Workspace, candidate: Candidate, sector: str, model: str) -> Optional[dict]:
    """The earlier check of this candidate: same name keys, else a cached check of the same
    entity under another wording ("ADB Cambodia" = "Asian Development Bank (ADB)")."""
    exact = _cache_file(spec, workspace, candidate, sector, model)
    paths = [exact] if exact.exists() else []
    if not paths:
        index = _check_index(spec, workspace, sector, model)
        paths = [exact.parent / index[k] for k in sorted(_strong_keys(spec, candidate.name, workspace.country))
                 if k in index]
    for path in paths:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return None


def _save(path: Path, result: dict) -> dict:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)
    return result


def _page_text(source: dict) -> str:
    return "\n".join(str(p["text"]) for p in source["document"]["pages"])


def research_candidate(spec: WebSpec, candidate: Candidate, workspace: Workspace, sector: str, model: str,
                       api_key: Optional[str], sector_terms: list[str],
                       reporter: Optional[Reporter] = None, use_cache: bool = True,
                       budget: Optional[SearchBudget] = None) -> dict:
    """Search, open pages, ask once, check everything. Returns one extraction "document":
    {"candidate", "source_url", "document_kind": "web research", "status",
     <items_key>: [entry] (empty unless kept), "pages", "reason", ...}."""
    country = workspace.country
    cache = _cache_file(spec, workspace, candidate, sector, model)
    earlier = cached_check(spec, workspace, candidate, sector, model) if use_cache else None
    if earlier is not None:
        if reporter:
            reporter.add("web_cached")
        return earlier

    # 1. Free leads first: pages discovery found that name it, its own website (from the
    # search questions) and the page a search question said it found it on. A SerpAPI search
    # is spent only if none of those shows it in the country, and only within the budget.
    patterns = name_patterns(candidate.name)
    opened: list[dict] = []
    seen: set = set()
    tried_related = False
    limit = PAGES_PER_CANDIDATE

    def add(url: str, document: dict, title: str = "") -> None:
        text = excerpt(document, patterns, country, sector_terms)
        if text.strip():
            opened.append({"url": url, "title": document.get("title") or title, "text": text, "document": document})

    def open_items(items: list[dict]) -> None:
        nonlocal tried_related
        for item in items:
            if len(opened) >= limit:
                return
            url = item["url"]
            if url in seen:
                continue
            seen.add(url)
            _stop_point(reporter)
            document = _open(workspace, url, reporter, spec.category)
            if not document:
                continue
            own = _own_site(url, candidate)
            # A page counts only if it names the candidate (its own homepage may show only a logo).
            if not own and not _mentions("\n".join(str(p["text"]) for p in document["pages"]), patterns):
                continue
            add(url, document, item.get("title", ""))
            if own and not tried_related and document["kind"] == "webpage":
                tried_related = True  # its page about the country, and the contact page
                for link in find_related_pages(url, country, spec.contact_page) or []:
                    if link not in seen and len(opened) <= limit:
                        seen.add(link)
                        _stop_point(reporter)
                        page = _open(workspace, link, reporter, spec.category)
                        if page:
                            add(link, page)

    def shows_country() -> bool:
        return any(country.lower() in _page_text(o).lower() for o in opened)

    leads = choose_pages(candidate, [], country, sector_terms)
    if candidate.website:
        leads.insert(0, {"url": candidate.website, "title": "", "snippet": "", "lead": True})
    open_items(leads)
    chosen = list(leads)
    searched = False

    def search() -> bool:
        """The name-and-country searches (within the budget); True if they opened new pages."""
        nonlocal searched
        searched = True
        before = len(opened)
        for query in _queries(spec, candidate, country, sector):
            _stop_point(reporter)
            if budget is not None and not budget.take(query):
                break
            try:
                results = serpapi_search(query, api_key, _session(), max_results=10, raise_unavailable=True)
            except SearchUnavailable:
                raise  # stops the step: checking without search results would only waste model calls
            except Exception as error:
                if reporter:
                    reporter.failure(f"search for {candidate.name}", f"{type(error).__name__}: {error}")
                continue
            found = [i for i in choose_pages(candidate, results, country, sector_terms) if not i.get("from_mentions")]
            chosen.extend(found)
            open_items(found)
            if found:  # the looser second search only when the exact name found nothing
                break
        return len(opened) > before

    if not shows_country() and api_key:
        search()

    # Nothing could be opened: the search snippets are all there is (never "verified").
    snippets_only = not opened
    if snippets_only:
        texts = [(i, f"{i.get('title', '')}\n{i.get('snippet', '')}") for i in chosen[:5] if i.get("snippet")]
        if not texts:  # not cached: a later run (other searches, a site back up) may find pages
            return {"candidate": candidate.name, "status": "no_sources", spec.items_key: [],
                    "reason": "No page or search result names it", "pages": []}
        opened = [{"url": i["url"], "title": i.get("title"), "text": t,
                   "document": {"kind": "snippet", "pages": [{"page": None, "text": t}]}} for i, t in texts]

    # 3. One model call over the opened pages.
    _stop_point(reporter)
    try:
        answer = read_document._call_with_retry(
            lambda: ask_assessment(spec, model, candidate, opened, country, sector), reporter)
    except Exception as error:
        if reporter:
            reporter.failure(f"checking {candidate.name}", f"{type(error).__name__}: {error}")
        return {"candidate": candidate.name, "status": "error", spec.items_key: [],
                "error": f"{type(error).__name__}: {error}", "pages": [o["url"] for o in opened]}
    data = answer.model_dump()
    # Rejected only because the free pages (its own site, pages that list it) don't show its work
    # in the country: search "name country" once and decide again over all the pages.
    rechecked = False
    recheck = data["decision"] == "not_confirmed" and bool(data.get("country_not_shown")) and not searched \
        and not snippets_only and bool(api_key)
    if recheck:
        limit = max(limit, len(opened) + RECHECK_PAGES)
    if recheck and search():
        _stop_point(reporter)
        rechecked = True
        if reporter:
            reporter.add("web_rechecked")
        try:
            answer = read_document._call_with_retry(
                lambda: ask_assessment(spec, model, candidate, opened, country, sector), reporter)
            data = answer.model_dump()
        except Exception as error:
            if reporter:
                reporter.failure(f"rechecking {candidate.name}", f"{type(error).__name__}: {error}")
    data[spec.name_field] = data.get(spec.name_field) or candidate.name

    # 4. Checks without the model: quotes, then contacts / IDs / websites, then status.
    names = [data[spec.name_field], candidate.name, _acronym(candidate.name), _acronym(data[spec.name_field])]
    evidence = []
    for number, source in enumerate(opened, start=1):
        items = [{**{k: v for k, v in e.items() if k != "source"}, "page": None}
                 for e in data["evidence"] if e["source"] == number]
        if not items:
            continue
        record = {"evidence": items}
        read_document.verify_evidence(record, source["document"]["pages"], source["url"],
                                      [n for n in names if n], spec.self_reference)
        for item in record["evidence"]:
            item["origin"] = "search snippet" if snippets_only else WEB_RESEARCH_KIND
            evidence.append(item)
    pages = [(o["url"], _page_text(o)) for o in opened]
    all_text = "\n".join(text for _, text in pages)
    dropped = spec.check(data, all_text, [o["url"] for o in opened], pages, country) if spec.check else []

    in_country = {url for url, text in pages if country.lower() in text.lower()}
    solid = [e for e in evidence if e.get("found") and e.get("mentions_entity") and e["source_url"] in in_country]
    if data["decision"] != "confirmed":
        status = REJECTED
    elif solid and not snippets_only:
        status = VERIFIED
    else:
        status = REQUIRES_VERIFICATION

    entry = {**spec.to_entry(data, candidate, country),
             "evidence": evidence,
             "verification_status": status,
             "unmatched_evidence_count": sum(1 for e in evidence if not e.get("found")),
             "unsupported_evidence_count": sum(1 for e in evidence if e.get("found") and not e.get("mentions_entity"))}
    result = {
        "candidate": candidate.name,
        "found_via": sorted(candidate.origins),
        "source_url": solid[0]["source_url"] if solid else opened[0]["url"],
        "document_title": f"Web research: {candidate.name}",
        "document_kind": WEB_RESEARCH_KIND,
        "status": status,
        "decision": data["decision"],
        "reason": data.get("reason", ""),
        "pages": [o["url"] for o in opened],
        "dropped": dropped,
        "searched": searched,
        "rechecked": rechecked,
        spec.items_key: [] if status == REJECTED else [entry],
        "unmatched_evidence_count": entry["unmatched_evidence_count"],
    }
    _save(cache, result)
    entry_names = [e.get(spec.name_field) for e in result[spec.items_key] if e.get(spec.name_field)]
    _remember_check(spec, workspace, sector, model, cache, [candidate.name] + entry_names)
    return result


# ─── The whole step ──────────────────────────────────────────────────────────────────────


def source_rows(workspace: Workspace) -> list[dict]:
    """Every discovered source of every category (titles and snippets), once per URL. Rows
    triage marked "no" count too: a snippet can still name something."""
    rows, seen = [], set()
    for category in CATEGORIES:
        path = workspace.source_list(category)
        if not path.exists():
            continue
        with path.open(newline="", encoding="utf-8-sig") as file:
            for row in csv.DictReader(file):
                url = (row.get("url") or "").strip()
                if url and url not in seen:
                    seen.add(url)
                    rows.append(row)
    return rows


def _verify_all(spec: WebSpec, candidates: list[Candidate], workspace: Workspace, sector: str, model: str,
                api_key: Optional[str], sector_terms: list[str], reporter: Reporter,
                use_cache: bool, budget: Optional[SearchBudget] = None) -> list[dict]:
    job_reporter = current_reporter()
    search_down = threading.Event()

    def cancelled(candidate: Candidate) -> dict:
        return {"candidate": candidate.name, "status": "cancelled", spec.items_key: []}

    def one(candidate: Candidate) -> dict:
        if reporter.cancelled() or search_down.is_set():
            return cancelled(candidate)
        try:
            with use_reporter(job_reporter):
                result = research_candidate(spec, candidate, workspace, sector, model, api_key, sector_terms,
                                            reporter, use_cache, budget)
        except Stopped:
            return cancelled(candidate)
        except SearchUnavailable as error:
            if not search_down.is_set():
                search_down.set()
                reporter.failure(f"{spec.category} web research",
                                 f"{error}. Stopped; what was checked is saved. Replace SERPAPI_API_KEY "
                                 f"(or wait for credits) and run again: checked items are reused.")
            return {"candidate": candidate.name, "status": "cancelled", spec.items_key: []}
        reporter.add(f"web_{result['status']}")
        mark = {VERIFIED: "✓", REQUIRES_VERIFICATION: "?", REJECTED: "✗"}.get(result["status"], "-")
        reason = f" — {result.get('reason')}" if result["status"] == REJECTED and result.get("reason") else ""
        reporter.log(f"  {mark} {candidate.name}: {result['status'].replace('_', ' ')}{reason}")
        return result

    # Waits in short steps so Stop takes effect at once: candidates not finished by then count as
    # not checked (a later run checks them; finished checks are cached).
    pool = ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="check")
    futures = [pool.submit(one, c) for c in candidates]
    try:
        pending = set(futures)
        while pending:
            _, pending = wait(pending, timeout=STOP_POLL_SECONDS, return_when=FIRST_COMPLETED)
            if pending and reporter.cancelled():
                break
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    results = [f.result() if f.done() and not f.cancelled() else cancelled(c) for f, c in zip(futures, candidates)]
    if search_down.is_set():
        raise SearchStopped(results)
    return results


class SearchStopped(Exception):
    """Search became unavailable during verification; carries the results checked so far."""

    def __init__(self, results: list[dict]):
        super().__init__("search unavailable")
        self.results = results


class Stopped(Exception):
    """The user pressed Stop. Raised between pages, searches and model calls; what was being
    worked on is dropped (nothing half-checked is cached)."""


def _stop_point(reporter: Optional[Reporter]) -> None:
    if reporter is not None and reporter.cancelled():
        raise Stopped()


def _run_parallel(calls: list, workers: int, reporter: Optional[Reporter], prefix: str) -> list:
    """Run calls (no-argument functions) in a thread pool; their results in order. When the user
    presses Stop, stop waiting at once: queued calls are dropped and Stopped is raised. Calls
    already running finish in the background and their results are not used."""
    pool = ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix=prefix)
    futures = [pool.submit(call) for call in calls]
    try:
        pending = set(futures)
        while pending:
            _, pending = wait(pending, timeout=STOP_POLL_SECONDS, return_when=FIRST_COMPLETED)
            if pending:
                _stop_point(reporter)
        return [f.result() for f in futures]
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _gap_round(spec: WebSpec, workspace: Workspace, sector: str, gaps: list[dict], cache: dict,
               candidates: list[Candidate], results: list[dict], budget: SearchBudget, model: str,
               listing_model: str, api_key: str, sector_terms: list[str], reporter: Reporter, use_cache: bool,
               max_candidates: int) -> tuple[list[dict], list[Candidate]]:
    """Themes with nothing verified get one targeted search each; new names found there are
    screened and checked. Returns the results and candidates with the gap round's added."""
    label, country = spec.category, workspace.country
    reporter.log(f"{label}: gap round for " + ", ".join(g["label"] for g in gaps))
    gap_rows = []
    for group in gaps:
        query = f"{country} {group['query'].format(sector=sector.lower())}"
        if not budget.take(query):
            reporter.log(f"{label}: search budget used up; gap round stops here")
            break
        try:
            gap_rows += [{"url": r.get("link", ""), "title": r.get("title", ""), "snippet": r.get("snippet", ""),
                          "domain": _host(r.get("link", ""))}
                         for r in serpapi_search(query, api_key, _session(), max_results=10,
                                                 raise_unavailable=True)]
        except SearchUnavailable as error:
            reporter.failure(f"{label} gap round", str(error))
            break
        except Exception as error:
            reporter.failure(f"gap search: {group['label']}", f"{type(error).__name__}: {error}")
    known = set().union(*(spec.keys(c.name, country) for c in candidates)) if candidates else set()
    gap_listed: set = set()
    gap_rows = [r for r in gap_rows if r["url"] not in set(cache["listed_urls"])]
    new = [c for c in merge_candidates(spec, candidates_from_sources(spec, gap_rows, country, sector, listing_model,
                                                                      reporter, listed=gap_listed), country)
           if not spec.keys(c.name, country) & known]
    for c in new:
        c.origins.add("gap round")
    new, gap_screened = screen_candidates(spec, new, country, sector, listing_model, reporter) if new else ([], [])
    _log_screened(f"{label} gap round", gap_screened, reporter)
    cache["listed_urls"] = sorted(set(cache["listed_urls"]) | gap_listed)
    cache["screened_out"].update({c.name: why for c, why in gap_screened})
    cache["candidates"] += [_candidate_to_dict(c) for c in new]
    save_candidate_cache(spec, workspace, sector, cache)
    room = max(0, max_candidates + GAP_EXTRA - len(candidates))
    if new and room:
        reporter.log(f"{label}: gap round checking {min(len(new), room)} new names")
        try:
            results += _verify_all(spec, new[:room], workspace, sector, model, api_key, sector_terms,
                                   reporter, use_cache, budget)
        except SearchStopped as stop:
            results += stop.results
        candidates = candidates + new[:room]
    return results, candidates


def research_category(spec: WebSpec, workspace: Workspace, *args, reporter: Optional[Reporter] = None,
                      **kwargs) -> dict:
    """See _research_category. A Stop before any candidate was checked ends the sheet with
    nothing new (the candidate list found so far is saved only once screening finishes)."""
    reporter = reporter or Reporter()
    started = time.time()
    try:
        return _research_category(spec, workspace, *args, reporter=reporter, **kwargs)
    except Stopped:
        reporter.log(f"{spec.category}: stopped")
        return {VERIFIED: 0, REQUIRES_VERIFICATION: 0, REJECTED: 0, "no_sources": 0, "error": 0, "candidates": 0,
                "seconds": round(time.time() - started), "thin": [], "search_stopped": False, "new_searches": 0,
                "stopped": True}


def _research_category(spec: WebSpec, workspace: Workspace, sector: str = "Livestock",
                      extra_candidates: Optional[list[Candidate]] = None, model: Optional[str] = None,
                      listing_model: Optional[str] = None, max_candidates: int = MAX_CANDIDATES,
                      search_questions: bool = True, gap_round: bool = True,
                      extra_terms: Optional[list[str]] = None, use_cache: bool = True,
                      reporter: Optional[Reporter] = None, search_budget: Optional[int] = None,
                      refresh_candidates: bool = False) -> dict:
    """Run web research for one sheet and write its extraction file. Returns counts, and
    "thin" (themes with nothing verified) for the run summary and the workbook.

    The candidate list comes from the country's candidate cache when there is one (see
    load_candidate_cache): only discovery results not listed before are listed, and only
    search questions not asked before are asked. refresh_candidates asks everything again."""
    reporter = reporter or Reporter()
    model = model or fast_model()
    listing_model = listing_model or triage_model()
    country = workspace.country
    api_key = os.environ.get("SERPAPI_API_KEY")
    sector_terms = [t.lower() for t in read_document.SECTOR_TERMS.get(sector.lower(), [sector.lower()])]
    sector_terms += [t.lower() for t in extra_terms or []]
    started = time.time()
    label = spec.category

    # 1. Candidates: the country's saved list, plus what has not been asked or listed yet (the
    # search questions run in parallel with the snippet listing).
    cache = empty_candidate_cache(spec) if refresh_candidates else load_candidate_cache(spec, workspace, sector)
    listed = set(cache["listed_urls"])
    rows = source_rows(workspace)
    new_rows = [r for r in rows if r.get("url") not in listed]
    to_ask = [g for g in spec.groups if g["key"] not in cache["questions"]] if search_questions else []
    known = [_candidate_from_dict(d) for d in cache["candidates"]]
    job_reporter = current_reporter()

    def in_job(fn, *args, **kwargs):
        with use_reporter(job_reporter):
            return fn(*args, **kwargs)

    newly_listed: set = set()
    answers = _run_parallel(
        [lambda: in_job(candidates_from_sources, spec, new_rows, country, sector, listing_model, reporter,
                        listed=newly_listed)]  # no new rows: no model call
        + [lambda g=g: in_job(candidates_from_search_question, spec, g, country, sector, model, reporter)
           for g in to_ask],
        len(spec.groups) + 1, reporter, "cand")
    fresh = answers[0]
    for group, answer in zip(to_ask, answers[1:]):
        if answer is not None:
            cache["questions"].append(group["key"])
            fresh += answer
    if known:
        reporter.log(f"{label}: {len(known)} names from this country's candidate list "
                     f"(saved {cache['created'][:10]}); {len(new_rows)} new search results listed, "
                     f"{len(to_ask)} search questions asked")
    else:
        reporter.log(f"{label}: {len(new_rows)} search results listed, {len(to_ask)} search questions asked")

    # Screen only names not screened before; names left out before stay out (seeds never are).
    known_keys = set().union(*(spec.keys(c.name, country) for c in known)) if known else set()
    out_keys = {k: why for name, why in cache["screened_out"].items() for k in spec.keys(name, country)}
    found_now = merge_candidates(spec, fresh + list(extra_candidates or []), country)
    seen_before = [c for c in found_now if spec.keys(c.name, country) & known_keys]
    new_names, again_out = [], []
    for c in found_now:
        if spec.keys(c.name, country) & known_keys:
            continue
        why = next((out_keys[k] for k in sorted(spec.keys(c.name, country)) if k in out_keys), None)
        if why and "seed" not in c.origins:
            again_out.append((c, why))
        else:
            new_names.append(c)
    kept_new, screened_out = screen_candidates(spec, new_names, country, sector, listing_model, reporter) \
        if new_names else ([], [])
    candidates = merge_candidates(spec, known + seen_before + kept_new, country)

    cache["listed_urls"] = sorted(listed | newly_listed)
    cache["screened_out"].update({c.name: why for c, why in screened_out})
    cache["candidates"] = [_candidate_to_dict(c) for c in candidates if c.origins - HANDED_OVER]
    save_candidate_cache(spec, workspace, sector, cache)

    reporter.add("web_candidates", len(candidates))
    reporter.log(f"{label}: {len(candidates)} candidates"
                 + (f" ({len(extra_candidates)} handed over)" if extra_candidates else ""))
    _log_screened(label, screened_out, reporter)
    if again_out:
        reporter.log(f"{label}: {len(again_out)} names left out again (screened out in an earlier run)")
    if len(candidates) > max_candidates:
        reporter.log(f"{label}: checking the {max_candidates} best supported; "
                     f"{len(candidates) - max_candidates} left for a later run")
        candidates = candidates[:max_candidates]

    budget = SearchBudget(searches_per_sheet() if search_budget is None else search_budget, reporter)

    # 2. Verify each. If search stops working, keep what was checked and skip the gap round.
    search_stopped = False
    try:
        results = _verify_all(spec, candidates, workspace, sector, model, api_key, sector_terms, reporter, use_cache,
                              budget)
    except SearchStopped as stop:
        results, search_stopped = stop.results, True

    # 3. Gap round: themes with nothing verified get one targeted search.
    def covered() -> set:
        # results may include rows other steps wrote (registry projects have no "status")
        return {spec.group_of(e) for r in results if r.get("status") == VERIFIED for e in r.get(spec.items_key, [])} \
            | {g for r, c in zip(results, candidates) if r.get("status") == VERIFIED for g in c.groups}

    gaps = [g for g in spec.groups if g["key"] not in covered()]
    if gap_round and api_key and gaps and not reporter.cancelled() and not search_stopped:
        try:
            results, candidates = _gap_round(spec, workspace, sector, gaps, cache, candidates, results, budget, model,
                                             listing_model, api_key, sector_terms, reporter, use_cache, max_candidates)
        except Stopped:
            pass  # what was checked before the Stop is saved below

    # 4. Save in the extraction-file shape the merge step reads. Results of earlier runs this
    # run did not re-check are kept (a follow-up adds to the sheet, never shrinks it), and so
    # are results other steps wrote there (e.g. registry projects).
    results = [r for r in results if r["status"] != "cancelled"]  # not checked: a later run will
    output = workspace.extractions_file(spec.category)
    checked = set().union(*(spec.keys(r["candidate"], country) for r in results)) if results else set()
    for earlier in read_document.load_results(output):
        if not earlier.get("candidate") or not spec.keys(earlier["candidate"], country) & checked:
            results.append(earlier)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    researched = [r for r in results if r.get("candidate")]
    counts = {status: sum(1 for r in researched if r["status"] == status)
              for status in (VERIFIED, REQUIRES_VERIFICATION, REJECTED, "no_sources", "error")}
    counts["candidates"] = len(researched)
    counts["seconds"] = round(time.time() - started)
    # A theme is "thin" only if it was really searched; a stopped run says nothing about it.
    counts["thin"] = [] if search_stopped else [g["label"] for g in spec.groups if g["key"] not in covered()]
    counts["search_stopped"] = search_stopped
    counts["new_searches"] = budget.used
    reporter.log(f"{label}: {budget.used} new SerpAPI searches (budget {budget.limit}; cached searches are free)")
    reporter.log(f"{label}: {counts[VERIFIED]} verified, {counts[REQUIRES_VERIFICATION]} need verification, "
                 f"{counts[REJECTED]} not confirmed or out of scope (of {len(researched)} checked, {counts['seconds']}s)")
    if counts["thin"]:
        reporter.log(f"{label}: little or no evidence found for: {', '.join(counts['thin'])}")
    save_coverage(workspace, spec.category, counts["thin"])
    return counts


# ─── Chat requests: a few names checked, or a short search, on demand ─────────────────────

REQUEST_CHECKS = 10   # most new names one "find more" request checks (each may use one search)


def _known_keys(spec: WebSpec, workspace: Workspace) -> set:
    """Keys of everything this session's sheet has a result for (kept, rejected or not found)."""
    keys: set = set()
    for result in read_document.load_results(workspace.extractions_file(spec.category)):
        names = [result.get("candidate")] + [e.get(spec.name_field) for e in result.get(spec.items_key, [])]
        for name in filter(None, names):
            keys |= spec.keys(name, workspace.country)
    return keys


def research_request(spec: WebSpec, workspace: Workspace, sector: str, *, names: Optional[list[str]] = None,
                     ask: str = "", max_checks: int = REQUEST_CHECKS, reporter: Optional[Reporter] = None) -> dict:
    """A chat request for one sheet: check the named entities, or find new ones for `ask` with
    one Google-grounded question (no SerpAPI) and check up to max_checks of them. Checks work
    as in a full run (free pages first, a search only if needed, cached results reused).
    Nothing is written to the sheet: the user decides (see add_results).

    Returns {"results": [...], "already_in_sheet": [names], "left_out": [(name, why)], "searches": n}."""
    reporter = reporter or Reporter()
    country, model = workspace.country, fast_model()
    candidates = [Candidate(n.strip(), origins={"seed"}) for n in names or [] if n.strip()]
    already, left_out = [], []
    if ask:
        group = {"key": "request", "label": ask, "ask": ask.replace("{", "(").replace("}", ")")}
        found = merge_candidates(spec, candidates_from_search_question(spec, group, country, sector, model, reporter)
                                 or [], country)
        known = _known_keys(spec, workspace)
        fresh = [c for c in found if not spec.keys(c.name, country) & known]
        already = [c.name for c in found if spec.keys(c.name, country) & known]
        try:
            kept, dropped = screen_candidates(spec, fresh, country, sector, triage_model(), reporter) \
                if fresh else ([], [])
        except Stopped:
            return {"results": [], "already_in_sheet": already, "left_out": [], "searches": 0}
        left_out = [(c.name, why) for c, why in dropped]
        candidates += kept
    candidates = merge_candidates(spec, candidates, country)[:max_checks]
    api_key = os.environ.get("SERPAPI_API_KEY")
    sector_terms = [t.lower() for t in read_document.SECTOR_TERMS.get(sector.lower(), [sector.lower()])]
    budget = SearchBudget(max(len(candidates), 1), reporter)
    try:
        results = _verify_all(spec, candidates, workspace, sector, model, api_key, sector_terms, reporter, True, budget)
    except SearchStopped as stop:
        results = stop.results
    return {"results": [r for r in results if r["status"] != "cancelled"], "already_in_sheet": already,
            "left_out": left_out, "searches": budget.used}


def add_results(spec: WebSpec, workspace: Workspace, results: list[dict]) -> None:
    """Put checked results into the sheet's extraction file (replacing earlier results for the
    same names), where the merge step reads them."""
    country = workspace.country
    new_keys = set().union(*(spec.keys(r["candidate"], country) for r in results)) if results else set()
    output = workspace.extractions_file(spec.category)
    kept = [r for r in read_document.load_results(output)
            if not r.get("candidate") or not spec.keys(r["candidate"], country) & new_keys]
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(kept + results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# ─── Coverage notes (thin areas are reported, not padded) ────────────────────────────────


def _coverage_file(workspace: Workspace) -> Path:
    return workspace.root / "merged" / "coverage.json"


def save_coverage(workspace: Workspace, category: str, thin: list[str]) -> None:
    path = _coverage_file(workspace)
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    data[category] = thin
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def coverage_notes(workspace: Workspace) -> list[str]:
    """Lines for the workbook: the themes web research found little or no evidence for."""
    path = _coverage_file(workspace)
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    return [f"{category}: little or no evidence found for {', '.join(thin)} (searched, nothing verified)."
            for category, thin in data.items() if thin]
