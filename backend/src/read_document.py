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
import hashlib
import inspect
import json
import os
import re
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal, Optional, Union

import httpx
import pymupdf
from bs4 import BeautifulSoup
from google import genai
from google.genai import errors, types
from pydantic import BaseModel, ConfigDict, Field, ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # so `common` imports work
from common.env import gemini_model, load_env
from common.llm import get_client
from common.paths import Workspace, extractions_dir, resolve_local_path, show
from common.progress import Reporter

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


def _clean_organization(organization: OrganizationExtraction) -> None:
    organization.contact_details.website = _plain_url(organization.contact_details.website)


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
    return extract_source(SPEC, client, model, source_url, country, sector, snippet, local_file)


# ─── Shared extraction engine (Organizations, Projects and Digital all use it) ──────────


@dataclass(frozen=True)
class ExtractorSpec:
    """What differs between the three extractors; everything else is shared below.

    items_key: the list in each result holding the extracted records ("organizations",
    "projects" or "tools"). extract_chunk asks Gemini about one chunk of text and returns
    the document schema; merge_chunks folds the chunks of one document into one record per
    entity; postprocess tidies a record after its quotes are checked.
    """

    category: str
    items_key: str
    schema: type
    extract_chunk: Callable[..., BaseModel]
    merge_chunks: Callable[[list], list]
    postprocess: Optional[Callable[[BaseModel], None]] = None

    @property
    def version(self) -> str:
        """Fingerprint of the prompt and schema. Editing either changes it, so cached
        results produced by an older prompt are never reused."""
        text = (inspect.getsource(self.extract_chunk) + inspect.getsource(self.merge_chunks)
                + json.dumps(self.schema.model_json_schema(), sort_keys=True))
        return hashlib.sha256(text.encode()).hexdigest()[:16]


SPEC = ExtractorSpec("Organizations", "organizations", DocumentExtraction,
                     _extract_chunk, _merge_extractions, _clean_organization)

RETRY_CODES = {429, 500, 502, 503, 504}  # rate limits and transient server errors
LLM_ATTEMPTS = 4


def _call_with_retry(call: Callable[[], BaseModel], reporter: Optional[Reporter]) -> BaseModel:
    """Run one Gemini call, retrying rate limits and server errors with backoff.

    Malformed output (ValidationError) is retried once: it is usually a one-off. Other
    errors (bad request, permission) fail at once, since retrying would only cost money.
    """
    for attempt in range(1, LLM_ATTEMPTS + 1):
        if reporter:
            reporter.add("llm_calls")
        try:
            return call()
        except errors.APIError as error:
            if error.code not in RETRY_CODES or attempt == LLM_ATTEMPTS:
                raise
            wait_seconds = 5 * 2 ** (attempt - 1)
        except ValidationError:
            if attempt >= 2:
                raise
            wait_seconds = 1
        if reporter:
            reporter.log(f"  Gemini call failed (attempt {attempt}); retrying in {wait_seconds}s")
        time.sleep(wait_seconds)
    raise AssertionError("unreachable")


def extract_source(
    spec: ExtractorSpec,
    client: genai.Client,
    model: str,
    source_url: str,
    country: str,
    sector: str = "Livestock",
    snippet: str = "",
    local_file: Optional[Path] = None,
    reporter: Optional[Reporter] = None,
) -> dict:
    """Read one source, extract every record of spec's kind, and check every quote.

    The document is read once; long documents are split into labelled chunks (one Gemini
    call each) and the chunk results are combined per entity before quotes are checked
    against the full text.
    """
    document = read_document(source_url, local_file)
    chunks = _chunks(document["pages"])
    if not chunks:
        if document["kind"] == "pdf" and document["pages"]:
            raise ValueError(f"No text layer in this {len(document['pages'])}-page PDF; "
                             "it is probably scanned and needs OCR.")
        raise ValueError("No readable text was extracted from this source.")

    extractions = [
        _call_with_retry(
            lambda text=text: spec.extract_chunk(client, model, country, sector, source_url,
                                                 document["title"], snippet, text),
            reporter,
        )
        for text in chunks
    ]
    records = []
    for record in spec.merge_chunks(extractions):
        unmatched = _check_evidence(record, document["pages"], source_url)
        if spec.postprocess:
            spec.postprocess(record)
        records.append({**record.model_dump(), "unmatched_evidence_count": unmatched})

    return {
        "source_url": source_url,
        "document_title": document["title"],
        "document_kind": document["kind"],
        spec.items_key: records,
        "unmatched_evidence_count": sum(r["unmatched_evidence_count"] for r in records),
    }


def read_csv_sources(path: Path, limit: Optional[int] = None) -> list[dict[str, str]]:
    """Load source URLs and their context from a source list.

    A triaged list (with a "read" column) is already sorted best first; rows marked
    read = no are skipped before limit is applied.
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


def load_results(path: Path) -> list[dict]:
    """Earlier step 2 output (a list of per-source results), or [] if there is none."""
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, list) else [data]


def _cache_file(spec: ExtractorSpec, version: str, workspace: Workspace, model: str, sector: str, url: str) -> Path:
    key = hashlib.sha256(f"{version}|{model}|{workspace.country}|{sector}|{url}".encode()).hexdigest()
    return workspace.extraction_cache_dir / spec.category.lower() / f"{key}.json"


def _summary(spec: ExtractorSpec, result: dict) -> str:
    records = result[spec.items_key]
    direct = sum(1 for r in records if r.get("relevance") == "direct")
    evidence = sum(len(r.get("evidence", [])) for r in records)
    return (f"{len(records)} {spec.items_key} ({direct} direct); evidence: {evidence}; "
            f"quotes not found: {result['unmatched_evidence_count']}")


def run_extraction(
    spec: ExtractorSpec,
    workspace: Workspace,
    *,
    sector: Optional[str] = None,
    rows: Optional[list[dict]] = None,
    output: Optional[Path] = None,
    limit: Optional[int] = None,
    model: Optional[str] = None,
    workers: int = 3,
    use_cache: bool = True,
    stop_when: Optional[Callable[[list[dict]], bool]] = None,
    reporter: Optional[Reporter] = None,
) -> list[dict]:
    """Step 2 for one category: read the source list best first and extract records.

    Token-saving rules, none of which weakens the evidence checks:
    - Sources already extracted successfully in this workspace are skipped (rerunning or
      expanding research only reads new sources); failed ones are retried.
    - A source another session of the same country already extracted with the same prompt,
      model and sector is copied from the country's extraction cache instead of re-read.
    - limit caps how many new sources are read; stop_when (given all results so far) ends
      the run early, e.g. once the target number of entities is reached.
    Up to `workers` sources are read at once. Results are saved after every source, so a
    stopped run keeps its work. Returns every result in the output file.
    """
    reporter = reporter or Reporter()
    output = output or workspace.extractions_file(spec.category)
    if rows is None:
        rows = read_csv_sources(workspace.source_list(spec.category))
    model = model or gemini_model()

    existing = load_results(output)
    done = {r["source_url"] for r in existing if "error" not in r}
    todo = [row for row in rows if row["url"].strip() not in done]
    retry_urls = {row["url"].strip() for row in todo}
    # Keep every earlier success, and earlier failures that are not being retried now.
    results = [r for r in existing if "error" not in r or r["source_url"] not in retry_urls]
    already = len(rows) - len(todo)
    if limit is not None:
        todo = todo[:limit]
    if stop_when and stop_when(results):
        reporter.log(f"{spec.category}: target already reached by {already} extracted source(s); nothing to read")
        return results
    reporter.log(f"{spec.category}: {len(todo)} source(s) to read"
                 + (f", {already} already extracted" if already else ""))
    if not todo:
        return results

    client = get_client()  # created once here, then shared by the worker threads
    version = spec.version  # reads the prompt's source code, so compute it once per run

    def work(row: dict) -> dict:
        url = row["url"].strip()
        row_sector = sector or row.get("sector", "").strip() or "Livestock"
        cache = _cache_file(spec, version, workspace, model, row_sector, url)
        if use_cache and cache.exists():
            reporter.add("documents_cached")
            return json.loads(cache.read_text(encoding="utf-8"))
        local_file = resolve_local_path(workspace.country, row.get("local_path", "").strip())
        try:
            result = extract_source(spec, client, model, url, workspace.country, row_sector,
                                    row.get("snippet", "").strip(), local_file, reporter)
        except Exception as error:  # one bad document must never stop the run
            return {"source_url": url, "error": f"{type(error).__name__}: {error}"}
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        return result

    pending = iter(todo)
    running: dict = {}
    stopped = False
    workers = max(1, workers)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        # Keep at most `workers` sources in flight, so stopping early wastes little.
        def submit_next() -> None:
            row = next(pending, None)
            if row is not None:
                running[pool.submit(work, row)] = row["url"].strip()

        for _ in range(workers):
            submit_next()
        while running:
            finished, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in finished:
                url = running.pop(future)
                result = future.result()
                results = [r for r in results if r["source_url"] != url] + [result]
                if "error" in result:
                    reporter.add("documents_failed")
                    reporter.failure(url, result["error"])
                else:
                    reporter.add("documents_processed")
                    reporter.add("quotes_not_found", result["unmatched_evidence_count"])
                    reporter.log(f"  {url}\n    {_summary(spec, result)}")
                _save(results, output, single=False)
                if not stopped and (reporter.cancelled() or (stop_when and stop_when(results))):
                    stopped = True
                    reporter.log("  Target reached or stop requested; not starting more sources.")
                if not stopped:
                    submit_next()
    return results


def _save(results: list[dict], output: Path, single: bool) -> None:
    """Write everything so far. Called after every source, so stopping early keeps it."""
    output.parent.mkdir(parents=True, exist_ok=True)
    payload = results[0] if single else results
    output.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def extraction_cli(spec: ExtractorSpec, description: str, single_output_name: str,
                   choose_category: bool = False) -> None:
    """The command line shared by read_document.py, extract_projects.py and extract_digital.py."""
    load_env()
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("source", nargs="?",
                        help=f"one PDF path or webpage URL; omit to process the {spec.category} source list")
    parser.add_argument("--country", default="Cambodia", help="country folder to read and write (default: Cambodia)")
    if choose_category:
        parser.add_argument("--category", default=spec.category,
                            help=f"which step 1 source list to read (default: {spec.category})")
    parser.add_argument("--input-csv", type=Path,
                        help="source list (default: sources/<category>_triaged.csv if it exists, else <category>_sources.csv)")
    parser.add_argument("--out", type=Path, help="output JSON (default: the category's file in extractions/)")
    parser.add_argument("--limit", type=int, help="maximum new sources to read")
    parser.add_argument("--sector", help="sector to focus on (default: the CSV's sector, else Livestock)")
    parser.add_argument("--model", help="Gemini model (default: GEMINI_MODEL in backend/.env)")
    parser.add_argument("--workers", type=int, default=3, help="sources read at once (default: 3)")
    parser.add_argument("--no-cache", action="store_true", help="re-read sources even if already extracted")
    args = parser.parse_args()

    if args.source and args.limit is not None:
        parser.error("--limit can only be used when processing the CSV.")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be greater than zero.")
    if not os.environ.get("GOOGLE_CLOUD_PROJECT"):
        parser.error("Set GOOGLE_CLOUD_PROJECT in backend/.env.")
    credentials = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if credentials and not Path(credentials).is_file():
        parser.error(f"GOOGLE_APPLICATION_CREDENTIALS does not exist: {credentials}")

    workspace = Workspace.for_country(args.country)
    model = args.model or gemini_model()
    if args.source:
        output = args.out or extractions_dir(args.country) / single_output_name
        try:
            result = extract_source(spec, get_client(), model, args.source, args.country,
                                    args.sector or "Livestock")
        except Exception as error:
            result = {"source_url": args.source, "error": f"{type(error).__name__}: {error}"}
            print(f"  Failed: {result['error']}", file=sys.stderr)
        else:
            print(f"  {_summary(spec, result)}", file=sys.stderr)
        _save([result], output, single=True)
        print(f"Saved {show(output)}")
        return

    category = getattr(args, "category", None) or spec.category
    input_csv = args.input_csv or workspace.source_list(category)
    try:
        rows = read_csv_sources(input_csv)
    except (OSError, csv.Error, ValueError) as error:
        parser.error(str(error))
    if not rows:
        parser.error(f"No source URLs found in {show(input_csv)}.")
    # read_document.py --category Projects keeps its old output name, projects_extractions.json.
    default_output = (workspace.extractions_file(spec.category) if category == spec.category
                      else extractions_dir(args.country) / f"{category.lower()}_extractions.json")
    output = args.out or default_output
    print(f"Reading {show(input_csv)}", file=sys.stderr)
    results = run_extraction(spec, workspace, sector=args.sector, rows=rows, output=output,
                             limit=args.limit, model=model, workers=args.workers,
                             use_cache=not args.no_cache)
    print(f"Saved {len(results)} result(s) to {show(output)}")


def main() -> None:
    extraction_cli(SPEC, "Extract organization information and evidence from PDFs or webpages.",
                   "single_source_extraction.json", choose_category=True)


if __name__ == "__main__":
    main()
