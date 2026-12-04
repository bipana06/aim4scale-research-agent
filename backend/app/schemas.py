"""Request and response models for the API (they also generate the docs at /docs)."""

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

Mode = Literal["quick", "standard", "comprehensive"]


# ─── Requests ────────────────────────────────────────────────────────────────────────────


class NewResearch(BaseModel):
    """Start a research session (and, unless start is false, its first job)."""

    # Swagger pre-fills request bodies from this; keep it valid.
    model_config = ConfigDict(json_schema_extra={"examples": [{"country": "Cambodia", "sector": "Livestock", "categories": ["Organizations"], "target_entries": 10, "max_sources": 25, "download_pdfs": False, "seed_orgs": [], "instructions": "", "mode": "standard"}]})


    country: str = Field(min_length=1, examples=["Cambodia"])
    sector: str = Field("Livestock", min_length=1)
    categories: list[str] = Field(["Organizations"], min_length=1,
                                  description="Any of Organizations, Projects, Digital (or 'Digital Systems')")
    target_entries: int = Field(10, ge=1, le=500, description="Stop reading once this many entries are found, per category")
    max_sources: int = Field(25, ge=1, le=200, description="Most new documents read per category in one job (cost ceiling)")
    download_pdfs: bool = Field(False, description="Keep local copies of the PDFs that are read (expire after 15 days)")
    seed_orgs: list[str] = Field([], description="Known organizations to look up directly")
    instructions: str = Field("", description="Extra guidance; steers which sources are read")
    mode: Mode = Field("standard", description="Search breadth")
    title: Optional[str] = None
    start: bool = True


class FollowUp(BaseModel):
    """More research in an existing session. Earlier sources, extractions and edits are kept;
    only new sources are triaged and read, and existing entities are matched, not duplicated."""

    # Swagger pre-fills request bodies from this; keep it valid.
    model_config = ConfigDict(json_schema_extra={"examples": [{"additional_entries": 10, "instructions": "Focus on government agencies"}]})


    categories: Optional[list[str]] = Field(None, description="Default: the session's categories")
    additional_entries: int = Field(10, ge=1, le=500, description="How many more entries to look for")
    instructions: str = ""
    extra_queries: list[str] = Field([], description="Extra web searches to run first")
    seed_orgs: list[str] = []
    mode: Optional[Mode] = None
    max_sources: Optional[int] = Field(None, ge=1, le=200)
    download_pdfs: Optional[bool] = None


class NewMessage(BaseModel):
    """A chat message. The assistant answers from the sheets, or proposes a task (check named
    entities, find more) that runs only when confirmed. start_research=False saves a note."""

    # Swagger pre-fills request bodies from this; keep it valid.
    model_config = ConfigDict(json_schema_extra={"examples": [{"content": "Which projects end in 2025?"}]})

    content: str = Field(min_length=1, max_length=4000, examples=["Which projects end in 2025?"])
    start_research: bool = True


class SessionRename(BaseModel):
    title: str = Field(min_length=1, max_length=120)


class CellUpdate(BaseModel):

    # Swagger pre-fills request bodies from this; keep it valid.
    model_config = ConfigDict(json_schema_extra={"examples": [{"values": {"Phone Number": "+855 12 345 678"}}]})

    values: dict[str, Any] = Field(description="Column name -> new value", examples=[{"Phone Number": "+855 12 345 678"}])


class ColumnRef(BaseModel):

    # Swagger pre-fills request bodies from this; keep it valid.
    model_config = ConfigDict(json_schema_extra={"examples": [{"column": "Phone Number"}]})

    column: str


class EvidenceIn(BaseModel):
    source_url: str = Field(min_length=1)
    supporting_text: str = ""
    claim: str = ""
    page: Optional[int] = None
    field: str = ""


class NewRecord(BaseModel):

    # Swagger pre-fills request bodies from this; keep it valid.
    model_config = ConfigDict(json_schema_extra={"examples": [{"values": {"Organization": "Example Cooperative", "Type": "Association or cooperative"}, "evidence": [{"source_url": "https://example.org/report.pdf", "supporting_text": "Example Cooperative supplies feed to smallholders.", "page": 3}]}]})

    values: dict[str, Any] = Field(examples=[{"Organization": "Example Cooperative", "Type": "Association or cooperative"}])
    evidence: list[EvidenceIn] = []


class EvidenceAdd(BaseModel):

    # Swagger pre-fills request bodies from this; keep it valid.
    model_config = ConfigDict(json_schema_extra={"examples": [{"items": [{"source_url": "https://example.org/report.pdf", "supporting_text": "Quoted passage", "claim": "What it supports", "page": 3}]}]})

    items: list[EvidenceIn] = Field(min_length=1)


class LoginRequest(BaseModel):
    password: str = Field(max_length=200)


class CleanupRequest(BaseModel):

    # Swagger pre-fills request bodies from this; keep it valid.
    model_config = ConfigDict(json_schema_extra={"examples": [{"dry_run": True}]})

    days: Optional[int] = Field(None, ge=0, description="Default: DOCUMENT_RETENTION_DAYS (15)")
    dry_run: bool = False


# ─── Responses ───────────────────────────────────────────────────────────────────────────


class SessionOut(BaseModel):
    id: str
    title: str
    country: str
    sector: str
    categories: list[str]
    params: dict[str, Any]
    status: Literal["new", "running", "ready", "failed"]
    created_at: str
    updated_at: str
    record_count: Optional[int] = None
    last_job_status: Optional[str] = None


class StepOut(BaseModel):
    key: str
    label: str
    status: Literal["pending", "running", "completed", "failed", "cancelled", "skipped"]
    started_at: Optional[str] = None
    finished_at: Optional[str] = None


class JobOut(BaseModel):
    id: str
    session_id: str
    name: str
    status: Literal["pending", "running", "completed", "failed", "cancelled"]
    steps: list[StepOut]
    current_step: Optional[str] = None
    counters: dict[str, int] = Field(description="sources_discovered, sources_to_read, pdfs_downloaded, documents_processed, "
                                                 "documents_cached, documents_failed, entities_extracted, quotes_not_found, llm_calls")
    failures: list[dict[str, Any]] = Field(description="{step, item, error} for each failed document or step")
    files: list[str] = Field(description="Downloaded PDFs and the exported workbook")
    log: list[str]
    params: dict[str, Any]
    summary: Optional[dict[str, Any]] = None
    error: Optional[str] = None
    cancel_requested: bool
    created_at: str
    started_at: Optional[str] = None
    finished_at: Optional[str] = None


class MessageOut(BaseModel):
    id: int
    session_id: str
    role: Literal["user", "assistant", "system"]
    content: str
    job_id: Optional[str] = None
    data: Optional[dict[str, Any]] = Field(None, description="answer rows, a proposed task, or a task's results")
    created_at: str


class SessionDetail(BaseModel):
    session: SessionOut
    latest_job: Optional[JobOut] = None
    counts: dict[str, int] = Field(description="Rows per category (deleted rows excluded)")


class StartedJob(BaseModel):
    session: SessionOut
    job: Optional[JobOut] = None
    message: Optional[MessageOut] = None


class RowOut(BaseModel):
    id: str
    category: str
    origin: Literal["extracted", "manual"]
    values: dict[str, Any] = Field(description="Cells as displayed: extracted values with the user's edits applied")
    edited: dict[str, Any] = Field(description="Edited column -> the extracted value the edit replaced")
    evidence: list[dict[str, Any]]
    deleted: bool
    updated_at: str


class TableOut(BaseModel):
    category: str
    columns: list[str]
    read_only: list[str] = Field(description="Columns derived from evidence; add evidence instead of editing")
    rows: list[RowOut]


class EditOut(BaseModel):
    id: int
    record_id: str
    action: str
    column_name: Optional[str]
    old_value: Any = None
    new_value: Any = None
    created_at: str


class DocumentOut(BaseModel):
    url: str
    title: Optional[str] = ""
    categories: list[str]
    kind: Optional[str] = None
    status: str = Field(description="read | failed | not read")
    error: Optional[str] = None
    to_read: bool = True
    triage_score: Optional[str] = None
    triage_reason: Optional[str] = None
    domain_type: Optional[str] = None
    file: Optional[str] = Field(None, description="Downloaded copy, relative to the project folder")
    size_bytes: Optional[int] = None
    downloaded_at: Optional[str] = None
    expires_at: Optional[str] = None
    kept: bool = Field(False, description="A PDF copy this research kept; downloadable from /pdfs/{file name}")


class CleanupOut(BaseModel):
    retention_days: int
    dry_run: bool
    removed: list[str]
    kept: int
    freed_bytes: int


class OptionsOut(BaseModel):
    countries: list[str]
    sectors: list[str]
    categories: list[str]
    modes: list[str]
    defaults: dict[str, Any]
