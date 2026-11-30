#!/usr/bin/env python3
"""Step 2 (projects): read sources and extract livestock projects with Gemini.

Same reading, page splitting, quote checking and save-as-you-go as read_document.py (whose
functions it reuses); only the schema and prompt differ. Dates, status, financing and
activities are separate fields, each backed by its own quote, so they can be checked and
compared across sources.

    in:  data/countries/<Country>/sources/projects_triaged.csv if triage ran (rows marked
         read = no are skipped), else projects_sources.csv
    out: data/countries/<Country>/extractions/projects.json

Run from backend/ (or anywhere):
    python src/extract_projects.py --country Cambodia --limit 10
    python src/extract_projects.py https://example.org/project-document.pdf
    python src/extract_projects.py --country Cambodia --input-csv data/countries/Cambodia/sources/organizations_triaged.csv

Then: python src/merge_projects.py --country Cambodia
"""

import argparse
import csv
import sys
from pathlib import Path
from typing import Literal, Optional

import httpx
import pymupdf
from google import genai
from google.genai import errors, types
from pydantic import BaseModel, ConfigDict, Field, ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # so `common` imports work
from common.env import load_env
from common.paths import extractions_dir, resolve_local_path, show, sources_csv, triaged_csv
from read_document import (  # shared step 2 plumbing
    _check_evidence,
    _chunks,
    _make_client,
    _normalize,
    _save,
    read_csv_sources,
    read_document,
)

# ─── What Gemini must return ─────────────────────────────────────────────────────────────

ProjectStatus = Literal["pipeline", "approved", "implementing", "completed", "cancelled"]

# The fields a quote can support; every evidence item names one.
ProjectField = Literal[
    "project_name", "project_id", "category", "funders", "implementers", "status",
    "approval_date", "start_date", "end_date", "financing", "locations", "components",
    "digital_elements",
]

DATE_HINT = "As precise as the text gives: YYYY, YYYY-MM or YYYY-MM-DD."


class ProjectEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field: ProjectField = Field(description="The project field this quote supports")
    claim: str
    source_url: str = ""
    page: Optional[int] = None
    supporting_text: str


class ProjectExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_name: Optional[str] = None
    project_id: Optional[str] = Field(
        None,
        description='Donor project ID with the donor, as written, e.g. "World Bank P180535", '
                    '"ADB 57307-001", "IFAD 2000005039". Null if the text gives none.',
    )
    category: Optional[str] = Field(
        None, description='Short theme, e.g. "Livestock value chains; animal health"')
    funders: list[str] = Field(default_factory=list)
    implementers: list[str] = Field(
        default_factory=list, description="Executing and implementing agencies")
    status: Optional[ProjectStatus] = Field(
        None, description="Only as the text states it: pipeline, approved, implementing, completed or cancelled")
    status_as_of: Optional[str] = Field(
        None, description=f"Date the stated status refers to (usually the document's date). {DATE_HINT}")
    approval_date: Optional[str] = Field(None, description=DATE_HINT)
    start_date: Optional[str] = Field(None, description=DATE_HINT)
    end_date: Optional[str] = Field(None, description=f"Closing or end date. {DATE_HINT}")
    financing_amount: Optional[float] = Field(
        None, description="Total project financing as a plain number, e.g. 20000000 for US$20 million")
    currency: Optional[str] = Field(None, description='Currency as stated, e.g. "USD"')
    financing_note: Optional[str] = Field(
        None, description='What the amount covers, e.g. "GAFSP grant" or "IDA credit 15M + government 2M"')
    locations: list[str] = Field(default_factory=list, description="Provinces, districts or regions in the country")
    components: list[str] = Field(default_factory=list, description="Main components or activities")
    digital_elements: list[str] = Field(
        default_factory=list, description="Digital systems, platforms, apps or data tools the project builds or uses")
    relevance: Optional[Literal["direct", "indirect"]] = Field(
        None,
        description="direct: a livestock project, or livestock is a main component. "
                    "indirect: a broader project where livestock is a minor part.",
    )
    evidence: list[ProjectEvidence] = Field(default_factory=list)
    verification_status: Literal["needs_review"] = "needs_review"


class DocumentProjects(BaseModel):
    """Everything extracted from one document: one entry per project it describes."""

    model_config = ConfigDict(extra="forbid")

    projects: list[ProjectExtraction] = Field(default_factory=list)


# ─── Asking Gemini ───────────────────────────────────────────────────────────────────────


def _extract_chunk(client: genai.Client, model: str, country: str, sector: str, source_url: str,
                   title: Optional[str], snippet: str, text: str) -> DocumentProjects:
    """Ask Gemini for every sector project in one chunk of text."""
    s = sector.lower()
    prompt = f"""Extract every {s} project or program in {country} described in the source text below.
Return one entry per project. Include a project only if the text describes it (its purpose,
funding, dates, status or activities); skip projects that are only named in passing. A regional
or multi-country project counts if it covers {country}. If no project qualifies, return an
empty projects list.

Set relevance to "direct" for a {s} project or one where {s} is a main component, and
"indirect" for a broader project where {s} is a minor part.

Only report information explicitly supported by the source text. Use null for unknown fields
and empty lists when nothing is supported. Never invent a project ID.

Status, dates and financing:
- status only as the text states it (e.g. "approved", "under implementation", "closed"); never
  infer a status from dates. Set status_as_of to the date that status refers to, usually the
  document's own date.
- Dates as precise as the text gives them: YYYY, YYYY-MM or YYYY-MM-DD.
- financing_amount is the total project financing as a plain number (US$20 million ->
  20000000) with its currency as stated; do not convert currencies. Explain the parts in
  financing_note (e.g. "IDA credit 15M + government 2M"). For a regional project, say whether
  the amount is the regional total or {country}'s share.

Evidence rules:
- For each populated field, include an evidence item naming that field, with the claim, the
  exact supporting passage copied word for word, and its page number when the text has a
  [Page N] label. For a webpage, use null for page.
- Data-sheet and table entries are valid evidence (e.g. "Project ID P180535",
  "Closing Date 30-Jun-2030"); quote the label and the value together.
- The passage must state the claim. A document title or heading alone does not support a
  claim about dates, status, financing or activities.
- Each project's evidence must be about that project.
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
        config=types.GenerateContentConfig(response_mime_type="application/json", response_schema=DocumentProjects),
    )
    if isinstance(response.parsed, DocumentProjects):
        return response.parsed
    if isinstance(response.parsed, dict):
        return DocumentProjects.model_validate(response.parsed)
    if response.text:
        return DocumentProjects.model_validate_json(response.text)
    raise ValueError("Gemini returned no structured extraction.")


# ─── Combining the chunks of one document ────────────────────────────────────────────────

SCALAR_FIELDS = ["project_name", "project_id", "category", "status", "status_as_of", "approval_date",
                 "start_date", "end_date", "financing_amount", "currency", "financing_note"]
LIST_FIELDS = ["funders", "implementers", "locations", "components", "digital_elements"]


def _merge_into(merged: ProjectExtraction, extraction: ProjectExtraction) -> None:
    """Fold one chunk's entry for a project into the combined entry.

    Within one document, filled fields keep their first value; lists and evidence combine.
    (Disagreements between documents are handled by merge_projects.py.)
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


def _merge_chunks(extractions: list[DocumentProjects]) -> list[ProjectExtraction]:
    """One entry per project for the whole document, keyed by project ID, else by name."""
    merged: dict[str, ProjectExtraction] = {}
    for extraction in extractions:
        for project in extraction.projects:
            key = _normalize(project.project_id or "") or _normalize(project.project_name or "")
            if not key:
                continue  # neither an ID nor a name: nothing to report
            if key not in merged:
                merged[key] = ProjectExtraction()
            _merge_into(merged[key], project)
    return list(merged.values())


def extract_projects(client: genai.Client, model: str, source_url: str, country: str,
                     sector: str = "Livestock", snippet: str = "", local_file: Optional[Path] = None) -> dict:
    """Read a source and extract every sector project in it, with checked evidence.

    Returns:
        {"source_url", "document_title", "document_kind", "projects": [...],
         "unmatched_evidence_count"}. Each project carries its own unmatched_evidence_count.
    """
    document = read_document(source_url, local_file)
    chunks = _chunks(document["pages"])
    if not chunks:
        raise ValueError("No readable text was extracted from this source.")

    extractions = [
        _extract_chunk(client, model, country, sector, source_url, document["title"], snippet, text)
        for text in chunks
    ]
    projects = []
    for project in _merge_chunks(extractions):
        unmatched = _check_evidence(project, document["pages"], source_url)
        projects.append({**project.model_dump(), "unmatched_evidence_count": unmatched})

    return {
        "source_url": source_url,
        "document_title": document["title"],
        "document_kind": document["kind"],
        "projects": projects,
        "unmatched_evidence_count": sum(p["unmatched_evidence_count"] for p in projects),
    }


# ─── Command line ────────────────────────────────────────────────────────────────────────


def main() -> None:
    load_env()
    parser = argparse.ArgumentParser(description="Extract livestock projects and evidence from PDFs or webpages.")
    parser.add_argument("source", nargs="?", help="one PDF path or webpage URL; omit to process the Projects source list")
    parser.add_argument("--country", default="Cambodia", help="country folder to read and write (default: Cambodia)")
    parser.add_argument("--input-csv", type=Path,
                        help="source list (default: sources/projects_triaged.csv if it exists, else projects_sources.csv)")
    parser.add_argument("--out", type=Path, help="output JSON (default: extractions/projects.json)")
    parser.add_argument("--limit", type=int, help="maximum CSV rows to process")
    parser.add_argument("--sector", help="sector (default: the CSV's sector, else Livestock)")
    parser.add_argument("--model", help="Gemini model (default: GEMINI_MODEL in backend/.env)")
    args = parser.parse_args()

    if args.source and args.limit is not None:
        parser.error("--limit can only be used when processing the CSV.")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be greater than zero.")

    country = args.country
    if args.source:
        sources = [{"url": args.source, "country": country, "sector": args.sector or "Livestock",
                    "snippet": "", "local_file": None}]
        default_output = extractions_dir(country) / "projects_single_source.json"
    else:
        triaged = triaged_csv(country, "Projects")
        input_csv = args.input_csv or (triaged if triaged.exists() else sources_csv(country, "Projects"))
        try:
            rows = read_csv_sources(input_csv, args.limit)
        except (OSError, csv.Error, ValueError) as error:
            parser.error(str(error))
        sources = [
            {
                "url": row["url"].strip(),
                "country": row.get("country", "").strip() or country,
                "sector": args.sector or row.get("sector", "").strip() or "Livestock",
                "snippet": row.get("snippet", "").strip(),
                "local_file": resolve_local_path(country, row.get("local_path", "").strip()),
            }
            for row in rows
        ]
        if not sources:
            parser.error(f"No source URLs found in {show(input_csv)}.")
        print(f"Reading {len(sources)} source(s) from {show(input_csv)}", file=sys.stderr)
        default_output = extractions_dir(country) / "projects.json"

    try:
        client, configured_model = _make_client()
    except ValueError as error:
        parser.error(str(error))
    model = args.model or configured_model
    output = args.out or default_output

    results = []
    for index, source in enumerate(sources, start=1):
        where = f"{source['local_file'].name} (downloaded)" if source["local_file"] else source["url"]
        print(f"[{index}/{len(sources)}] Reading {where}", file=sys.stderr)
        try:
            result = extract_projects(client, model, source["url"], source["country"], source["sector"],
                                      source["snippet"], source["local_file"])
        except (httpx.HTTPError, OSError, ValueError, pymupdf.FileDataError, errors.APIError, ValidationError) as error:
            result = {"source_url": source["url"], "error": f"{type(error).__name__}: {error}"}
            print(f"  Failed: {result['error']}", file=sys.stderr)
        else:
            evidence = sum(len(p["evidence"]) for p in result["projects"])
            direct = sum(1 for p in result["projects"] if p["relevance"] == "direct")
            print(f"  Projects: {len(result['projects'])} ({direct} direct); evidence: {evidence}; "
                  f"quotes not found in the document: {result['unmatched_evidence_count']}", file=sys.stderr)
        results.append(result)
        _save(results, output, single=False)

    print(f"Saved {len(results)} result(s) to {show(output)}")


if __name__ == "__main__":
    main()
