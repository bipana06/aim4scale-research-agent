#!/usr/bin/env python3
"""Run the whole research pipeline for one country, sector and set of categories.

The steps are the existing scripts, called as functions:

    0 profile    country_profile.ensure_profile      (once per country and sector)
    1 discover   source_discovery.discover_sources   (SerpAPI, cached)
    1.5 triage   source_triage.triage_sources        (Gemini scores title + snippet)
    1.8 registries project_registries.fetch_registry_projects (Projects only; official APIs, no Gemini)
    1.9 web      research_organizations / research_projects / research_digital (method="web",
                 the default): candidates from search results and search questions, each checked
                 on its own pages with a fast model (web_research.py). Organizations, then
                 Projects, then Digital, which also checks tools the other two found.
                 method="documents" reads documents in step 2 instead.
    - download   source_discovery.download_pdfs      (only PDFs triage picked, if asked)
    2 extract    read_document.run_extractions       (Gemini reads documents, quotes checked)
    3 merge      merge_*.run_merge                   (one row per entity, no Gemini)
    4 export     export_sheets.export_workbook       (no Gemini)

Where the tokens go, and how this keeps them down without weakening evidence:
    - Gemini reads whole documents only in step 2, which is by far the largest cost. It
      reads triaged sources best first and stops once `target_entries` entities have been
      found for a category (counted with the merge step, which is free), or after
      `max_sources` new sources, whichever comes first.
    - A document that several categories want is read once, for all of them together.
    - A category also stops when `stale_after` documents in a row add no new entity (the
      remaining sources are unlikely to), and a document already being read is abandoned
      between chunks once every category it was read for is done.
    - Triage (step 1.5) sees only titles and snippets, 40 per call.
    - Sources already extracted (in this session, or with the same prompt in another
      session of the same country) are not read again; profile and searches are cached.
Progress goes through a Reporter, so the app can show it while a job runs.

Command line (from backend/):
    python src/pipeline.py --country Cambodia --categories Organizations --target 10
    python src/pipeline.py --country Cambodia --categories Organizations,Projects --session demo
"""

import argparse
import csv
import json
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # so `common` imports work
from common.env import load_env
from common.paths import CATEGORIES, Workspace, canonical_category, canonical_country, relative_to_country
from common.progress import Reporter, use_reporter

import country_profile
import export_sheets
import extract_digital
import extract_projects
import merge_digital
import merge_organizations
import merge_projects
import project_registries
import read_document
import web_research
import research_digital
import research_organizations
import research_projects
import source_discovery
import source_triage

EXTRACTORS = {
    "Organizations": read_document.SPEC,
    "Projects": extract_projects.SPEC,
    "Digital": extract_digital.SPEC,
}

# Projects before Digital: the Digital sheet also lists tools named in project documents.
ORDER = ["Organizations", "Projects", "Digital"]

# The steps the app shows, in order: (key, label).
STEPS = [
    ("profile", "Building country profile"),
    ("discover", "Discovering sources"),
    ("triage", "Filtering and ranking sources"),
    ("registries", "Checking donor project registries"),
    ("web_organizations", "Researching and verifying organizations"),
    ("web_projects", "Researching and verifying projects"),
    ("web_digital", "Researching and verifying digital systems"),
    ("download", "Downloading documents"),
    ("extract", "Reading documents and extracting information"),
    ("verify", "Verifying evidence"),
    ("merge", "Updating research tables"),
    ("export", "Exporting workbook"),
]
LABELS = dict(STEPS)


@dataclass
class ResearchParams:
    country: str
    sector: str = "Livestock"
    categories: list[str] = field(default_factory=lambda: ["Organizations"])
    target_entries: int = 10        # per category: stop reading once this many are found
    targets: dict = field(default_factory=dict)  # per-category override, e.g. {"Projects": 25}
    max_sources: int = 25           # per category and run: cost ceiling on documents read
    download_pdfs: bool = False     # keep local copies of the PDFs that will be read
    seed_orgs: list[str] = field(default_factory=list)
    instructions: str = ""          # the user's focus; steers triage
    extra_queries: list[str] = field(default_factory=list)
    mode: str = "standard"          # discovery breadth: quick | standard | comprehensive
    min_score: int = 2              # triage score needed to read a source
    workers: int = 3                # documents read at once (Gemini calls are also capped globally)
    stale_after: int = 5            # stop a category after this many documents in a row add nothing new
    model: Optional[str] = None     # extraction model (default: GEMINI_MODEL)
    triage_model: Optional[str] = None  # default: GEMINI_TRIAGE_MODEL, else GEMINI_MODEL
    skip_discovery: bool = False    # reuse the workspace's source lists as they are
    use_search_cache: bool = True
    refresh_profile: bool = False
    export: bool = True             # the app exports from its own (edited) tables instead
    include_indirect: bool = False  # keep indirectly related entities (flagged) in the tables
    use_registries: bool = True     # Projects: also take projects from World Bank / IATI registries
    method: str = "web"             # "web": find candidates, verify each on its pages | "documents": read documents
    max_web_candidates: int = web_research.MAX_CANDIDATES  # web: candidates checked per sheet and run
    recent_years: int = research_projects.RECENT_YEARS     # projects that ended earlier are left out
    refresh_candidates: bool = False  # web: ask the search questions again instead of reusing the country's list

    def __post_init__(self) -> None:
        self.country = canonical_country(self.country)
        self.categories = [canonical_category(c) for c in self.categories]
        unknown = [c for c in self.categories if c not in CATEGORIES]
        if unknown or not self.categories:
            raise ValueError(f"Choose categories from {', '.join(CATEGORIES)}")
        if self.method not in ("web", "documents"):
            raise ValueError('method must be "web" or "documents"')
        if self.target_entries < 1 or self.max_sources < 1:
            raise ValueError("target_entries and max_sources must be at least 1")
        self.categories = [c for c in ORDER if c in self.categories]


def entity_counter(category: str) -> Callable[[list[dict]], int]:
    """How many distinct entities the step 2 results add up to, after merging.

    Only entities found in documents of the category's own list count toward the target:
    - a tool merely named in a project document is too thin to stop the search for;
    - registry projects (step 1.8) don't count either: they have no components, locations
      or digital elements, which only documents give, so they must not stop the reading.
    """
    if category == "Organizations":
        return lambda results: len(merge_organizations.merge_organizations(results)[0])
    if category == "Projects":
        return lambda results: len(merge_projects.merge_projects(
            [r for r in results if r.get("document_kind") != project_registries.REGISTRY_KIND])[0])
    return lambda results: len(merge_digital.merge_digital(results)[0])


def _sources_to_read(workspace: Workspace, category: str, limit: int) -> list[dict]:
    """The triaged rows step 2 will read this run: marked read, not yet extracted, best first."""
    rows = read_document.read_csv_sources(workspace.source_list(category))
    done = {r["source_url"] for r in read_document.load_results(workspace.extractions_file(category))
            if "error" not in r}
    return [r for r in rows if r["url"].strip() not in done][:limit]


CITED_PDF_LIMIT = 60  # most PDFs one web run keeps copies of


def cited_pdfs(workspace: Workspace, categories: list[str]) -> list[str]:
    """PDF links cited as evidence by the rows web research kept (verified or requiring
    verification), once each. A link counts as a PDF if its saved text says so, or by its name."""
    urls: list[str] = []
    for category in categories:
        for result in read_document.load_results(workspace.extractions_file(category)):
            if result.get("status") not in ("verified", "requires_verification"):
                continue
            for entry in result.get(EXTRACTORS[category].items_key, []):
                for item in entry.get("evidence", []):
                    url = (item.get("source_url") or "").strip()
                    if url and url not in urls:
                        urls.append(url)
    kinds = {url: read_document.cached_kind(workspace, url) for url in urls}
    return [u for u in urls if kinds[u] == "pdf" or (kinds[u] is None and u.lower().split("?")[0].endswith(".pdf"))]


def downloads_record(workspace: Workspace) -> Path:
    """The session's record of the PDF copies web research kept: {url: local_path}."""
    return workspace.root / "downloads.json"


def _download_cited_pdfs(workspace: Workspace, categories: list[str], country: str, reporter: Reporter) -> None:
    urls = cited_pdfs(workspace, categories)
    if not urls:
        reporter.log("No PDFs among the sources the kept rows cite")
        return
    if len(urls) > CITED_PDF_LIMIT:
        reporter.log(f"{len(urls)} PDFs cited; keeping copies of the first {CITED_PDF_LIMIT}")
    rows = [{"url": u, "is_pdf": True} for u in urls[:CITED_PDF_LIMIT]]
    source_discovery.download_pdfs(rows, str(workspace.downloads_dir), country, max_downloads=CITED_PDF_LIMIT)
    record_path = downloads_record(workspace)
    record = json.loads(record_path.read_text(encoding="utf-8")) if record_path.exists() else {}
    for row in rows:
        if row.get("local_path"):
            reporter.add("pdfs_downloaded")
            reporter.file(row["local_path"])
            record[row["url"]] = row["local_path"]
        elif row.get("discovery_status") == "Download failed":
            reporter.failure(row["url"], f"download failed: {row.get('retrieval_error')}")
    record_path.parent.mkdir(parents=True, exist_ok=True)
    record_path.write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")


def _save_local_paths(workspace: Workspace, category: str, rows: list[dict]) -> None:
    """Write download results (local_path, status) back into the triaged list."""
    path = workspace.triaged_csv(category)
    if not path.exists():
        return
    with path.open(newline="", encoding="utf-8-sig") as file:
        reader = csv.DictReader(file)
        all_rows, fieldnames = list(reader), reader.fieldnames or []
    updates = {r["url"]: r for r in rows}
    for row in all_rows:
        if row["url"] in updates:
            for key in ("local_path", "discovery_status", "retrieval_error", "content_type"):
                row[key] = updates[row["url"]].get(key, row.get(key, ""))
    source_triage.save(all_rows, fieldnames, path)


def run_research(params: ResearchParams, workspace: Workspace,
                 reporter: Optional[Reporter] = None) -> dict:
    """Run every step for params in workspace. Failures of single documents or categories
    are recorded and the run carries on; returns a summary for the job record."""
    reporter = reporter or Reporter()
    with use_reporter(reporter):  # Gemini token usage in this thread is counted on reporter
        summary = _run(params, workspace, reporter)
    summary["counters"] = dict(reporter.counters)
    summary["failures"] = list(reporter.failures)
    return summary


def _web(params: ResearchParams, category: str) -> bool:
    """True when categories are researched on the web (step 1.9), not by reading documents."""
    return params.method == "web"


# Web research per sheet: (step key, run function). Order matters: Digital uses what the
# Organizations and Projects steps found.
WEB_STEPS = {
    "Organizations": ("web_organizations", lambda ws, p, terms, rep: research_organizations.research_organizations(
        ws, p.sector, p.seed_orgs, max_candidates=p.max_web_candidates, extra_terms=terms, reporter=rep,
        refresh_candidates=p.refresh_candidates)),
    "Projects": ("web_projects", lambda ws, p, terms, rep: research_projects.research_projects(
        ws, p.sector, max_candidates=p.max_web_candidates, extra_terms=terms, reporter=rep,
        refresh_candidates=p.refresh_candidates)),
    "Digital": ("web_digital", lambda ws, p, terms, rep: research_digital.research_digital(
        ws, p.sector, max_candidates=p.max_web_candidates, extra_terms=terms, reporter=rep,
        refresh_candidates=p.refresh_candidates)),
}


def _local_terms(profile: dict) -> list[str]:
    """Sector words in the country's own languages (from the profile), so page selection
    also keeps relevant pages of documents not written in English."""
    return [t["term"] for t in profile.get("local_sector_terms") or [] if t.get("term")]


def _run(params: ResearchParams, workspace: Workspace, reporter: Reporter) -> dict:
    summary: dict = {"params": asdict(params), "workspace": str(workspace.root), "categories": {}}
    cats = params.categories
    for category in cats:
        summary["categories"][category] = {}

    # 0. Profile: shared by all sessions of the country, built once.
    reporter.step("profile", LABELS["profile"])
    profile: dict = {}
    try:
        path, profile, built = country_profile.ensure_profile(params.country, params.sector,
                                                              params.refresh_profile)
        reporter.log(f"{'Built' if built else 'Using saved'} profile {relative_to_country(params.country, path)}")
    except Exception as error:  # discovery still works with generic queries
        reporter.failure("country profile", f"{type(error).__name__}: {error}")

    # 1. Discover.
    reporter.step("discover", LABELS["discover"])
    # Web research finds most candidates with its own search questions and reads their pages,
    # so discovery only needs a quick first list there (fewer SerpAPI searches).
    discovery_mode = "quick" if params.method == "web" and params.mode == "standard" else params.mode
    for category in cats:
        if reporter.cancelled():
            return summary
        if params.skip_discovery and workspace.sources_csv(category).exists():
            reporter.log(f"{category}: reusing the existing source list")
            continue
        try:
            rows = source_discovery.discover_sources(
                workspace, params.sector, category, discovery_mode,
                seed_orgs=params.seed_orgs if category == "Organizations" else None,
                extra_queries=params.extra_queries, use_cache=params.use_search_cache)
        except Exception as error:
            reporter.failure(f"{category} discovery", f"{type(error).__name__}: {error}")
            continue
        reporter.add("sources_discovered", len(rows))
        summary["categories"][category]["sources"] = len(rows)
        reporter.log(f"{category}: {len(rows)} sources in the list")

    # 1.5 Triage. Organizations by web research don't need it: every search result's
    # title and snippet is scanned for names, and each name gets its own search.
    reporter.step("triage", LABELS["triage"])
    for category in cats:
        if reporter.cancelled():
            return summary
        if not workspace.sources_csv(category).exists() or _web(params, category):
            continue
        try:
            ranked, calls = source_triage.triage_sources(
                workspace, category, params.sector, params.min_score, model=params.triage_model,
                focus=params.instructions, log=reporter.log)
        except Exception as error:
            reporter.failure(f"{category} triage", f"{type(error).__name__}: {error}")
            continue
        reporter.add("llm_calls", calls)
        marked = sum(1 for r in ranked if r["read"] == "yes")
        reporter.add("sources_to_read", marked)
        summary["categories"][category]["marked_to_read"] = marked

    # 1.8 Registries (Projects only): structured project records from donors' official APIs.
    # They go into the Projects extraction file, so they count toward the target and fewer
    # documents need reading; documents still add details registries don't have.
    # TODO (deferred idea): run this right after the profile instead, so registry project
    # names/IDs become discovery queries and triage can skip donor pages that only repeat
    # registry data. Revisit once the evaluation baseline shows where time and tokens go.
    if "Projects" in cats and params.use_registries:
        reporter.step("registries", LABELS["registries"])
        try:
            counts = project_registries.fetch_registry_projects(
                workspace, params.sector, _local_terms(profile), log=reporter.log,
                since_year=research_projects.cutoff_year(params.recent_years))
            summary["categories"]["Projects"]["registries"] = counts
            reporter.add("registry_projects", sum(n for n in counts.values() if isinstance(n, int)))
        except Exception as error:  # registries are a bonus; never stop the run
            reporter.failure("project registries", f"{type(error).__name__}: {error}")

    # 1.9 Web research (replaces reading documents), one sheet after another.
    for category in (cats if params.method == "web" else []):
        if reporter.cancelled():
            return summary
        key, run = WEB_STEPS[category]
        reporter.step(key, LABELS[key])
        try:
            counts = run(workspace, params, _local_terms(profile), reporter)
            summary["categories"][category].update(counts)
            reporter.add("entities_extracted", counts["verified"] + counts["requires_verification"])
        except Exception as error:
            reporter.failure(f"{category} web research", f"{type(error).__name__}: {error}")

    # Download: only PDFs among the sources step 2 will actually read this run, and for web
    # research the PDFs the kept rows cite.
    if reporter.cancelled():
        return summary
    reporter.step("download", LABELS["download"])
    if not params.download_pdfs:
        reporter.log("Not downloading (PDFs are read in memory; turn on Download PDFs to keep copies)")
    else:
        web_cats = [c for c in cats if _web(params, c)]
        if web_cats:
            _download_cited_pdfs(workspace, web_cats, params.country, reporter)
        for category in cats:
            if not workspace.source_list(category).exists() or _web(params, category):
                continue
            rows = _sources_to_read(workspace, category, params.max_sources)
            before = {r["url"]: r.get("local_path") for r in rows}
            source_discovery.download_pdfs(rows, str(workspace.downloads_dir), params.country,
                                           max_downloads=params.max_sources)
            for row in rows:
                if row.get("local_path") and not before[row["url"]]:
                    reporter.add("pdfs_downloaded")
                    reporter.file(row["local_path"])
                elif row.get("discovery_status") == "Download failed":
                    reporter.failure(row["url"], f"download failed: {row.get('retrieval_error')}")
            _save_local_paths(workspace, category, rows)

    # 2. Extract: all categories together, best sources first, each stopping at its target.
    # A document in several categories' lists is read once for all of them (one model call
    # per chunk), and documents of different categories are read in parallel.
    reporter.step("extract", LABELS["extract"])
    if reporter.cancelled():
        return summary
    runs, counters, targets = [], {}, {}
    for category in cats:
        if _web(params, category):
            continue  # done in step 1.9
        if not workspace.source_list(category).exists():
            reporter.log(f"{category}: no source list; skipping")
            continue
        try:
            rows = read_document.read_csv_sources(workspace.source_list(category))
        except Exception as error:
            reporter.failure(f"{category} extraction", f"{type(error).__name__}: {error}")
            continue
        count = counters[category] = entity_counter(category)
        target = targets[category] = params.targets.get(category, params.target_entries)
        runs.append(read_document.CategoryRun(
            EXTRACTORS[category], rows, workspace.extractions_file(category), limit=params.max_sources,
            stop_when=lambda results, count=count, target=target: count(results) >= target,
            progress=count, stale_after=params.stale_after))
    all_results: dict = {}
    if runs:
        try:
            all_results = read_document.run_extractions(
                runs, workspace, sector=params.sector, model=params.model, workers=params.workers,
                extra_terms=_local_terms(profile), reporter=reporter)
        except Exception as error:
            reporter.failure("extraction", f"{type(error).__name__}: {error}")
    for category, results in all_results.items():
        found, target = counters[category](results), targets[category]
        summary["categories"][category].update(entities=found, target=target,
                                               target_reached=found >= target)
        reporter.add("entities_extracted", found)
        registry = summary["categories"][category].get("registries")
        extra = (f" (+ {sum(n for n in registry.values() if isinstance(n, int))} from project registries)"
                 if registry else "")
        reporter.log(f"{category}: {found} entities found in documents{extra} (target {target})"
                     + ("" if found >= target else " — target not reached; expand research to find more"))

    # Verification happens inside step 2 (every quote is checked against the document text
    # as soon as it is extracted); this step reports the outcome per category.
    reporter.step("verify", LABELS["verify"])
    for category in cats:
        results = read_document.load_results(workspace.extractions_file(category))
        ok = [r for r in results if "error" not in r]
        key = EXTRACTORS[category].items_key
        quotes = sum(len(e.get("evidence", [])) for r in ok for e in r[key])
        missing = sum(r.get("unmatched_evidence_count", 0) for r in ok)
        off_topic = sum(1 for r in ok for e in r[key] for item in e.get("evidence", [])
                        if item.get("mentions_entity") is False)
        summary["categories"][category].update(documents_read=len(ok),
                                               documents_failed=len(results) - len(ok),
                                               quotes=quotes, quotes_not_found=missing,
                                               quotes_not_naming_entity=off_topic)
        reporter.log(f"{category}: {quotes} quotes checked, {missing} not found in their source, "
                     f"{off_topic} found but not naming the entity (flagged for review)")

    # 3. Merge.
    reporter.step("merge", LABELS["merge"])
    merges = {"Organizations": merge_organizations.run_merge, "Projects": merge_projects.run_merge,
              "Digital": research_digital.run_merge if params.method == "web" else merge_digital.run_merge}
    for category in cats:
        try:
            records, left_out = merges[category](workspace, include_indirect=params.include_indirect)
        except Exception as error:
            reporter.failure(f"{category} merge", f"{type(error).__name__}: {error}")
            continue
        summary["categories"][category].update(rows=len(records), left_out_indirect=len(left_out))
        reporter.log(f"{category}: {len(records)} rows ({len(left_out)} indirectly related left out)")

    # 4. Export.
    if not params.export:
        return summary
    reporter.step("export", LABELS["export"])
    try:
        output, counts = export_sheets.export_workbook(workspace)
        summary["workbook"] = str(output)
        reporter.file(str(output))
        reporter.log(f"Saved {output.name}: {counts['rows']}")
    except Exception as error:
        reporter.failure("export", f"{type(error).__name__}: {error}")
    return summary


def main() -> None:
    load_env()
    p = argparse.ArgumentParser(description="Run the research pipeline end to end.")
    p.add_argument("--country", required=True)
    p.add_argument("--sector", default="Livestock")
    p.add_argument("--categories", default="Organizations", help="comma-separated, e.g. Organizations,Projects")
    p.add_argument("--target", type=int, default=10, help="stop reading once this many entities are found (per category)")
    p.add_argument("--max-sources", type=int, default=25, help="most new sources read per category")
    p.add_argument("--mode", default="standard", choices=list(source_discovery.MODES))
    p.add_argument("--download-pdfs", action="store_true")
    p.add_argument("--seed-orgs", default="", help="comma-separated organization names")
    p.add_argument("--instructions", default="", help="focus for this run, e.g. 'government agencies'")
    p.add_argument("--workers", type=int, default=3)
    p.add_argument("--triage-model", help="model for triage (default: GEMINI_MODEL)")
    p.add_argument("--skip-discovery", action="store_true", help="reuse the existing source lists")
    p.add_argument("--method", default="web", choices=["web", "documents"],
                   help="web: find candidates and verify each on its pages (default); documents: read documents")
    p.add_argument("--session", help="session workspace id (default: the country folder itself)")
    p.add_argument("--refresh-candidates", action="store_true",
                   help="web research: ask the search questions again instead of reusing the country's candidate list")
    args = p.parse_args()

    params = ResearchParams(
        country=args.country, sector=args.sector,
        categories=[c for c in args.categories.split(",") if c.strip()],
        target_entries=args.target, max_sources=args.max_sources, mode=args.mode,
        download_pdfs=args.download_pdfs,
        seed_orgs=[o.strip() for o in args.seed_orgs.split(",") if o.strip()],
        instructions=args.instructions, workers=args.workers, triage_model=args.triage_model,
        skip_discovery=args.skip_discovery, method=args.method,
        refresh_candidates=args.refresh_candidates)
    workspace = (Workspace.for_session(args.country, args.session) if args.session
                 else Workspace.for_country(args.country))
    summary = run_research(params, workspace)
    print(json.dumps({k: summary[k] for k in ("categories", "counters", "failures", "workbook")
                      if k in summary}, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
