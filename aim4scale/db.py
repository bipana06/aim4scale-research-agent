"""Research database: the source of truth. Excel sheets are generated from it.

Tables and how they relate:

    Run ──< Document          one assessment (country + package) has many sources
     │
     └───< Entity ──< Claim   many sheet rows (organizations/projects), each with many findings
                        │
                        └──> Document   every finding points at the source it was quoted from

SQLite by default (a single file in data/). Written with SQLAlchemy, so pointing
AIM4SCALE_DATABASE_URL at Postgres works without code changes.
"""

from datetime import datetime, timezone

from sqlalchemy import ForeignKey, JSON, String, Text, UniqueConstraint, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship

from aim4scale import config

# ─── Allowed values ──────────────────────────────────────────────────────────────────────
# Kept here as documentation of the states each column can hold.

SHEETS = ("organization", "project")

# Document lifecycle: discovered -> fetched -> extracted.
# failed and excluded stop a document until it is retried (`read --retry`) or re-included.
DOCUMENT_STATUSES = ("discovered", "fetched", "extracted", "failed", "excluded")

# Claim checks, set by verify.py:
#   not_checked   extracted but verify hasn't run yet
#   verified      the quote was found in the stored document
#   corroborated  verified, and two or more documents give the same value
#   unverified    the quote was not found (possible model error); flagged in the sheets
VERIFICATION_STATUSES = ("not_checked", "verified", "corroborated", "unverified")


def utcnow() -> datetime:
    """Current time in UTC, used as the default for timestamp columns."""
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    """Parent class SQLAlchemy needs for all tables below."""


# ─── Tables ──────────────────────────────────────────────────────────────────────────────


class Run(Base):
    """One country assessment, e.g. Tajikistan × livestock.

    Every step works against the same run, so steps can be re-run without starting over.
    The summary themes written in step 5a are stored here as JSON.
    """

    __tablename__ = "runs"
    __table_args__ = (UniqueConstraint("country", "package"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    country: Mapped[str] = mapped_column(String(100))
    package: Mapped[str] = mapped_column(String(100))  # Taxonomy file name, e.g. "livestock"
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    summary: Mapped[list | None] = mapped_column(JSON)  # List of SummaryTheme dicts


class Document(Base):
    """A source: a web page, PDF or user-provided file.

    The row (and its link) is kept permanently. The downloaded file at local_path is deleted
    after the retention period, and local_path is then set to None.
    """

    __tablename__ = "documents"
    __table_args__ = (UniqueConstraint("run_id", "url"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"))
    url: Mapped[str] = mapped_column(Text)  # "file:<name>" for user-provided documents
    title: Mapped[str | None] = mapped_column(Text)
    found_via: Mapped[str] = mapped_column(String(100))  # Which search pass found it, or "user upload"
    status: Mapped[str] = mapped_column(String(20), default="discovered")  # See DOCUMENT_STATUSES
    error: Mapped[str | None] = mapped_column(Text)  # Why it failed or was excluded
    content_type: Mapped[str | None] = mapped_column(String(100))
    sha256: Mapped[str | None] = mapped_column(String(64))  # Fingerprint of the downloaded bytes
    local_path: Mapped[str | None] = mapped_column(Text)  # None until fetched, and after purge
    page_count: Mapped[int | None]
    fetched_at: Mapped[datetime | None]  # Also the "accessed" date in the Sources sheet


class Entity(Base):
    """One row in a research sheet: an organization or a project."""

    __tablename__ = "entities"
    __table_args__ = (UniqueConstraint("run_id", "sheet", "key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"))
    sheet: Mapped[str] = mapped_column(String(20))  # "organization" or "project"
    name: Mapped[str] = mapped_column(Text)
    # Normalized donor ID when known, else normalized name. Findings with the same key land
    # on the same row; verify.py merges near-duplicates the key misses.
    key: Mapped[str] = mapped_column(String(300))
    external_id: Mapped[str | None] = mapped_column(String(100))  # e.g. "ADB 57307-001"

    claims: Mapped[list["Claim"]] = relationship(back_populates="entity")


class Claim(Base):
    """One extracted fact about an entity, tied to the passage that supports it.

    Example: entity "AMAL project", field "financing_usd", value "39360000", quote
    "Total project cost USD 39.36 million", page 4 of a given document.
    A field can have several claims (from several documents, or several values such as funders).
    """

    __tablename__ = "claims"

    id: Mapped[int] = mapped_column(primary_key=True)
    entity_id: Mapped[int] = mapped_column(ForeignKey("entities.id"))
    field: Mapped[str] = mapped_column(String(100))  # A key from schemas.ORGANIZATION/PROJECT_FIELDS
    value: Mapped[str] = mapped_column(Text)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id"))
    page: Mapped[int | None]  # 1-based; corrected by verify if the quote is on another page
    quote: Mapped[str] = mapped_column(Text)  # Exact text from the document; kept after purge
    verification: Mapped[str] = mapped_column(String(20), default="not_checked")  # See VERIFICATION_STATUSES
    conflict: Mapped[bool] = mapped_column(default=False)  # Other verified sources give a different value
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    entity: Mapped[Entity] = relationship(back_populates="claims")
    document: Mapped[Document] = relationship()


# ─── Connection helpers ──────────────────────────────────────────────────────────────────


def get_engine(url: str | None = None):
    """Connect to the database, creating the data folder for SQLite if needed.

    Args:
        url: Database URL. Defaults to config.DATABASE_URL; tests pass a temporary one.
    """
    url = url or config.DATABASE_URL
    if url.startswith("sqlite:///"):
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    return create_engine(url)


def init_db(url: str | None = None):
    """Connect and create any missing tables. Safe to call on every run."""
    engine = get_engine(url)
    Base.metadata.create_all(engine)
    return engine


def session(engine) -> Session:
    """Open a session: the object every step uses to read and write rows."""
    return Session(engine)
