#!/usr/bin/env python3
"""Step 2 (digital): read sources and extract digital tools and systems with Gemini.

One record per digital tool: an app, an SMS or hotline service, a government information
system, a platform, sensors and so on. Same reading, page splitting, quote checking and
save-as-you-go as read_document.py (whose functions it reuses); only the schema and prompt
differ. Every evidence item names the field it supports.

    in:  data/countries/<Country>/sources/digital_triaged.csv if triage ran (rows marked
         read = no are skipped), else digital_sources.csv
    out: data/countries/<Country>/extractions/digital.json

Run from backend/ (or anywhere):
    python src/extract_digital.py --country Cambodia --limit 10
    python src/extract_digital.py https://example.org/some-page

Then: python src/merge_digital.py --country Cambodia
"""

import sys
from pathlib import Path
from typing import Literal, Optional

from google import genai

from pydantic import BaseModel, ConfigDict, Field

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # so `common` imports work
from common.llm import structured_config
from read_document import ExtractorSpec, _normalize, extract_source, extraction_cli  # shared step 2 engine

# ─── What Gemini must return ─────────────────────────────────────────────────────────────

ToolType = Literal[
    "Government information system",  # animal ID, disease surveillance, registries, databases
    "Mobile app",
    "SMS, voice or hotline advisory",
    "Web platform or marketplace",
    "Digital payments or finance",
    "Sensors or IoT",
    "Other",
]
ToolStatus = Literal["planned", "pilot", "operational", "discontinued"]

# The fields a quote can support; every evidence item names one.
ToolField = Literal[
    "name", "tool_type", "description", "users", "operator", "funders", "linked_projects",
    "status", "launch_date", "scale", "locations", "website",
]

DATE_HINT = "As precise as the text gives: YYYY, YYYY-MM or YYYY-MM-DD."


class ToolEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field: ToolField = Field(description="The tool field this quote supports")
    claim: str
    source_url: str = ""
    page: Optional[int] = None
    supporting_text: str


class ToolExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(None, description='Name with acronym if given, e.g. "Livestock Information System (LIS)"')
    tool_type: Optional[ToolType] = None
    description: Optional[str] = Field(None, description="What it does, in one or two sentences")
    users: list[str] = Field(
        default_factory=list,
        description='Who uses it, e.g. "smallholder farmers", "village animal health workers", "GDAHP staff"')
    operator: Optional[str] = Field(None, description="Organization that runs or owns it")
    funders: list[str] = Field(default_factory=list, description="Funders and partners that support it")
    linked_projects: list[str] = Field(
        default_factory=list, description="Projects that build, fund or use it, with donor ID if given")
    status: Optional[ToolStatus] = Field(
        None, description="Only as the text states it: planned, pilot, operational or discontinued")
    status_as_of: Optional[str] = Field(
        None, description=f"Date the stated status refers to (usually the document's date). {DATE_HINT}")
    launch_date: Optional[str] = Field(None, description=f"When it was launched or started. {DATE_HINT}")
    scale: Optional[str] = Field(
        None, description='Reach as stated, e.g. "1,200 farmers in 3 provinces"; never estimate')
    locations: list[str] = Field(default_factory=list, description="Provinces, districts or regions in the country")
    website: Optional[str] = Field(None, description="Website or app-store link, only if the text gives one")
    relevance: Optional[Literal["direct", "indirect"]] = Field(
        None,
        description="direct: built for livestock, or livestock is a main use. "
                    "indirect: a general agriculture or rural tool where livestock is a minor part.",
    )
    evidence: list[ToolEvidence] = Field(default_factory=list)
    verification_status: Literal["needs_review"] = "needs_review"


class DocumentTools(BaseModel):
    """Everything extracted from one document: one entry per digital tool it describes."""

    model_config = ConfigDict(extra="forbid")

    tools: list[ToolExtraction] = Field(default_factory=list)


# ─── Asking Gemini ───────────────────────────────────────────────────────────────────────


def _extract_chunk(client: genai.Client, model: str, country: str, sector: str, source_url: str,
                   title: Optional[str], snippet: str, text: str) -> DocumentTools:
    """Ask Gemini for every digital tool used in the sector in one chunk of text."""
    s = sector.lower()
    prompt = f"""Extract every digital tool or system used for {s} in {country} described in the
source text below: mobile apps, SMS, voice or hotline advisory services, government information
systems and databases (animal identification and traceability, disease surveillance,
registries), web platforms and marketplaces, digital payments or finance, sensors and IoT.

Return one entry per tool. Include a tool only if the text describes it (what it does, who uses
it, who runs it, its status or reach); skip tools that are only named in passing. General
technologies ("mobile phones", "the internet", "social media") are not tools unless the text
describes a specific service built on them. A tool planned by a project counts, with status
"planned". If no tool qualifies, return an empty tools list.

Set relevance to "direct" for a tool built for {s} or where {s} is a main use, and "indirect"
for a general agriculture or rural tool where {s} is a minor part.

Only report information explicitly supported by the source text. Use null for unknown fields
and empty lists when nothing is supported.

Status, dates and scale:
- status only as the text states it (e.g. "piloted", "launched", "will develop", "no longer
  used"); never infer a status from dates. Set status_as_of to the date that status refers to,
  usually the document's own date.
- Dates as precise as the text gives them: YYYY, YYYY-MM or YYYY-MM-DD.
- scale is the reach as the text states it (users, farmers, animals, provinces), copied with its
  numbers; never estimate or add up figures.
- website only if the text gives the link; never guess one.

Evidence rules:
- For each populated field, include an evidence item naming that field, with the claim, the
  exact supporting passage copied word for word, and its page number when the text has a
  [Page N] label. For a webpage, use null for page.
- The passage must state the claim. A document title or heading alone does not support a
  claim about status, users, scale or operator.
- Each tool's evidence must be about that tool.
- The source URL is supplied by the program; do not invent it.
- The search-result snippet is only a hint and is not evidence.

Country: {country}
Sector: {sector}
Document title: {title or "(no title)"}
Source URL: {source_url}
Search-result snippet (context only): {snippet or "(none)"}

<document>
{text}
</document>
"""
    response = client.models.generate_content(
        model=model,
        contents=prompt,
        config=structured_config(DocumentTools),
    )
    if isinstance(response.parsed, DocumentTools):
        return response.parsed
    if isinstance(response.parsed, dict):
        return DocumentTools.model_validate(response.parsed)
    if response.text:
        return DocumentTools.model_validate_json(response.text)
    finish = response.candidates[0].finish_reason if response.candidates else "no candidates"
    raise ValueError(f"Gemini returned no structured extraction (finish reason: {finish}).")


# ─── Combining the chunks of one document ────────────────────────────────────────────────

SCALAR_FIELDS = ["name", "tool_type", "description", "operator", "status", "status_as_of",
                 "launch_date", "scale", "website"]
LIST_FIELDS = ["users", "funders", "linked_projects", "locations"]


def _merge_into(merged: ToolExtraction, extraction: ToolExtraction) -> None:
    """Fold one chunk's entry for a tool into the combined entry.

    Within one document, filled fields keep their first value; lists and evidence combine.
    (Disagreements between documents are handled by merge_digital.py.)
    """
    for field in SCALAR_FIELDS:
        if getattr(merged, field) is None and getattr(extraction, field) is not None:
            setattr(merged, field, getattr(extraction, field))
    for field in LIST_FIELDS:
        current = getattr(merged, field)
        for value in getattr(extraction, field):
            if value not in current:
                current.append(value)
    if extraction.relevance == "direct" or merged.relevance is None:
        merged.relevance = extraction.relevance or merged.relevance
    for item in extraction.evidence:
        if item not in merged.evidence:
            merged.evidence.append(item)


def _merge_chunks(extractions: list[DocumentTools]) -> list[ToolExtraction]:
    """One entry per tool for the whole document, keyed by name."""
    merged: dict[str, ToolExtraction] = {}
    for extraction in extractions:
        for tool in extraction.tools:
            key = _normalize(tool.name or "")
            if not key:
                continue  # unnamed: nothing to report
            if key not in merged:
                merged[key] = ToolExtraction()
            _merge_into(merged[key], tool)
    return list(merged.values())


def extract_digital(client: genai.Client, model: str, source_url: str, country: str,
                    sector: str = "Livestock", snippet: str = "", local_file: Optional[Path] = None) -> dict:
    """Read a source and extract every digital tool in it, with checked evidence.

    Returns:
        {"source_url", "document_title", "document_kind", "tools": [...],
         "unmatched_evidence_count"}. Each tool carries its own unmatched_evidence_count.
    """
    return extract_source(SPEC, client, model, source_url, country, sector, snippet, local_file)


SPEC = ExtractorSpec("Digital", "tools", DocumentTools, _extract_chunk, _merge_chunks,
                     name_fields=("name",), self_reference=True)


# ─── Command line ────────────────────────────────────────────────────────────────────────


def main() -> None:
    extraction_cli(SPEC, "Extract digital tools and evidence from PDFs or webpages.", "digital_single_source.json")


if __name__ == "__main__":
    main()
