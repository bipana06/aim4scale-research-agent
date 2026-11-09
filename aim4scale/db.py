"""Research database: the source of truth. Excel sheets are generated from it."""

from datetime import datetime, timezone

from sqlalchemy import ForeignKey, JSON, String, Text, UniqueConstraint, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship

from aim4scale import config

SHEETS = ("organization", "project")
# discovered -> fetched -> extracted; failed/excluded are terminal until a retry.
DOCUMENT_STATUSES = ("discovered", "fetched", "extracted", "failed", "excluded")
# not_checked: extraction only. verified: quote found in the document.
# corroborated: verified by two or more documents. unverified: quote not found.
VERIFICATION_STATUSES = ("not_checked", "verified", "corroborated", "unverified")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Run(Base):
    """One country assessment. Steps can be re-run against the same run."""

    __tablename__ = "runs"
    __table_args__ = (UniqueConstraint("country", "package"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    country: Mapped[str] = mapped_column(String(100))
    package: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    summary: Mapped[list | None] = mapped_column(JSON)


class Document(Base):
    """A source. The link is permanent; the downloaded file expires after the retention period."""

    __tablename__ = "documents"
    __table_args__ = (UniqueConstraint("run_id", "url"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"))
    url: Mapped[str] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)
    found_via: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(20), default="discovered")
    error: Mapped[str | None] = mapped_column(Text)
    content_type: Mapped[str | None] = mapped_column(String(100))
    sha256: Mapped[str | None] = mapped_column(String(64))
    local_path: Mapped[str | None] = mapped_column(Text)
    page_count: Mapped[int | None]
    fetched_at: Mapped[datetime | None]


class Entity(Base):
    """A row in a research sheet: one organization or one project."""

    __tablename__ = "entities"
    __table_args__ = (UniqueConstraint("run_id", "sheet", "key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"))
    sheet: Mapped[str] = mapped_column(String(20))
    name: Mapped[str] = mapped_column(Text)
    # Normalized donor ID when known, else normalized name. Used to merge duplicates.
    key: Mapped[str] = mapped_column(String(300))
    external_id: Mapped[str | None] = mapped_column(String(100))

    claims: Mapped[list["Claim"]] = relationship(back_populates="entity")


class Claim(Base):
    """One extracted fact about an entity, tied to the passage that supports it."""

    __tablename__ = "claims"

    id: Mapped[int] = mapped_column(primary_key=True)
    entity_id: Mapped[int] = mapped_column(ForeignKey("entities.id"))
    field: Mapped[str] = mapped_column(String(100))
    value: Mapped[str] = mapped_column(Text)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id"))
    page: Mapped[int | None]
    quote: Mapped[str] = mapped_column(Text)
    verification: Mapped[str] = mapped_column(String(20), default="not_checked")
    conflict: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    entity: Mapped[Entity] = relationship(back_populates="claims")
    document: Mapped[Document] = relationship()


def get_engine(url: str | None = None):
    url = url or config.DATABASE_URL
    if url.startswith("sqlite:///"):
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    return create_engine(url)


def init_db(url: str | None = None):
    engine = get_engine(url)
    Base.metadata.create_all(engine)
    return engine


def session(engine) -> Session:
    return Session(engine)
