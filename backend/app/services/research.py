"""Starting research jobs: a new session, or follow-up research in an existing one."""

from dataclasses import asdict, fields
from typing import Optional

import pipeline
from app.services import sessions
from app.services.jobs import JobManager
from common.paths import canonical_category
from read_document import load_results

_PARAM_FIELDS = {f.name for f in fields(pipeline.ResearchParams)}


def start_new(manager: JobManager, request) -> tuple[dict, Optional[dict]]:
    """Create a session from a NewResearch request and start its first job."""
    params = pipeline.ResearchParams(
        country=request.country.strip(), sector=request.sector.strip(), categories=request.categories,
        target_entries=request.target_entries, max_sources=request.max_sources,
        download_pdfs=request.download_pdfs, seed_orgs=[o.strip() for o in request.seed_orgs if o.strip()],
        instructions=request.instructions.strip(), mode=request.mode)
    session = sessions.create_session(params.country, params.sector, params.categories, asdict(params), request.title)
    if not request.start:
        return session, None
    summary = (f"New research: {params.country}, {params.sector}, {', '.join(params.categories)}; "
               f"target {params.target_entries} per category")
    if params.instructions:
        summary += f". Instructions: {params.instructions}"
    job = manager.start_research(session, params, name="Research", message=summary)
    return sessions.get_session(session["id"]), job


def found_so_far(session: dict, category: str) -> int:
    """Entities the pipeline has found in this session (the number its target is compared to)."""
    results = load_results(sessions.workspace(session).extractions_file(category))
    return pipeline.entity_counter(category)(results)


def follow_up(manager: JobManager, session: dict, *, categories: Optional[list[str]] = None,
              additional_entries: int = 10, instructions: str = "", extra_queries: Optional[list[str]] = None,
              seed_orgs: Optional[list[str]] = None, mode: Optional[str] = None, max_sources: Optional[int] = None,
              download_pdfs: Optional[bool] = None, message: Optional[str] = None) -> dict:
    """More research in an existing session, reusing everything it already has.

    The target for each category is what has been found so far plus additional_entries, so
    the job keeps reading until it finds that many more (or runs out of good sources).
    """
    stored = {k: v for k, v in session["params"].items() if k in _PARAM_FIELDS}
    params = pipeline.ResearchParams(**{**stored, "country": session["country"], "sector": session["sector"]})
    if categories:
        params.categories = [c for c in pipeline.ORDER if c in {canonical_category(x) for x in categories}]
    params.targets = {c: found_so_far(session, c) + additional_entries for c in params.categories}
    params.instructions = instructions.strip()
    params.extra_queries = [q.strip() for q in (extra_queries or []) if q.strip()]
    params.seed_orgs = [o.strip() for o in (seed_orgs or []) if o.strip()]
    params.skip_discovery = False
    for name, value in (("mode", mode), ("max_sources", max_sources), ("download_pdfs", download_pdfs)):
        if value is not None:
            setattr(params, name, value)
    merged_categories = list(dict.fromkeys(session["categories"] + params.categories))
    if merged_categories != session["categories"]:
        sessions.update_session(session["id"], categories=merged_categories)
    return manager.start_research(sessions.get_session(session["id"]), params, name="Follow-up research", message=message)


def from_message(manager: JobManager, session: dict, request) -> dict:
    """A chat instruction becomes a follow-up job: the message steers triage and, unless the
    request gives its own searches, is also searched for. (An LLM step that turns messages
    into targeted searches, verification and edits comes with the chat stage.)"""
    queries = request.extra_queries or [f"{session['country']} {session['sector']} {request.content.strip()}"]
    return follow_up(manager, session, categories=request.categories, additional_entries=request.additional_entries,
                     instructions=request.content, extra_queries=queries, message=request.content)
