"""The steps that use the model: search for sources, extract findings, write the summary.

    Step 1   search()     run search passes and store every new link as a Document
             triage()     ask the model which links are relevant; exclude the rest
    Step 3   extract()    pull findings (with quotes) from every fetched document
    Step 5a  summarize()  write the Summary sheet themes from checked findings

Steps 2 and 4 don't use the model; they are in documents.py and verify.py.
"""

import pydantic
from sqlalchemy import select
from sqlalchemy.orm import Session

from aim4scale import config, documents, llm, prompts
from aim4scale.db import Claim, Document, Entity, Run
from aim4scale.schemas import (
    ORGANIZATION_FIELDS,
    PROJECT_FIELDS,
    Extraction,
    Finding,
    SearchTriage,
    Summary,
)
from aim4scale.taxonomy import Taxonomy, load_taxonomy
from aim4scale.verify import entity_key

TRIAGE_BATCH_SIZE = 150  # Links reviewed per triage call
SHEET_FIELDS = {"organization": ORGANIZATION_FIELDS, "project": PROJECT_FIELDS}


# ─── Runs ────────────────────────────────────────────────────────────────────────────────


def get_run(session: Session, country: str, package: str) -> Run:
    """Find the run for this country and package, creating it the first time."""
    run = session.scalar(select(Run).where(Run.country == country, Run.package == package))
    if run is None:
        run = Run(country=country, package=package)
        session.add(run)
        session.commit()
    return run


# ─── Step 1: search and triage ───────────────────────────────────────────────────────────


def search(session: Session, run: Run) -> int:
    """Search each starting source's website, then the open web, and store new links.

    Links already in the run are skipped, so re-running only adds what's new.

    Returns:
        The number of new links stored (status "discovered").
    """
    outline = load_taxonomy(run.package).outline()
    known = set(session.scalars(select(Document.url).where(Document.run_id == run.id)))

    # One pass per starting source (restricted to its domain), then one broad pass.
    # Each pass is (label stored as found_via, domains or None, max searches).
    passes = [(name, [domain], config.SEARCHES_PER_SOURCE) for name, domain in config.STARTING_SOURCES.items()]
    passes.append(("broad search", None, config.SEARCHES_BROAD))

    added = 0
    for name, domains, max_uses in passes:
        source = None if domains is None else name
        prompt = prompts.search_prompt(run.country, outline, source)
        for result in llm.web_search(prompts.SYSTEM, prompt, domains, max_uses):
            if result["url"] in known:
                continue
            known.add(result["url"])
            session.add(Document(run_id=run.id, url=result["url"], title=result["title"], found_via=name))
            added += 1
        session.commit()  # Save after each pass so an interruption keeps earlier results
    return added


def triage(session: Session, run: Run) -> tuple[int, int]:
    """Narrow discovered links to the relevant ones, so step 2 doesn't download noise.

    Excluded links stay in the database with the reason, and can be brought back with
    `aim4scale include`.

    Returns:
        (kept, excluded) counts.
    """
    outline = load_taxonomy(run.package).outline()
    docs = session.scalars(
        select(Document).where(Document.run_id == run.id, Document.status == "discovered")
    ).all()
    kept = excluded = 0
    for start in range(0, len(docs), TRIAGE_BATCH_SIZE):
        batch = docs[start : start + TRIAGE_BATCH_SIZE]
        listing = [{"url": d.url, "title": d.title or ""} for d in batch]
        prompt = prompts.triage_prompt(run.country, outline, listing)
        keep = set(llm.structured(prompts.SYSTEM, prompt, SearchTriage).keep_urls)
        for doc in batch:
            if doc.url in keep:
                kept += 1  # Stays "discovered", ready for step 2
            else:
                doc.status = "excluded"
                doc.error = "Excluded by triage"
                excluded += 1
        session.commit()
    return kept, excluded


# ─── Step 3: extract ─────────────────────────────────────────────────────────────────────


def _numbered_chunks(pages: list[str]) -> list[str]:
    """Split a document into chunks of pages, each page labelled "[Page N]".

    The labels let the model cite page numbers; chunking keeps very long reports within
    one request.
    """
    size = config.MAX_PAGES_PER_EXTRACTION
    chunks = []
    for start in range(0, len(pages), size):
        numbered = [f"[Page {start + i + 1}]\n{text}" for i, text in enumerate(pages[start : start + size])]
        chunks.append("\n\n".join(numbered))
    return chunks


def is_valid(finding: Finding, taxonomy: Taxonomy) -> bool:
    """Reject findings the code can't use, before they reach the database.

    Drops: fields that aren't in the sheet, empty values or quotes, and activity tags that
    don't exist in the package.
    """
    if finding.field not in SHEET_FIELDS[finding.sheet]:
        return False
    if not finding.quote.strip() or not finding.value.strip():
        return False
    return finding.field != "activity_tag" or finding.value.strip() in taxonomy.activity_ids()


def _entity_for(session: Session, run: Run, finding: Finding) -> Entity:
    """The sheet row a finding belongs to, created if this is the first finding about it."""
    key = entity_key(finding.entity_name, finding.external_id)
    entity = session.scalar(
        select(Entity).where(Entity.run_id == run.id, Entity.sheet == finding.sheet, Entity.key == key)
    )
    if entity is None:
        entity = Entity(
            run_id=run.id,
            sheet=finding.sheet,
            name=finding.entity_name,
            key=key,
            external_id=finding.external_id,
        )
        session.add(entity)
        session.flush()  # Assigns entity.id so the claim below can point at it
    return entity


def save_findings(session: Session, run: Run, doc: Document, findings: list[Finding]) -> int:
    """Store valid findings from one document as claims. The caller commits.

    Returns:
        How many findings were saved (invalid ones are silently dropped).
    """
    taxonomy = load_taxonomy(run.package)
    saved = 0
    for finding in findings:
        if not is_valid(finding, taxonomy):
            continue
        session.add(
            Claim(
                entity_id=_entity_for(session, run, finding).id,
                field=finding.field,
                value=finding.value.strip(),
                document_id=doc.id,
                page=finding.page,
                quote=finding.quote,
            )
        )
        saved += 1
    return saved


def extract_document(session: Session, run: Run, doc: Document) -> int:
    """Extract findings from one document.

    All chunks must succeed before anything is saved, so a document is never half-extracted.
    A failure is recorded on the document (status "failed") so the run can continue.

    Returns:
        How many findings were saved.
    """
    outline = load_taxonomy(run.package).outline()
    findings: list[Finding] = []
    try:
        for chunk in _numbered_chunks(documents.pages(doc)):
            prompt = prompts.extraction_prompt(run.country, outline, doc.title, doc.url, chunk)
            findings += llm.structured(prompts.SYSTEM, prompt, Extraction).findings
    except (llm.LLMError, pydantic.ValidationError) as e:
        doc.status = "failed"
        doc.error = f"Extraction: {e}"[:500]
        session.commit()
        return 0
    saved = save_findings(session, run, doc, findings)
    doc.status = "extracted"  # Won't be extracted again on re-run
    session.commit()
    return saved


def extract(session: Session, run: Run) -> int:
    """Extract every fetched, not-yet-extracted document in the run.

    Returns:
        Total findings saved.
    """
    docs = session.scalars(
        select(Document).where(Document.run_id == run.id, Document.status == "fetched")
    ).all()
    return sum(extract_document(session, run, doc) for doc in docs)


# ─── Step 5a: summary ────────────────────────────────────────────────────────────────────


def summarize(session: Session, run: Run) -> int:
    """Write the Summary sheet themes, using only verified or corroborated findings.

    Run `aim4scale verify` first, or there will be nothing to summarize. The themes are
    stored on the run and written to Excel by `aim4scale sheets`.

    Returns:
        The number of themes written.
    """
    claims = session.scalars(
        select(Claim)
        .join(Entity)
        .where(Entity.run_id == run.id, Claim.verification.in_(("verified", "corroborated")))
    ).all()
    lines = "\n".join(f"{c.id} | {c.entity.name} | {c.field}: {c.value}" for c in claims)
    outline = load_taxonomy(run.package).outline()
    prompt = prompts.summary_prompt(run.country, outline, lines)
    summary = llm.structured(prompts.SYSTEM, prompt, Summary)
    run.summary = [theme.model_dump() for theme in summary.themes]
    session.commit()
    return len(summary.themes)
