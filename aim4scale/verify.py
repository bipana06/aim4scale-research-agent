"""Verify step: merge duplicates, check quotes, and flag agreement and conflicts between sources."""

import re
from collections import defaultdict
from dataclasses import dataclass
from difflib import SequenceMatcher

from sqlalchemy import select
from sqlalchemy.orm import Session

from aim4scale import documents
from aim4scale.db import Claim, Entity
from aim4scale.schemas import CONFLICT_FIELDS

NAME_MATCH_THRESHOLD = 0.9


@dataclass
class VerificationReport:
    verified: int = 0
    corroborated: int = 0
    unverified: int = 0
    conflicts: int = 0
    merged_entities: int = 0


def normalize(text: str) -> str:
    return re.sub(r"[^\w]", "", text.lower())


def entity_key(name: str, external_id: str | None) -> str:
    return normalize(external_id) if external_id else normalize(name)


def _same_entity(a: Entity, b: Entity) -> bool:
    if a.external_id and b.external_id:
        return normalize(a.external_id) == normalize(b.external_id)
    return SequenceMatcher(None, normalize(a.name), normalize(b.name)).ratio() >= NAME_MATCH_THRESHOLD


def merge_duplicates(session: Session, run_id: int) -> int:
    """Fold entities that are the same thing under different names, keeping any donor ID."""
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


def check_quotes(session: Session, claims: list[Claim]) -> None:
    for claim in claims:
        if not documents.has_content(claim.document):
            continue  # File expired: keep the earlier result.
        found_page = documents.find_quote(claim.document, claim.quote, claim.page)
        claim.verification = "verified" if found_page else "unverified"
        if found_page:
            claim.page = found_page
    session.commit()


def cross_check(session: Session, claims: list[Claim]) -> None:
    """Mark values two documents agree on, and scalar fields where documents disagree."""
    by_field = defaultdict(list)
    for claim in claims:
        claim.conflict = False
        if claim.verification != "unverified":
            by_field[(claim.entity_id, claim.field)].append(claim)

    for (_, field), group in by_field.items():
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


def verify(session: Session, run_id: int) -> VerificationReport:
    report = VerificationReport(merged_entities=merge_duplicates(session, run_id))
    claims = session.scalars(select(Claim).join(Entity).where(Entity.run_id == run_id)).all()
    check_quotes(session, claims)
    cross_check(session, claims)
    report.verified = sum(c.verification == "verified" for c in claims)
    report.corroborated = sum(c.verification == "corroborated" for c in claims)
    report.unverified = sum(c.verification == "unverified" for c in claims)
    report.conflicts = len({(c.entity_id, c.field) for c in claims if c.conflict})
    return report
