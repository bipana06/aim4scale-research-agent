"""What the model must return at each step, and the fields each research sheet holds."""

from typing import Literal

from pydantic import BaseModel, Field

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

# Fields where two different verified values are a conflict. Other fields can legitimately
# hold several values or be worded differently across sources.
CONFLICT_FIELDS = {"status", "approved_date", "start_date", "end_date", "financing_usd"}
MULTI_VALUE_FIELDS = {"location", "funder", "implementer", "activity_tag"}


class SearchTriage(BaseModel):
    keep_urls: list[str] = Field(description="URLs worth reading, copied exactly from the list")


class Finding(BaseModel):
    sheet: Literal["organization", "project"]
    entity_name: str = Field(description="Full official name of the organization or project")
    external_id: str | None = Field(
        description="Donor project ID such as 'ADB 57307-001' or 'WB P181459' if stated, else null"
    )
    field: str
    value: str
    page: int | None = Field(description="Page number from the [Page N] marker holding the quote")
    quote: str = Field(description="Exact passage copied from the document that supports the value")


class Extraction(BaseModel):
    findings: list[Finding]


class SummaryTheme(BaseModel):
    theme: str
    evidence: str = Field(description="Synthesis of the findings for this theme")
    claim_ids: list[int] = Field(description="IDs of the findings this theme relies on")
    interpretation: str | None = Field(
        description="Analytical judgment that goes beyond the findings, kept apart from evidence"
    )


class Summary(BaseModel):
    themes: list[SummaryTheme]
