"""Step 4 (verify): merge duplicates, check quotes, and flag agreement and conflicts.

Runs without the model, so it is free and repeatable. Order matters:

    1. merge_duplicates  fold rows that are the same organization or project
    2. check_quotes      is each finding's quote really in its document?
    3. cross_check       do several documents agree (corroborated) or disagree (conflict)?

What this cannot catch: a real quote that doesn't actually support the value. That needs a
model check, which is not built yet.
"""

import re
from collections import defaultdict
from dataclasses import dataclass
from difflib import SequenceMatcher

from sqlalchemy import select
from sqlalchemy.orm import Session

from aim4scale import documents
from aim4scale.db import Claim, Entity
from aim4scale.schemas import CONFLICT_FIELDS

# Two names at least this similar (0–1) are treated as the same entity when neither has a
# donor ID that would settle it. High on purpose: a wrong merge is worse than a duplicate row.
NAME_MATCH_THRESHOLD = 0.9


@dataclass
class VerificationReport:
    """Counts printed by `aim4scale verify`."""

    verified: int = 0
    corroborated: int = 0
    unverified: int = 0
    conflicts: int = 0  # Number of (row, field) pairs where sources disagree
    merged_entities: int = 0


# ─── Matching entities ───────────────────────────────────────────────────────────────────


def normalize(text: str) -> str:
    """Lowercase and drop everything but letters and digits, for comparisons."""
    return re.sub(r"[^\w]", "", text.lower())


def entity_key(name: str, external_id: str | None) -> str:
    """The key that decides which sheet row a finding belongs to.

    The donor ID wins when known, since project names vary between documents.
    """
    return normalize(external_id) if external_id else normalize(name)


def _same_entity(a: Entity, b: Entity) -> bool:
    """Decide whether two rows describe the same organization or project.

    Two different donor IDs always mean two different projects, however alike the names.
    """
    if a.external_id and b.external_id:
        return normalize(a.external_id) == normalize(b.external_id)
    return SequenceMatcher(None, normalize(a.name), normalize(b.name)).ratio() >= NAME_MATCH_THRESHOLD


# ─── 1. Merge duplicates ─────────────────────────────────────────────────────────────────


def merge_duplicates(session: Session, run_id: int) -> int:
    """Fold rows that are the same thing under slightly different names.

    Rows with a donor ID are visited first, so they are the ones kept and the merged row
    keeps its ID. The duplicate's findings move over; the duplicate row is deleted.

    Returns:
        How many rows were merged away.
    """
    entities = session.scalars(
        select(Entity).where(Entity.run_id == run_id).order_by(Entity.external_id.is_(None), Entity.id)
    ).all()
    merged = 0
    kept: list[Entity] = []
    for entity in entities:
        target = next((k for k in kept if k.sheet == entity.sheet and _same_entity(k, entity)), None)
        if target is None:
            kept.append(entity)
            continue
        for claim in list(entity.claims):
            claim.entity = target
        session.delete(entity)
        merged += 1
    session.commit()
    return merged


# ─── 2. Check quotes ─────────────────────────────────────────────────────────────────────


def check_quotes(session: Session, claims: list[Claim]) -> None:
    """Mark each finding verified or unverified by searching its document for the quote.

    Also corrects the page number when the quote turns up on a different page.
    """
    for claim in claims:
        if not documents.has_content(claim.document):
            continue  # File expired: keep the earlier result.
        found_page = documents.find_quote(claim.document, claim.quote, claim.page)
        claim.verification = "verified" if found_page else "unverified"
        if found_page:
            claim.page = found_page
    session.commit()


# ─── 3. Cross-check sources ──────────────────────────────────────────────────────────────


def cross_check(session: Session, claims: list[Claim]) -> None:
    """Compare findings for the same row and field across documents.

    - Same value from two or more documents -> those findings become "corroborated".
    - Different values for a CONFLICT_FIELDS field -> every finding for it gets conflict=True.
    Unverified findings are left out, so a made-up value can't cause a conflict.
    """
    # Group by (row, field)
    by_field = defaultdict(list)
    for claim in claims:
        claim.conflict = False  # Reset so re-running verify reflects current data
        if claim.verification != "unverified":
            by_field[(claim.entity_id, claim.field)].append(claim)

    for (_, field), group in by_field.items():
        # Within a (row, field), group findings by their value
        by_value = defaultdict(list)
        for claim in group:
            by_value[normalize(claim.value)].append(claim)
        for same_value in by_value.values():
            if len({c.document_id for c in same_value}) >= 2:
                for claim in same_value:
                    claim.verification = "corroborated"
        if field in CONFLICT_FIELDS and len(by_value) > 1:
            for claim in group:
                claim.conflict = True
    session.commit()


# ─── Entry point ─────────────────────────────────────────────────────────────────────────


def verify(session: Session, run_id: int) -> VerificationReport:
    """Run all three checks for a run and count the results. Safe to re-run."""
    report = VerificationReport(merged_entities=merge_duplicates(session, run_id))
    claims = session.scalars(select(Claim).join(Entity).where(Entity.run_id == run_id)).all()
    check_quotes(session, claims)
    cross_check(session, claims)
    report.verified = sum(c.verification == "verified" for c in claims)
    report.corroborated = sum(c.verification == "corroborated" for c in claims)
    report.unverified = sum(c.verification == "unverified" for c in claims)
    report.conflicts = len({(c.entity_id, c.field) for c in claims if c.conflict})
    return report
