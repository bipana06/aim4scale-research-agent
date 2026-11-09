"""The fields each research sheet holds, and the exact shapes the model must return.

Two kinds of definitions live here:

1. Field lists (ORGANIZATION_FIELDS, PROJECT_FIELDS). These are shown to the model in the
   extraction prompt, so each description doubles as an instruction. sheets.py maps them
   to Excel columns. To add a column, add a field here and a column in sheets.py.

2. Pydantic models (SearchTriage, Extraction, Summary). The model's reply is forced to match
   these, so the code always gets well-formed data back instead of free text.
"""

from typing import Literal

from pydantic import BaseModel, Field

# ─── Research sheet fields ───────────────────────────────────────────────────────────────
# field name -> description shown to the model

ORGANIZATION_FIELDS = {
    "type": "Government, NGO, UN agency, multilateral development bank, university, private, etc.",
    "focus_area": "What the organization does, as relevant to livestock in this country",
    "location": "Where in the country it works (one claim per location)",
    "contact_person": "Named contact, only if printed in the source",
    "contact_title": "That contact's title",
    "email": "Email address exactly as printed in the source; never inferred",
    "phone": "Phone number exactly as printed in the source",
    "website": "Official website",
}

PROJECT_FIELDS = {
    "category": "Short theme, e.g. 'One Health, laboratories and animal identification'",
    "description": "Objectives and what is being implemented",
    "status": "One of: pipeline, approved, implementing, closing, closed, unclear",
    "approved_date": "Approval date, ISO format as far as known (YYYY, YYYY-MM or YYYY-MM-DD)",
    "start_date": "Implementation start, ISO format as far as known",
    "end_date": "Implementation end or closing date, ISO format as far as known",
    "financing_usd": "Total financing in USD as a plain number; state any other currency in description",
    "funder": "One funding organization (one claim per funder)",
    "implementer": "One executing or implementing organization (one claim per organization)",
    "coverage": "Geographic coverage and beneficiaries",
    "progress": "Documented delivery so far, distinguishing plans from things actually running",
    "digital_relevance": "Digital systems, registries, platforms or advisory services involved",
    "activity_tag": "One package activity ID this project addresses (one claim per ID)",
}

# ─── Field behaviour in step 4 (verify) ──────────────────────────────────────────────────

# Fields with one true value: two different verified values from different sources are a
# conflict. Text fields like description are worded differently across sources, so they
# are never flagged.
CONFLICT_FIELDS = {"status", "approved_date", "start_date", "end_date", "financing_usd"}

# Fields that legitimately hold several values at once (e.g. a project with three funders).
MULTI_VALUE_FIELDS = {"location", "funder", "implementer", "activity_tag"}


# ─── Model reply shapes ──────────────────────────────────────────────────────────────────
# Field descriptions below are sent to the model as part of the schema.


class SearchTriage(BaseModel):
    """Step 1 triage reply: which search results are worth downloading."""

    keep_urls: list[str] = Field(description="URLs worth reading, copied exactly from the list")


class Finding(BaseModel):
    """Step 3: one fact pulled from a document, with the evidence for it."""

    sheet: Literal["organization", "project"]
    entity_name: str = Field(description="Full official name of the organization or project")
    external_id: str | None = Field(
        description="Donor project ID such as 'ADB 57307-001' or 'WB P181459' if stated, else null"
    )
    field: str  # Must be a key of ORGANIZATION_FIELDS or PROJECT_FIELDS; research.is_valid checks
    value: str
    page: int | None = Field(description="Page number from the [Page N] marker holding the quote")
    quote: str = Field(description="Exact passage copied from the document that supports the value")


class Extraction(BaseModel):
    """Step 3 reply: every finding in one document (or one chunk of a long document)."""

    findings: list[Finding]


class SummaryTheme(BaseModel):
    """Step 5a: one row of the Summary sheet."""

    theme: str
    evidence: str = Field(description="Synthesis of the findings for this theme")
    claim_ids: list[int] = Field(description="IDs of the findings this theme relies on")
    interpretation: str | None = Field(
        description="Analytical judgment that goes beyond the findings, kept apart from evidence"
    )


class Summary(BaseModel):
    """Step 5a reply: all summary themes."""

    themes: list[SummaryTheme]
