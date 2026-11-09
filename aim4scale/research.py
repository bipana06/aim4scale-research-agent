"""The model-driven steps: search for sources, extract findings, and write the summary."""

from dataclasses import dataclass

import anthropic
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

TRIAGE_BATCH_SIZE = 150
SHEET_FIELDS = {"organization": ORGANIZATION_FIELDS, "project": PROJECT_FIELDS}


def get_run(session: Session, country: str, package: str) -> Run:
    run = session.scalar(select(Run).where(Run.country == country, Run.package == package))
    if run is None:
        run = Run(country=country, package=package)
        session.add(run)
        session.commit()
    return run


def search(session: Session, run: Run) -> int:
    """Search each starting source, then broadly. Returns the number of new links."""
    outline = load_taxonomy(run.package).outline()
    known = set(session.scalars(select(Document.url).where(Document.run_id == run.id)))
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
        session.commit()
    return added


def triage(session: Session, run: Run) -> tuple[int, int]:
    """Narrow discovered links to the relevant ones. Returns (kept, excluded)."""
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
                kept += 1
            else:
                doc.status = "excluded"
                doc.error = "Excluded by triage"
                excluded += 1
        session.commit()
    return kept, excluded


def _numbered_chunks(pages: list[str]) -> list[str]:
    size = config.MAX_PAGES_PER_EXTRACTION
    chunks = []
    for start in range(0, len(pages), size):
        numbered = [f"[Page {start + i + 1}]\n{text}" for i, text in enumerate(pages[start : start + size])]
        chunks.append("\n\n".join(numbered))
    return chunks


def is_valid(finding: Finding, taxonomy: Taxonomy) -> bool:
    if finding.field not in SHEET_FIELDS[finding.sheet]:
        return False
    if not finding.quote.strip() or not finding.value.strip():
        return False
    return finding.field != "activity_tag" or finding.value.strip() in taxonomy.activity_ids()


def _entity_for(session: Session, run: Run, finding: Finding) -> Entity:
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
        session.flush()
    return entity


def save_findings(session: Session, run: Run, doc: Document, findings: list[Finding]) -> int:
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
    """Extract one document. A failure is recorded on the document so the run can continue."""
    outline = load_taxonomy(run.package).outline()
    findings: list[Finding] = []
    try:
        for chunk in _numbered_chunks(documents.pages(doc)):
            prompt = prompts.extraction_prompt(run.country, outline, doc.title, doc.url, chunk)
            findings += llm.structured(prompts.SYSTEM, prompt, Extraction).findings
    except (llm.LLMError, anthropic.APIError, pydantic.ValidationError) as e:
        doc.status = "failed"
        doc.error = f"Extraction: {e}"[:500]
        session.commit()
        return 0
    saved = save_findings(session, run, doc, findings)
    doc.status = "extracted"
    session.commit()
    return saved


def extract(session: Session, run: Run) -> int:
    docs = session.scalars(
        select(Document).where(Document.run_id == run.id, Document.status == "fetched")
    ).all()
    return sum(extract_document(session, run, doc) for doc in docs)


def summarize(session: Session, run: Run) -> int:
    """Write the summary from checked findings only. Returns the number of themes."""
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
