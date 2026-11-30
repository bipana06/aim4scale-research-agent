"""Read source documents and extract organization profiles with Gemini.

Reads step 1's source list for a country and writes what it finds to that country's folder:
    in:  data/countries/<Country>/sources/<category>_triaged.csv if triage ran (rows marked
         read = no are skipped), else <category>_sources.csv
    out: data/countries/<Country>/extractions/<category>_extractions.json
PDFs that step 1 already downloaded (local_path) are read from disk instead of fetched again.

Run from backend/ (or anywhere; paths don't depend on the current folder):
    python src/read_document.py --country Cambodia                # whole Organizations list
    python src/read_document.py --country Cambodia --limit 3      # first three rows
    python src/read_document.py https://example.org/a.pdf         # one document

Settings (Vertex AI project, key file, model) come from backend/.env; see common/env.py.
"""

import argparse
import csv
import json
import os
import re
import sys
from pathlib import Path
from typing import Literal, Optional, Union

import httpx
import pymupdf
from bs4 import BeautifulSoup
from google import genai
from google.genai import errors, types
from pydantic import BaseModel, ConfigDict, Field, ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # so `common` imports work
from common.env import gemini_location, gemini_model, load_env
from common.paths import extractions_dir, resolve_local_path, show, sources_csv, triaged_csv

USER_AGENT = "aim4scale-research-agent/0.1"
TIMEOUT_SECONDS = 60
REDIRECT_TIMEOUT_SECONDS = 15
MAX_CHARS_PER_CHUNK = 80_000
CHUNK_OVERLAP_CHARS = 500
NOISE_TAGS = ["script", "style", "noscript", "nav", "header", "footer", "aside", "form", "svg"]


# One fixed list so the sheet's type column groups cleanly. Gemini sees the descriptions
# on OrganizationExtraction.organization_type, not these comments.
OrganizationType = Literal[
    "Government",
    "Development bank",
    "Donor",
    "UN agency",
    "NGO",
    "Research institute",
    "Private company",
    "Association or cooperative",
    "Other",
]


class ContactDetails(BaseModel):
    """The organization's own contact channels (not an individual staff member's)."""

    model_config = ConfigDict(extra="forbid")

    email: Optional[str] = Field(None, description="One general organizational email, e.g. info@...; never a named person's")
    phone: Optional[str] = Field(None, description="One general organizational phone number")
    website: Optional[str] = Field(None, description="Plain URL of the organization's website")


class ContactPerson(BaseModel):
    """A named individual given as a contact for the organization in the source."""

    model_config = ConfigDict(extra="forbid")

    name: str
    title: Optional[str] = Field(None, description="Job title or role, e.g. Project Manager")
    email: Optional[str] = None
    phone: Optional[str] = None


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claim: str
    source_url: str = ""
    page: Optional[int] = None
    supporting_text: str


class OrganizationExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    organization_name: Optional[str] = None
    organization_type: Optional[OrganizationType] = Field(
        None,
        description=(
            "Government: ministries, departments, agencies. Development bank: World Bank, ADB and "
            "other multilateral lenders. Donor: bilateral donors, foundations, trust funds such as "
            "GAFSP. UN agency: FAO, IFAD, WFP, UNDP. NGO: non-profits. Research institute: "
            "universities and research centres. Private company: businesses and joint ventures. "
            "Association or cooperative: producer, industry and farmer organizations."
        ),
    )
    country_coverage: Optional[str] = None
    focus_area: Optional[str] = None
    relevance: Optional[Literal["direct", "indirect"]] = Field(
        None,
        description=(
            "direct: the source shows it doing sector work itself (funding, implementing, "
            "regulating, researching or running sector programs or businesses). "
            "indirect: only connected to the sector through something broader, e.g. a "
            "statistics office running a survey that includes the sector."
        ),
    )
    activities: list[str] = Field(default_factory=list)
    contact_details: ContactDetails = Field(default_factory=ContactDetails)
    contact_people: list[ContactPerson] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)
    verification_status: Literal["needs_review"] = "needs_review"


class DocumentExtraction(BaseModel):
    """Everything extracted from one document: one entry per organization it describes."""

    model_config = ConfigDict(extra="forbid")

    organizations: list[OrganizationExtraction] = Field(default_factory=list)


def read_pdf(data: bytes) -> tuple[Optional[str], list[dict[str, Union[int, str, None]]]]:
    """Return a PDF's title and extracted text, preserving 1-based page numbers."""
    with pymupdf.open(stream=data, filetype="pdf") as pdf:
        title = (pdf.metadata or {}).get("title") or None
        pages = [
            {"page": number, "text": page.get_text().strip()}
            for number, page in enumerate(pdf, start=1)
        ]
    return title, pages


def read_webpage(html: str) -> tuple[Optional[str], list[dict[str, Union[int, str, None]]]]:
    """Return a webpage's title and readable text as one page."""
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(strip=True) if soup.title else None
    for tag in soup(NOISE_TAGS):
        tag.decompose()
    body = soup.find("main") or soup.body or soup
    lines = (line.strip() for line in body.get_text("\n").splitlines())
    text = "\n".join(line for line in lines if line)
    return title, [{"page": None, "text": text}]


def read_document(source: str, local_file: Optional[Path] = None) -> dict:
    """Read a local PDF or a URL that resolves to a PDF or webpage.

    local_file: an already-downloaded copy of the URL's PDF; read instead of downloading.
    "source" stays the URL so evidence still links to the original.
    """
    if local_file is not None:
        title, pages = read_pdf(local_file.read_bytes())
        return {"source": source, "kind": "pdf", "title": title, "pages": pages}
    if source.startswith(("http://", "https://")):
        response = httpx.get(
            source,
            follow_redirects=True,
            timeout=TIMEOUT_SECONDS,
            headers={"User-Agent": USER_AGENT},
        )
        response.raise_for_status()
        content_type = response.headers.get("content-type", "").lower()
        is_pdf = "pdf" in content_type or response.content[:5] == b"%PDF-"
        if is_pdf:
            title, pages = read_pdf(response.content)
        else:
            title, pages = read_webpage(response.text)
    else:
        path = Path(source)
        if path.suffix.lower() != ".pdf":
            raise ValueError(f"Local files must be PDFs: {source}")
        is_pdf = True
        title, pages = read_pdf(path.read_bytes())
        title = title or path.stem

    return {
        "source": source,
        "kind": "pdf" if is_pdf else "webpage",
        "title": title,
        "pages": pages,
    }


def _chunks(pages: list[dict[str, Union[int, str, None]]]) -> list[str]:
    """Group page text into bounded prompts without losing page labels."""
    chunks: list[str] = []
    current: list[str] = []
    current_size = 0

    for page in pages:
        text = str(page["text"])
        if not text:
            continue
        page_label = f"[Page {page['page']}]" if page["page"] is not None else "[Webpage]"
        # Cut an oversized page into labelled pieces. Consecutive pieces overlap so a quote
        # that straddles a cut still appears whole in one of them. The loop always moves
        # forward, so it can't repeat a piece forever.
        size = MAX_CHARS_PER_CHUNK - len(page_label) - 1
        step = size - CHUNK_OVERLAP_CHARS
        for start in range(0, len(text), step):
            piece = f"{page_label}\n{text[start:start + size]}"
            if current and current_size + len(piece) > MAX_CHARS_PER_CHUNK:
                chunks.append("\n\n".join(current))
                current, current_size = [], 0
            current.append(piece)
            current_size += len(piece)
            if start + size >= len(text):
                break  # this piece reached the end of the page

    if current:
        chunks.append("\n\n".join(current))
    return chunks


def _extract_chunk(
    client: genai.Client,
    model: str,
    country: str,
    sector: str,
    source_url: str,
    title: Optional[str],
    snippet: str,
    text: str,
) -> DocumentExtraction:
    """Ask Gemini for every organization in one chunk of text that works on the sector."""
    prompt = f"""Extract every organization in the source text below that works on {sector.lower()}
in {country}: government ministries and departments, donors and development banks, UN agencies,
NGOs, research institutes, private companies, and cooperatives. Return one entry per organization.

Include an organization only if the text says something about its role or activities related to
{sector.lower()} in {country}. Skip organizations that are only named in passing (for example in a
logo strip, reference list, or list of attendees), and organizations whose work described here is
unrelated to {sector.lower()}. If no organization qualifies, return an empty organizations list.

Set relevance to "direct" when the text shows the organization doing {sector.lower()} work itself,
and "indirect" when it is only connected through broader work (for example a statistics office
whose agriculture survey covers livestock, or a ministry that only oversees the body doing the work).

Only report information explicitly supported by the source text. Use null for unknown scalar
fields and an empty list when no activities are supported. Do not infer contact details.

Evidence rules:
- For each populated fact, activity, or contact detail, include an evidence item with the claim,
  the exact supporting passage copied word for word, and its page number when the text has a
  [Page N] label. For a webpage, use null for page.
- The passage must state the claim on its own. A heading, document title, page header, table
  label, or the organization's name by itself does not support a claim about what the
  organization does. If no passage states a fact, leave that field null instead of citing a
  weak passage.
- Do not add evidence items whose only claim is the organization's name or that it is in {country}.
- Exception for an organization's own reports: when the document is published by an
  organization about its own project or program (for example a World Bank project status
  report), that organization's role in the project is supported by what the document says
  about the project. Name the role in the claim (e.g. "The World Bank finances the project")
  and quote the passage that states the project's purpose, financing or activities.
- Each organization's evidence must be about that organization.
- The source URL is supplied by the program; do not invent it.
- The search-result snippet is only a hint and is not evidence.

Contact rules:
- contact_details holds only the organization's general channels (e.g. info@ addresses,
  switchboard numbers, its website as a plain URL). One value per field.
- Emails or phone numbers belonging to a named person go in contact_people with that person's
  name and title, even if the person works for the organization. Never put them in contact_details.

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
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=DocumentExtraction,
        ),
    )
    if isinstance(response.parsed, DocumentExtraction):
        return response.parsed
    if isinstance(response.parsed, dict):
        return DocumentExtraction.model_validate(response.parsed)
    if response.text:
        return DocumentExtraction.model_validate_json(response.text)
    raise ValueError("Gemini returned no structured extraction.")


def _normalize(text: str) -> str:
    """Lowercase letters and digits only, with hyphenated line breaks rejoined, for matching."""
    return re.sub(r"[^\w]", "", re.sub(r"-\s*\n\s*", "", text).lower())


MARKDOWN_LINK = re.compile(r"\[([^\]]*)\]\((https?://[^)\s]+)\)")


def _plain_url(value: Optional[str]) -> Optional[str]:
    """Turn a Markdown link such as "[www.nis.gov.kh](https://www.nis.gov.kh)" into its URL.

    Some pages contain Markdown as literal text, which the model then copies.
    """
    if not value:
        return value
    return MARKDOWN_LINK.sub(lambda m: m.group(2), value).strip()


def _merge_into(merged: OrganizationExtraction, extraction: OrganizationExtraction) -> None:
    """Fold one chunk's entry for an organization into the combined entry.

    Fields already filled keep their first value; activities and evidence are combined.
    """
    for field in ("organization_name", "organization_type", "country_coverage", "focus_area"):
        if getattr(merged, field) is None and getattr(extraction, field):
            setattr(merged, field, getattr(extraction, field))

    for field in ("email", "phone", "website"):
        if getattr(merged.contact_details, field) is None and getattr(extraction.contact_details, field):
            setattr(merged.contact_details, field, getattr(extraction.contact_details, field))

    # Direct in any chunk means direct overall.
    if extraction.relevance == "direct" or merged.relevance is None:
        merged.relevance = extraction.relevance or merged.relevance

    known_people = {_normalize(p.name) for p in merged.contact_people}
    for person in extraction.contact_people:
        if _normalize(person.name) not in known_people:
            known_people.add(_normalize(person.name))
            merged.contact_people.append(person)

    for activity in extraction.activities:
        if activity not in merged.activities:
            merged.activities.append(activity)

    for item in extraction.evidence:
        if item not in merged.evidence:
            merged.evidence.append(item)


def _merge_extractions(extractions: list[DocumentExtraction]) -> list[OrganizationExtraction]:
    """Combine the chunks of a long document into one entry per organization.

    The same organization can turn up in several chunks; entries are grouped by name after
    lowercasing and dropping punctuation. Different spellings ("MAFF" vs the full name) stay
    separate. Entries with no name are dropped.
    """
    merged: dict[str, OrganizationExtraction] = {}
    for extraction in extractions:
        for organization in extraction.organizations:
            key = _normalize(organization.organization_name or "")
            if not key:
                continue
            if key not in merged:
                merged[key] = OrganizationExtraction()
            _merge_into(merged[key], organization)
    return list(merged.values())


def _check_evidence(
    organization: OrganizationExtraction,
    pages: list[dict[str, Union[int, str, None]]],
    source_url: str,
) -> int:
    """Set each evidence URL, confirm its quote is in the document, and fix a wrong page.

    The cited page is searched first, then every page. A quote found on a webpage counts as
    found even though a webpage has no page number.

    Returns:
        How many quotes weren't found anywhere in the document's text.
    """
    unmatched = 0
    for item in organization.evidence:
        item.source_url = source_url
        quote = _normalize(item.supporting_text)
        cited = [p for p in pages if p["page"] == item.page]
        others = [p for p in pages if p["page"] != item.page]
        found = False
        if quote:
            for page in cited + others:
                if quote in _normalize(str(page["text"])):
                    item.page = page["page"]
                    found = True
                    break
        if not found:
            unmatched += 1
    return unmatched


def extract_document(
    client: genai.Client,
    model: str,
    source_url: str,
    country: str,
    sector: str = "Livestock",
    snippet: str = "",
    local_file: Optional[Path] = None,
) -> dict:
    """Read a source and extract every sector organization in it, with checked evidence.

    Returns:
        {"source_url", "document_title", "document_kind", "organizations": [...],
         "unmatched_evidence_count"}. Each organization also carries its own
         unmatched_evidence_count. A source with no qualifying organizations has an empty list.
    """
    document = read_document(source_url, local_file)
    chunks = _chunks(document["pages"])
    if not chunks:
        raise ValueError("No readable text was extracted from this source.")

    extractions = [
        _extract_chunk(client, model, country, sector, source_url, document["title"], snippet, text)
        for text in chunks
    ]
    organizations = []
    for organization in _merge_extractions(extractions):
        unmatched = _check_evidence(organization, document["pages"], source_url)
        organization.contact_details.website = _plain_url(organization.contact_details.website)
        organizations.append({**organization.model_dump(), "unmatched_evidence_count": unmatched})

    return {
        "source_url": source_url,
        "document_title": document["title"],
        "document_kind": document["kind"],
        "organizations": organizations,
        "unmatched_evidence_count": sum(o["unmatched_evidence_count"] for o in organizations),
    }


def read_csv_sources(path: Path, limit: Optional[int]) -> list[dict[str, str]]:
    """Load source URLs and their context from a source list.

    A triaged list (with a "read" column) is already sorted best first; rows marked
    read = no are skipped before --limit is applied.
    """
    with path.open(newline="", encoding="utf-8-sig") as file:
        reader = csv.DictReader(file)
        if not reader.fieldnames or "url" not in reader.fieldnames:
            raise ValueError(f"{path} must have a 'url' column.")
        rows = [
            row for row in reader
            if row.get("url", "").strip() and (row.get("read") or "yes").strip().lower() != "no"
        ]

    unique_rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for row in rows:
        url = row["url"].strip()
        if url not in seen:
            seen.add(url)
            unique_rows.append(row)
    return unique_rows[:limit] if limit is not None else unique_rows


def _make_client() -> tuple[genai.Client, str]:
    """Vertex AI client and model name, from backend/.env (see common/env.py)."""
    project = os.environ.get("GOOGLE_CLOUD_PROJECT")
    if not project:
        raise ValueError("Set GOOGLE_CLOUD_PROJECT in backend/.env.")
    credential_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if credential_path and not Path(credential_path).is_file():
        raise ValueError(f"GOOGLE_APPLICATION_CREDENTIALS does not exist: {credential_path}")

    client = genai.Client(vertexai=True, project=project, location=gemini_location())
    return client, gemini_model()


def _save(results: list[dict], output: Path, single: bool) -> None:
    """Write everything so far. Called after every source, so stopping early keeps it."""
    output.parent.mkdir(parents=True, exist_ok=True)
    payload = results[0] if single else results
    output.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main() -> None:
    load_env()
    parser = argparse.ArgumentParser(
        description="Extract organization information and evidence from PDFs or webpages."
    )
    parser.add_argument(
        "source",
        nargs="?",
        help="one PDF path or webpage URL; omit to process the country's step 1 source list",
    )
    parser.add_argument("--country", default="Cambodia", help="country folder to read and write (default: Cambodia)")
    parser.add_argument(
        "--category",
        default="Organizations",
        help="which step 1 source list to read (default: Organizations)",
    )
    parser.add_argument(
        "--input-csv",
        type=Path,
        help="source list to read instead (default: sources/<category>_triaged.csv if it exists, else <category>_sources.csv)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        help="output JSON (default: data/countries/<Country>/extractions/<category>_extractions.json)",
    )
    parser.add_argument("--limit", type=int, help="maximum CSV rows to process")
    parser.add_argument("--sector", help="sector to focus the extraction on (default: the CSV's sector, else Livestock)")
    parser.add_argument("--model", help="Gemini model (default: GEMINI_MODEL in backend/.env)")
    args = parser.parse_args()

    if args.source and args.limit is not None:
        parser.error("--limit can only be used when processing the CSV.")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be greater than zero.")

    country = args.country
    if args.source:
        sources = [
            {
                "url": args.source,
                "country": country,
                "sector": args.sector or "Livestock",
                "snippet": "",
                "local_file": None,
            }
        ]
        default_output = extractions_dir(country) / "single_source_extraction.json"
    else:
        triaged = triaged_csv(country, args.category)
        input_csv = args.input_csv or (triaged if triaged.exists() else sources_csv(country, args.category))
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
                # A PDF step 1 already downloaded is read from disk instead of fetched again.
                "local_file": resolve_local_path(country, row.get("local_path", "").strip()),
            }
            for row in rows
        ]
        if not sources:
            parser.error(f"No source URLs found in {show(input_csv)}.")
        print(f"Reading {len(sources)} source(s) from {show(input_csv)}", file=sys.stderr)
        default_output = extractions_dir(country) / f"{args.category.lower()}_extractions.json"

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
            result = extract_document(
                client,
                model,
                source["url"],
                source["country"],
                source["sector"],
                source["snippet"],
                source["local_file"],
            )
        except (
            httpx.HTTPError,
            OSError,
            ValueError,
            pymupdf.FileDataError,
            errors.APIError,
            ValidationError,
        ) as error:
            result = {"source_url": source["url"], "error": f"{type(error).__name__}: {error}"}
            print(f"  Failed: {result['error']}", file=sys.stderr)
        else:
            evidence = sum(len(o["evidence"]) for o in result["organizations"])
            direct = sum(1 for o in result["organizations"] if o["relevance"] == "direct")
            print(
                f"  Organizations: {len(result['organizations'])} ({direct} direct); evidence: {evidence}; "
                f"quotes not found in the document: {result['unmatched_evidence_count']}",
                file=sys.stderr,
            )
        results.append(result)
        _save(results, output, single=bool(args.source))

    print(f"Saved {len(results)} result(s) to {show(output)}")


if __name__ == "__main__":
    main()
