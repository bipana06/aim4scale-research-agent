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
import random
import re
import sys
import threading
from datetime import datetime, timezone
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field as dc_field
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Literal, Optional, Sequence, Union
from urllib.parse import urlparse

import httpx
import pymupdf
from bs4 import BeautifulSoup
from google.genai import errors
from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # so `common` imports work
from common.env import gemini_model, load_env
from common.llm import current_document_usage, document_usage, get_client, structured_config
from common.paths import Workspace, extractions_dir, resolve_local_path, show
from common.progress import Reporter, current_reporter, use_reporter

USER_AGENT = "aim4scale-research-agent/0.1"
TIMEOUT_SECONDS = 60
REDIRECT_TIMEOUT_SECONDS = 15
MAX_CHARS_PER_CHUNK = 40_000  # ~10k tokens: smaller prompts keep the model's attention on every part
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
        step = size - min(CHUNK_OVERLAP_CHARS, size // 4)  # always positive, even for small sizes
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


def _instructions(country: str, sector: str) -> str:
    """What to extract for Organizations. The document, its metadata and the evidence rules
    every category shares are added by build_prompt()."""
    s = sector.lower()
    return f"""Extract every organization in the document that works on {s} in {country}:
government ministries and departments, donors and development banks, UN agencies, NGOs,
research institutes, private companies, and cooperatives. Return one entry per organization.

Include an organization only if the text says something about its role or activities related to
{s} in {country}. Skip organizations that are only named in passing (for example in a logo
strip, reference list, or list of attendees), and organizations whose work described here is
unrelated to {s}.

Set relevance to "direct" when the text shows the organization doing {s} work itself, and
"indirect" when it is only connected through broader work (for example a statistics office whose
agriculture survey covers livestock, or a ministry that only oversees the body doing the work).

Use an empty activities list when no activities are supported. Do not infer contact details.

Evidence for organizations:
- Do not add evidence items whose only claim is the organization's name or that it is in {country}.
- Exception for an organization's own reports: when the document is published by an
  organization about its own project or program (for example a World Bank project status
  report), that organization's role in the project is supported by what the document says
  about the project. Name the role in the claim (e.g. "The World Bank finances the project")
  and quote the passage that states the project's purpose, financing or activities.

Contact rules:
- contact_details holds only the organization's general channels (e.g. info@ addresses,
  switchboard numbers, its website as a plain URL). One value per field.
- Emails or phone numbers belonging to a named person go in contact_people with that person's
  name and title, even if the person works for the organization. Never put them in contact_details.
"""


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


def _name_patterns(names: list[str]) -> list[re.Pattern]:
    """Ways a quote's surroundings can name the entity: the full name (without "(...)" and a
    leading "The"), acronyms in brackets, and a leading acronym ("FAO Cambodia Office")."""
    patterns = []
    for name in names:
        if not name:
            continue
        full = re.sub(r"\s*\([^)]*\)", "", name).strip()
        full = re.sub(r"^the\s+", "", full, flags=re.I)
        if len(full) >= 4:
            patterns.append(re.compile(r"\s+".join(map(re.escape, full.lower().split()))))
        acronyms = re.findall(r"\(([^)]*)\)", name) + [full.split(" ")[0]]
        for acronym in acronyms:
            letters = re.sub(r"[^A-Za-z0-9-]", "", acronym)
            if 2 <= len(letters) <= 12 and letters.upper() == letters and any(c.isalpha() for c in letters):
                patterns.append(re.compile(rf"\b{re.escape(letters.lower())}\b"))
    return patterns


QUOTE_WINDOW_CHARS = 600  # how far around a quote to look for the entity's name
ELLIPSIS = re.compile(r"\.{3,}|…")
MIN_FRAGMENT_CHARS = 12    # shorter pieces of an elided quote ("the", "and FAO") prove nothing


def _locate(quote: str, pages: list[dict], normalized: dict, first: Optional[int]) -> tuple[Optional[dict], str]:
    """Find a normalized quote: (page it starts on, how it matched) or (None, "").

    Tried in order: on one page (the cited page first); across a page break (end of one page
    + start of the next); and for a quote the model shortened with "..." between passages,
    every piece on its own (each piece must be verbatim; the page is the first piece's).
    """
    if not quote:
        return None, ""
    ordered = sorted(pages, key=lambda p: p["page"] != first)  # cited page first
    hit = next((p for p in ordered if quote in normalized[id(p)]), None)
    if hit:
        return hit, "exact"
    for page, following in zip(pages, pages[1:]):
        if quote in normalized[id(page)] + normalized[id(following)]:
            return page, "across pages"
    return None, ""


def _locate_elided(text: str, pages: list[dict], normalized: dict, first: Optional[int]) -> Optional[dict]:
    """For "A ... B" quotes: the page of A if every substantial piece is in the document."""
    pieces = [_normalize(piece) for piece in ELLIPSIS.split(text)]
    pieces = [piece for piece in pieces if len(piece) >= MIN_FRAGMENT_CHARS]
    if len(pieces) < 2:
        return None
    hits = [_locate(piece, pages, normalized, first)[0] for piece in pieces]
    return hits[0] if all(hits) else None
OWN_DOCUMENT_WORDS = re.compile(r"\b(the|this)\s+(project|programme|program|platform|system|app|application)\b")


def verify_evidence(record: dict, pages: list[dict], source_url: str, names: list[str],
                    allow_self_reference: bool = False) -> tuple[int, int]:
    """Check every quote of one extracted record (a dict) against the document text.

    Each evidence item gets:
      found            the quote is in the document (cited page searched first; page fixed).
                       A quote across a page break, or one joining verbatim passages with
                       "...", counts; "match" says which ("exact", "across pages", "pieces").
      mentions_entity  the entity's name or acronym appears in or near the quote. A quote can
                       be real but about something else ("demand for meat is growing" cited
                       for a bank); those are flagged for review rather than dropped.
    allow_self_reference: "the Project" counts as naming it (a project's own documents).
    Returns (quotes not found, quotes found that don't mention the entity).
    """
    patterns = _name_patterns(names)
    lowered = {id(p): str(p["text"]).lower() for p in pages}
    normalized = {id(p): _normalize(str(p["text"])) for p in pages}
    not_found = unsupported = 0
    for item in record.get("evidence", []):
        item["source_url"] = source_url
        text = item.get("supporting_text") or ""
        hit, match = _locate(_normalize(text), pages, normalized, item.get("page"))
        if hit is None and ELLIPSIS.search(text):
            hit, match = _locate_elided(text, pages, normalized, item.get("page")), "pieces"
        item["found"] = hit is not None
        if hit is not None:
            item["match"] = match
        if hit is None:
            item["mentions_entity"] = None
            not_found += 1
            continue
        item["page"] = hit["page"]
        text = lowered[id(hit)]
        # Locate the quote in the raw page text by its first words to take a window around it.
        first_words = " ".join((item.get("supporting_text") or "").lower().split()[:6])
        at = text.find(first_words) if first_words else -1
        window = text if at < 0 else text[max(0, at - QUOTE_WINDOW_CHARS): at + len(item["supporting_text"]) + QUOTE_WINDOW_CHARS]
        window = " ".join(window.split())
        mentions = any(p.search(window) for p in patterns) or (
            allow_self_reference and bool(OWN_DOCUMENT_WORDS.search(window)))
        item["mentions_entity"] = mentions
        if not mentions:
            unsupported += 1
    return not_found, unsupported


def _clean_organization(organization: OrganizationExtraction) -> None:
    organization.contact_details.website = _plain_url(organization.contact_details.website)


def extract_document(
    client,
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
#
# How one document is read:
#   1. Its text comes from the per-country text cache (fetched and parsed once).
#   2. Every category that wants this document in the current run is read in the SAME
#      model call: the prompt carries the document once, followed by one section of
#      instructions per category, and the response has one list per category. Reading a
#      report for Projects and Digital used to send the whole text twice.
#   3. A long document is split into ~10k-token chunks that are sent in parallel (each chunk
#      is its own request, so no chunk sits in the middle of a huge prompt).
#   4. The chunks' answers are merged per category and every quote is checked against the
#      full text (verify_evidence).


@dataclass(frozen=True)
class ExtractorSpec:
    """What differs between the three extractors; everything else is shared below.

    category: "Organizations", "Projects" or "Digital".
    items_key: the list in each result holding the extracted records ("organizations",
        "projects" or "tools"); also the name of that list in the model's response.
    schema: the per-document Pydantic model, with a single list field named items_key.
    instructions(country, sector): the category's section of the prompt (what to extract
        and category-specific rules); build_prompt() adds the document and shared rules.
    merge_chunks: folds the chunks of one document into one record per entity.
    postprocess: tidies a record after the merge (optional).
    name_fields: fields that name the entity (used to check each quote is about it).
    self_reference: "the Project" counts as naming it (a project's own documents).
    """

    category: str
    items_key: str
    schema: type
    instructions: Callable[[str, str], str]
    merge_chunks: Callable[[list], list]
    postprocess: Optional[Callable[[BaseModel], None]] = None
    name_fields: tuple = ("organization_name",)
    self_reference: bool = False

    @property
    def item_type(self) -> Any:
        """The type of the schema's list field, e.g. list[OrganizationExtraction]."""
        return self.schema.model_fields[self.items_key].annotation

    @property
    def version(self) -> str:
        """Fingerprint of the prompt, schema and reading settings. Changing any of them
        changes it, so cached results produced under older settings are never reused."""
        text = (inspect.getsource(self.instructions) + inspect.getsource(self.merge_chunks)
                + inspect.getsource(build_prompt)
                + json.dumps(self.schema.model_json_schema(), sort_keys=True)
                + inspect.getsource(select_pages) + inspect.getsource(_chunks)
                + f"{MAX_CHARS_PER_CHUNK}|{FILTER_MIN_CHARS}|{CATEGORY_TERMS}|{SECTOR_TERMS}")
        return hashlib.sha256(text.encode()).hexdigest()[:16]


SPEC = ExtractorSpec("Organizations", "organizations", DocumentExtraction,
                     _instructions, _merge_extractions, _clean_organization)


@dataclass(frozen=True)
class ChunkRequest:
    """One piece of one document, plus what the prompt says about the document."""

    country: str
    sector: str
    source_url: str
    title: Optional[str]
    snippet: str
    text: str


def build_prompt(specs: Sequence[ExtractorSpec], request: ChunkRequest) -> str:
    """The prompt for one chunk, covering every category in specs.

    The document comes first and the instructions last. Google's long-context guidance is
    to put the question after the material; it also gives every category's request the
    same opening, which Vertex AI can serve from its implicit prompt cache.
    """
    sections = "\n\n".join(
        f'## {spec.category} (output list "{spec.items_key}")\n{spec.instructions(request.country, request.sector).strip()}'
        for spec in specs)
    lists = ", ".join(f'"{spec.items_key}"' for spec in specs)
    return f"""<document>
{request.text}
</document>

The text above is a source document, or one part of a long one. A [Page N] label marks the
start of each PDF page; [Webpage] marks webpage text.

Country: {request.country}
Sector: {request.sector}
Document title: {request.title or "(no title)"}
Source URL: {request.source_url}
Search-result snippet (context only): {request.snippet or "(none)"}

Fill each output list ({lists}) following its section below. The lists are independent: fill
each one from the whole document, and return an empty list when nothing qualifies for it. The
same organization or project may appear in more than one list when it fits each.

Rules for every list:
- Only report information explicitly supported by the document text. Use null for unknown
  fields and empty lists when nothing is supported. Never invent names, IDs, dates, amounts,
  contact details or links.
- For each populated field, include an evidence item with the claim, the exact supporting
  passage copied word for word, and its page number from the nearest [Page N] label before
  it. For a webpage, use null for page. Copy one continuous passage: do not join separate
  passages with "...", and do not change any word (e.g. singular/plural, spelling).
- The passage must state the claim on its own. A heading, document title, page header, table
  label, or the entity's name by itself does not support a claim about what it does, its
  dates, status, financing, users or reach. If no passage states a fact, leave that field
  empty instead of citing a weak passage.
- Each entity's evidence must be about that entity.
- The source URL is supplied by the program; do not invent it.
- The search-result snippet is only a hint and is not evidence.

{sections}
"""


@lru_cache(maxsize=None)
def combined_schema(specs: tuple) -> type:
    """A response model with one list per category in specs, e.g. {"projects": [...],
    "tools": [...]}. Built once per combination of categories."""
    fields = {spec.items_key: (spec.item_type, Field(default_factory=list)) for spec in specs}
    name = "Extraction" + "".join(spec.category for spec in specs)
    return create_model(name, __config__=ConfigDict(extra="forbid"), **fields)


def _parse(response, schema: type) -> BaseModel:
    """The structured answer of a Gemini response, validated against schema."""
    if isinstance(response.parsed, schema):
        return response.parsed
    if isinstance(response.parsed, dict):
        return schema.model_validate(response.parsed)
    if response.text:
        return schema.model_validate_json(response.text)
    finish = response.candidates[0].finish_reason if response.candidates else "no candidates"
    raise ValueError(f"Gemini returned no structured extraction (finish reason: {finish}).")


def ask_model(client, model: str, specs: Sequence[ExtractorSpec], request: ChunkRequest) -> dict:
    """One Gemini call for one chunk; returns {category: that category's document schema}.

    (Tests replace this function with a fake, so nothing else here calls Gemini.)
    """
    schema = combined_schema(tuple(specs))
    response = client.models.generate_content(
        model=model, contents=build_prompt(specs, request), config=structured_config(schema))
    answer = _parse(response, schema)
    return {spec.category: spec.schema(**{spec.items_key: getattr(answer, spec.items_key)})
            for spec in specs}


RETRY_CODES = {429, 500, 502, 503, 504}  # rate limits and transient server errors
LLM_ATTEMPTS = 4


def _call_with_retry(call: Callable[[], Any], reporter: Optional[Reporter]) -> Any:
    """Run one Gemini call, retrying rate limits and server errors with backoff.

    A call with no answer within the timeout (common.llm) is retried once.
    Waits grow exponentially (5s, 10s, 20s) with random jitter, so parallel calls that hit
    a rate limit together don't all retry at the same moment. Malformed output
    (ValidationError, empty answer) is retried once: it is usually a one-off. Other errors
    (bad request, permission) fail at once, since retrying would only cost money.
    """
    for attempt in range(1, LLM_ATTEMPTS + 1):
        if reporter:
            reporter.add("llm_calls")
        try:
            return call()
        except errors.APIError as error:
            if error.code not in RETRY_CODES or attempt == LLM_ATTEMPTS:
                raise
            wait_seconds = 5 * 2 ** (attempt - 1) * random.uniform(0.75, 1.5)
            if reporter and error.code == 429:
                reporter.add("llm_rate_limited")
        except httpx.TimeoutException:
            # No answer within GEMINI_TIMEOUT_SECONDS: try once more, then give up on this
            # document (the run carries on) rather than wait indefinitely.
            if reporter:
                reporter.add("llm_timeouts")
            if attempt >= 2:
                raise
            wait_seconds = 5
        except (ValidationError, ValueError):
            # Malformed or empty structured output: usually a one-off, so retry once.
            if attempt >= 2:
                raise
            wait_seconds = 1
        if reporter:
            reporter.log(f"  Gemini call failed (attempt {attempt}); retrying in {wait_seconds:.0f}s")
        time.sleep(wait_seconds)
    raise AssertionError("unreachable")


# ─── Choosing which pages of a long document the model reads ─────────────────────────────
#
# Long reports (project appraisals, sector reviews) are mostly annexes, financial tables
# and procurement plans. Sending every page costs tokens and buries the relevant pages in
# the middle of long prompts, where models attend least. Pages are scored with cheap
# keyword matching and only relevant pages (plus their neighbours and the opening pages)
# are sent. Short documents are always sent whole. Quotes are still checked against the
# full text, so filtering can lose recall but never lets an unsupported quote through.

FILTER_MIN_CHARS = 60_000  # documents shorter than this are read whole
OPENING_PAGES = 2          # title, summary and data sheet usually sit here
SECTOR_TERMS = {
    "livestock": ["livestock", "cattle", "buffalo", "pig", "swine", "poultry", "chicken", "duck", "goat",
                  "sheep", "animal", "veterinar", "vaccin", "dairy", "milk", "meat", "feed", "fodder",
                  "forage", "pasture", "herd", "husbandry", "slaughter", "zoonos", "one health"],
}
CATEGORY_TERMS = {
    "Organizations": ["ministry", "department", "directorate", "agency", "association", "cooperative",
                      "ngo", "organization", "organisation", "institute", "university", "foundation",
                      "bank", "fund", "partner", "implemented by", "office", "authority", "council"],
    "Projects": ["project", "programme", "program", "component", "financing", "grant", "loan", "credit",
                 "budget", "implementation", "beneficiar", "approved", "closing", "outcome", "us$", "million"],
    "Digital": ["digital", "app ", "application", "mobile", "sms", "platform", "database", "information system",
                "software", "online", "ict", "hotline", "dashboard", "e-", "web", "electronic", "tablet"],
}


def _terms_found(text: str, terms: list[str]) -> int:
    return sum(1 for term in terms if term in text)


def select_pages(pages: list[dict], category: str, sector: str,
                 extra_terms: Optional[list[str]] = None) -> list[dict]:
    """The pages worth sending to the model for one category (all pages if the document is
    short or is a webpage)."""
    total = sum(len(str(p["text"])) for p in pages)
    if total <= FILTER_MIN_CHARS or len(pages) <= OPENING_PAGES + 1:
        return pages
    sector_terms = SECTOR_TERMS.get(sector.lower(), [sector.lower()]) + [t.lower() for t in extra_terms or []]
    category_terms = CATEGORY_TERMS.get(category, [])
    keep = set(range(min(OPENING_PAGES, len(pages))))
    for i, page in enumerate(pages):
        text = str(page["text"]).lower()
        sector_hits = _terms_found(text, sector_terms)
        if (sector_hits and _terms_found(text, category_terms)) or sector_hits >= 3:
            keep.update({i - 1, i, i + 1})  # neighbours: a passage often continues across pages
    return [pages[i] for i in sorted(keep) if 0 <= i < len(pages)]


# ─── The document store: each document fetched and parsed once ───────────────────────────


def content_hash(pages: list[dict]) -> str:
    """Identity of a document's content: the same report at two URLs (or re-uploaded under a
    new name) has the same text and so the same hash."""
    text = "\n".join(_normalize(str(p["text"])) for p in pages)
    return hashlib.sha256(text.encode()).hexdigest()


def _text_cache(workspace: Workspace) -> Path:
    return workspace.country_root / "cache" / "text"


def _url_link(workspace: Workspace, url: str) -> Path:
    """The text-cache file that points a URL at its content hash."""
    return _text_cache(workspace) / "urls" / (hashlib.sha256(url.encode()).hexdigest()[:32] + ".txt")


def _cached_text_exists(workspace: Workspace, url: str) -> bool:
    """True if this URL's text was saved by an earlier run (so reading it needs no request)."""
    return _url_link(workspace, url).exists()


BLOCKED_CODES = {401, 403}  # the site refuses automated access


class BlockedBySite(RuntimeError):
    """A site refused to serve a document to the reader (HTTP 401/403)."""


def cached_kind(workspace: Workspace, url: str) -> Optional[str]:
    """"pdf" or "webpage" for a URL whose text an earlier read saved; None if not saved."""
    link = _url_link(workspace, url)
    if not link.exists():
        return None
    cached = _text_cache(workspace) / f"{link.read_text().strip()}.json"
    try:
        return json.loads(cached.read_text(encoding="utf-8")).get("kind")
    except (OSError, ValueError):
        return None


# ─── Dead links: links that failed are remembered per country, so reruns don't wait on them ─

DEAD_LINK_DAYS = 30          # a remembered failure is trusted this long, then the link is tried again
DEAD_LINK_RETRY_HOURS = 6    # a link that failed less than this long ago isn't tried again (same run)
DEAD_AT_ONCE = {"missing", "blocked"}  # 404/410 and 401/403: skipped after one failure
_dead_lock = threading.Lock()
_dead_links: dict[Path, dict] = {}


class DeadLink(RuntimeError):
    """A link remembered as failing; not requested again (see DEAD_LINK_DAYS)."""


def _dead_file(workspace: Workspace) -> Path:
    return workspace.country_root / "cache" / "dead_links.json"


def _dead_entries(path: Path) -> dict:
    """The country's dead-link list (call with _dead_lock held)."""
    if path not in _dead_links:
        try:
            _dead_links[path] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except (OSError, ValueError):
            _dead_links[path] = {}
    return _dead_links[path]


def _failure_kind(error: Exception) -> str:
    if isinstance(error, httpx.HTTPStatusError):
        code = error.response.status_code
        return "missing" if code in (404, 410) else "blocked" if code in BLOCKED_CODES else "server error"
    if isinstance(error, httpx.TimeoutException):
        return "timeout"
    if isinstance(error, httpx.TransportError):
        return "unreachable"
    return "unreadable"


def _hours_since(iso: str) -> float:
    return (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds() / 3600


def known_dead(workspace: Workspace, url: str) -> Optional[dict]:
    """The remembered failure that means this link should not be requested now, or None.
    Missing pages and refusing sites count at once; other failures (timeouts, unreachable,
    server errors) once more in a later run, so a passing network problem isn't remembered."""
    with _dead_lock:
        entry = _dead_entries(_dead_file(workspace)).get(url)
    if not entry:
        return None
    age = _hours_since(entry["last"])
    if age > DEAD_LINK_DAYS * 24:
        return None
    if entry["kind"] in DEAD_AT_ONCE or entry["count"] >= 2 or age < DEAD_LINK_RETRY_HOURS:
        return entry
    return None


def _remember_link(workspace: Workspace, url: str, error: Optional[Exception]) -> None:
    """Record a failed read (error) or forget the link after a successful one (None)."""
    path = _dead_file(workspace)
    with _dead_lock:
        entries = _dead_entries(path)
        if error is None:
            if entries.pop(url, None) is None:
                return
        else:
            now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
            earlier = entries.get(url)
            # Failures within the same few hours (one run) count once.
            again = earlier is not None and _hours_since(earlier["last"]) >= DEAD_LINK_RETRY_HOURS \
                and _hours_since(earlier["last"]) <= DEAD_LINK_DAYS * 24
            entries[url] = {"kind": _failure_kind(error), "reason": f"{type(error).__name__}: {error}"[:300],
                            "count": (earlier["count"] + 1) if again else 1,
                            "first": earlier["first"] if again else now_iso, "last": now_iso}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(entries, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


def load_document(workspace: Workspace, url: str, local_file: Optional[Path] = None,
                  use_cache: bool = True) -> dict:
    """read_document() with a per-country text cache, adding "content_hash".

    The parsed pages are kept in cache/text/<hash>.json and each URL points to its hash, so
    a document is downloaded and parsed once however many categories or sessions read it.
    Extracted text is kept when downloaded PDFs expire. Links that failed are remembered
    (see known_dead) and not requested again: BlockedBySite or DeadLink is raised instead.
    """
    folder = _text_cache(workspace)
    link = _url_link(workspace, url)
    if use_cache and link.exists():
        cached = folder / f"{link.read_text().strip()}.json"
        if cached.exists():
            return json.loads(cached.read_text(encoding="utf-8"))
    web = local_file is None and url.startswith(("http://", "https://"))
    dead = known_dead(workspace, url) if web and use_cache else None
    if dead:
        message = f"failed before ({dead['kind']}, {dead['last'][:10]}); not requested again: {dead['reason']}"
        raise BlockedBySite(message) if dead["kind"] == "blocked" else DeadLink(message)
    try:
        document = read_document(url, local_file)
    except Exception as error:
        if web:
            _remember_link(workspace, url, error)
        raise
    if web:
        _remember_link(workspace, url, None)
    document["content_hash"] = content_hash(document["pages"])
    if any(str(p["text"]).strip() for p in document["pages"]):  # never cache an empty read
        link.parent.mkdir(parents=True, exist_ok=True)
        (folder / f"{document['content_hash']}.json").write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        link.write_text(document["content_hash"])
    return document


CHUNK_WORKERS = 4  # chunks of one long document sent at once (still under the global cap)


class DocumentSkipped(Exception):
    """Reading a document was abandoned because nothing needs it any more (every category
    it was read for reached its target, or the user stopped the job). Not an error: the
    document is not recorded, so a later run can still read it."""


def _selected_pages(pages: list[dict], specs: Sequence[ExtractorSpec], sector: str,
                    extra_terms: Optional[list[str]]) -> list[dict]:
    """Pages worth sending for any of the categories, in document order."""
    keep = {id(page) for spec in specs for page in select_pages(pages, spec.category, sector, extra_terms)}
    return [page for page in pages if id(page) in keep]


def _ask_chunks(specs: Sequence[ExtractorSpec], client, model: str, requests: list[ChunkRequest],
                reporter: Optional[Reporter], abandon: Optional[Callable[[], bool]] = None) -> list[dict]:
    """Send every chunk (in parallel when there are several); answers in document order.

    abandon() is checked before each chunk is sent: once it is True the remaining chunks are
    not sent and DocumentSkipped is raised (chunks already in flight still finish).
    The worker threads inherit this thread's reporter and per-document token tally, so
    their usage is counted where it belongs.
    """
    def ask(request: ChunkRequest) -> dict:
        if abandon and abandon():
            raise DocumentSkipped("no longer needed")
        return _call_with_retry(lambda: ask_model(client, model, specs, request), reporter)

    if len(requests) == 1:
        return [ask(requests[0])]
    job_reporter, usage = current_reporter(), current_document_usage()

    def ask_in_context(request: ChunkRequest) -> dict:
        with use_reporter(job_reporter), document_usage(usage):
            return ask(request)

    with ThreadPoolExecutor(max_workers=min(CHUNK_WORKERS, len(requests)),
                            thread_name_prefix="chunk") as pool:
        return list(pool.map(ask_in_context, requests))  # map keeps the input order


def extract_categories(specs: Sequence[ExtractorSpec], client, model: str, document: dict,
                       source_url: str, country: str, sector: str = "Livestock", snippet: str = "",
                       reporter: Optional[Reporter] = None,
                       extra_terms: Optional[list[str]] = None,
                       abandon: Optional[Callable[[], bool]] = None) -> dict[str, dict]:
    """Extract every category in specs from a document that has already been read, in one
    model call per chunk. Returns {category: result}. abandon: see _ask_chunks."""
    pages = document["pages"]
    selected = _selected_pages(pages, specs, sector, extra_terms)
    chunks = _chunks(selected)
    if not chunks:
        if document["kind"] == "pdf" and pages:
            raise ValueError(f"No text layer in this {len(pages)}-page PDF; it is probably scanned and needs OCR.")
        raise ValueError("No readable text was extracted from this source.")

    requests = [ChunkRequest(country, sector, source_url, document["title"], snippet, text) for text in chunks]
    answers = _ask_chunks(specs, client, model, requests, reporter, abandon)

    results = {}
    for spec in specs:
        records = []
        for record in spec.merge_chunks([answer[spec.category] for answer in answers]):
            if spec.postprocess:
                spec.postprocess(record)
            data = record.model_dump()
            names = [data.get(name) for name in spec.name_fields if data.get(name)]
            not_found, unsupported = verify_evidence(data, pages, source_url, names, spec.self_reference)
            records.append({**data, "unmatched_evidence_count": not_found,
                            "unsupported_evidence_count": unsupported})
        results[spec.category] = {
            "source_url": source_url,
            "document_title": document["title"],
            "document_kind": document["kind"],
            "content_hash": document.get("content_hash"),
            "pages_total": len(pages),
            "pages_sent": len(selected),
            "chunks": len(chunks),
            spec.items_key: records,
            "unmatched_evidence_count": sum(r["unmatched_evidence_count"] for r in records),
        }
    return results


def extract_from_document(spec: ExtractorSpec, client, model: str, document: dict, source_url: str,
                          country: str, sector: str = "Livestock", snippet: str = "",
                          reporter: Optional[Reporter] = None, extra_terms: Optional[list[str]] = None) -> dict:
    """extract_categories() for a single category."""
    return extract_categories([spec], client, model, document, source_url, country, sector, snippet,
                              reporter, extra_terms)[spec.category]


def extract_source(spec: ExtractorSpec, client, model: str, source_url: str, country: str,
                   sector: str = "Livestock", snippet: str = "", local_file: Optional[Path] = None,
                   reporter: Optional[Reporter] = None) -> dict:
    """Read one source (no cache) and extract from it; used for single documents."""
    document = read_document(source_url, local_file)
    document["content_hash"] = content_hash(document["pages"])
    return extract_from_document(spec, client, model, document, source_url, country, sector, snippet, reporter)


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


def _cache_file(spec: ExtractorSpec, version: str, workspace: Workspace, model: str, sector: str, doc_hash: str) -> Path:
    key = hashlib.sha256(f"{version}|{model}|{workspace.country}|{sector}|{doc_hash}".encode()).hexdigest()
    return workspace.extraction_cache_dir / spec.category.lower() / f"{key}.json"


def _with_url(result: dict, url: str) -> dict:
    """A cached result for the same content found at another URL, pointed at this URL."""
    result = json.loads(json.dumps(result))
    result["source_url"] = url
    for record in result.get("organizations", []) + result.get("projects", []) + result.get("tools", []):
        for item in record.get("evidence", []):
            item["source_url"] = url
    return result


def _summary(spec: ExtractorSpec, result: dict) -> str:
    if result.get("duplicate_of"):
        return f"same content as {result['duplicate_of']}; not read again"
    records = result[spec.items_key]
    direct = sum(1 for r in records if r.get("relevance") == "direct")
    evidence = sum(len(r.get("evidence", [])) for r in records)
    usage = result.get("llm_usage") or {}
    pages = f"pages {result['pages_sent']}/{result['pages_total']}; " if result.get("pages_total") else ""
    shared = f" (one read with {' + '.join(result['read_with'])})" if result.get("read_with") else ""
    tokens = f"; tokens {usage.get('tokens_total', 0):,}{shared}" if usage else ""
    return (f"{len(records)} {spec.items_key} ({direct} direct); {pages}evidence: {evidence}; "
            f"quotes not found: {result['unmatched_evidence_count']}{tokens}")


@dataclass
class CategoryRun:
    """One category's share of a step 2 run.

    rows: its triaged source list, best first. output: its extractions file. limit: most new
    sources to read. stop_when(results): True once enough has been found (e.g. the target
    number of entities). progress(results): how many entities so far; with stale_after, the
    category stops once that many newly read documents in a row add none (diminishing
    returns). results, stopped and the counts are filled in while the run goes.
    """

    spec: ExtractorSpec
    rows: list[dict]
    output: Path
    limit: Optional[int] = None
    stop_when: Optional[Callable[[list[dict]], bool]] = None
    progress: Optional[Callable[[list[dict]], int]] = None
    stale_after: Optional[int] = None
    results: list[dict] = dc_field(default_factory=list)
    todo: list[dict] = dc_field(default_factory=list)
    stopped: bool = False
    best: int = 0     # most entities seen so far (progress)
    stale: int = 0    # documents in a row that added none

    @property
    def category(self) -> str:
        return self.spec.category


def _prepare(run: CategoryRun, reporter: Reporter) -> None:
    """Load the category's earlier results and decide which sources it still needs."""
    existing = load_results(run.output)
    done = {r["source_url"] for r in existing if "error" not in r}
    todo = [row for row in run.rows if row["url"].strip() not in done]
    retry_urls = {row["url"].strip() for row in todo}
    # Keep every earlier success, and earlier failures that are not being retried now.
    run.results = [r for r in existing if "error" not in r or r["source_url"] not in retry_urls]
    already = len(run.rows) - len(todo)
    run.todo = todo[:run.limit] if run.limit is not None else todo
    run.best = run.progress(run.results) if run.progress else 0
    if run.stop_when and run.stop_when(run.results):
        run.stopped, run.todo = True, []
        reporter.log(f"{run.category}: target already reached by {already} extracted source(s); nothing to read")
        return
    reporter.log(f"{run.category}: {len(run.todo)} source(s) to read"
                 + (f", {already} already extracted" if already else ""))


def _document_queue(runs: list[CategoryRun]) -> list[tuple[str, dict[str, dict]]]:
    """Every document to read, as (url, {category: source row}), best first.

    The categories' lists are interleaved by rank (1st of each, then 2nd of each, ...), so
    each category gets its best sources early, and a URL that several categories want
    appears once, carrying all of them.
    """
    queue: dict[str, dict[str, dict]] = {}
    for rank in range(max((len(run.todo) for run in runs), default=0)):
        for run in runs:
            if rank < len(run.todo):
                row = run.todo[rank]
                queue.setdefault(row["url"].strip(), {})[run.category] = row
    return list(queue.items())


def run_extractions(
    runs: list[CategoryRun],
    workspace: Workspace,
    *,
    sector: Optional[str] = None,
    model: Optional[str] = None,
    workers: int = 3,
    use_cache: bool = True,
    extra_terms: Optional[list[str]] = None,
    reporter: Optional[Reporter] = None,
) -> dict[str, list[dict]]:
    """Step 2 for several categories at once. Returns {category: every result in its file}.

    Each document is fetched once and read once for all the categories that want it.
    Token-saving rules, none of which weakens the evidence checks:
    - Each document is fetched and parsed once per country (text cache by content hash).
    - Sources a category already extracted in this workspace are skipped; failed ones are
      retried.
    - A document whose content a category already read under another URL is recorded as a
      duplicate of it, with no model call.
    - A category result another session of the country produced with the same prompt,
      model, sector and settings is copied from the extraction cache (keyed by content).
    - Long documents: only the relevant pages are sent (select_pages).
    - limit caps each category's new sources; once a category's stop_when is met, it is
      dropped from the documents still waiting (a document nobody needs is not read).
    Up to `workers` documents are read at once; the chunks of a long one are also sent in
    parallel; common.llm caps the total number of Gemini calls in flight. Results are saved
    after every document.
    """
    reporter = reporter or Reporter()
    model = model or gemini_model()
    by_category = {run.category: run for run in runs}
    for run in runs:
        _prepare(run, reporter)
    queue = _document_queue(runs)
    if not queue:
        return {run.category: run.results for run in runs}
    shared = sum(1 for _, wanted in queue if len(wanted) > 1)
    if shared:
        reporter.log(f"{shared} document(s) are wanted by more than one category; each is read once for all of them")

    client = get_client()  # created once here, then shared by the worker threads
    versions = {run.category: run.spec.version for run in runs}  # reads source code: once per run
    claim_lock = threading.Lock()
    # Hosts that refused us (401/403) this run: their other pages are not requested again.
    # We don't try to get around a refusal; the site has said no to automated access.
    blocked_hosts: set[str] = set()
    # Per category: content hash -> URL holding it, so the same content is only read once.
    claimed = {run.category: {r["content_hash"]: r["source_url"] for r in run.results
                              if r.get("content_hash") and "error" not in r} for run in runs}

    def work(url: str, wanted: dict[str, dict]) -> dict[str, dict]:
        """Read one document for the categories in wanted; never raises."""
        first_row = next(iter(wanted.values()))
        row_sector = sector or first_row.get("sector", "").strip() or "Livestock"
        snippet = next((r.get("snippet", "").strip() for r in wanted.values() if r.get("snippet", "").strip()), "")
        with use_reporter(reporter), document_usage() as usage:
            host = urlparse(url).netloc.lower()
            with claim_lock:
                blocked_before = host in blocked_hosts
            try:
                local_file = next((resolve_local_path(workspace.country, r.get("local_path", "").strip())
                                   for r in wanted.values() if r.get("local_path", "").strip()), None)
                if blocked_before and not (local_file or _cached_text_exists(workspace, url)):
                    raise BlockedBySite(f"{host} refused automated access earlier in this run; not requested again.")
                document = load_document(workspace, url, local_file, use_cache)
            except Exception as error:  # one bad document must never stop the run
                if isinstance(error, httpx.HTTPStatusError) and error.response.status_code in BLOCKED_CODES:
                    with claim_lock:
                        blocked_hosts.add(host)
                    error = BlockedBySite(f"{host} refused automated access (HTTP {error.response.status_code}). "
                                          "Check the donor's registry data, or add the document by hand.")
                return {category: {"source_url": url, "error": f"{type(error).__name__}: {error}",
                                   **({"blocked": True} if isinstance(error, BlockedBySite) else {})}
                        for category in wanted}
            doc_hash = document["content_hash"]

            results: dict[str, dict] = {}
            to_read: list[ExtractorSpec] = []
            for category in wanted:
                spec = by_category[category].spec
                with claim_lock:
                    first = claimed[category].setdefault(doc_hash, url)
                if first != url:
                    reporter.add("documents_duplicate")
                    results[category] = {"source_url": url, "duplicate_of": first,
                                         "document_title": document["title"], "document_kind": document["kind"],
                                         "content_hash": doc_hash, spec.items_key: [], "unmatched_evidence_count": 0}
                    continue
                cache = _cache_file(spec, versions[category], workspace, model, row_sector, doc_hash)
                if use_cache and cache.exists():
                    reporter.add("documents_cached")
                    results[category] = _with_url(json.loads(cache.read_text(encoding="utf-8")), url)
                    continue
                to_read.append(spec)
            if not to_read:
                return results

            def abandon() -> bool:
                return reporter.cancelled() or all(by_category[spec.category].stopped for spec in to_read)

            try:
                extracted = extract_categories(to_read, client, model, document, url, workspace.country,
                                               row_sector, snippet, reporter, extra_terms, abandon)
            except DocumentSkipped:
                with claim_lock:
                    for spec in to_read:
                        claimed[spec.category].pop(doc_hash, None)
                for spec in to_read:
                    results[spec.category] = {"source_url": url, "skipped": True}
                return results
            except Exception as error:
                with claim_lock:
                    for spec in to_read:
                        claimed[spec.category].pop(doc_hash, None)  # let another URL with this content try
                for spec in to_read:
                    results[spec.category] = {"source_url": url, "content_hash": doc_hash,
                                              "error": f"{type(error).__name__}: {error}"}
                return results

            read_together = [spec.category for spec in to_read]
            for spec in to_read:
                result = extracted[spec.category]
                # The tokens are those of the shared call; read_with names the categories sharing them.
                result["llm_usage"] = dict(usage)
                if len(read_together) > 1:
                    result["read_with"] = read_together
                cache = _cache_file(spec, versions[spec.category], workspace, model, row_sector, doc_hash)
                cache.parent.mkdir(parents=True, exist_ok=True)
                cache.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
                results[spec.category] = result
            return results

    def record(url: str, results: dict[str, dict]) -> None:
        """Store one document's results in each category's file and update the counters."""
        if any(r.get("skipped") for r in results.values()):
            reporter.add("documents_skipped")
            reporter.log(f"  {url}\n    abandoned part-way: its categories no longer need it")
            results = {c: r for c, r in results.items() if not r.get("skipped")}
            if not results:
                return
        succeeded = [r for r in results.values() if "error" not in r]
        if succeeded:
            reporter.add("documents_processed")
            reporter.add("pages_total", succeeded[0].get("pages_total", 0))
            reporter.add("pages_sent", succeeded[0].get("pages_sent", 0))
        else:
            first = next(iter(results.values()))
            reporter.add("documents_blocked" if first.get("blocked") else "documents_failed")
            reporter.failure(url, first["error"])
        for category, result in results.items():
            run = by_category[category]
            run.results = [r for r in run.results if r["source_url"] != url] + [result]
            _save(run.results, run.output, single=False)
            if "error" not in result:
                reporter.add("quotes_not_found", result["unmatched_evidence_count"])
                reporter.log(f"  [{category}] {url}\n    {_summary(run.spec, result)}")
            if not run.stopped and run.stop_when and run.stop_when(run.results):
                run.stopped = True
                reporter.log(f"  {category}: target reached; its remaining sources will not be read.")
            # Failures and duplicates weren't actually read, so they say nothing about returns.
            if (not run.stopped and run.progress and run.stale_after
                    and "error" not in result and not result.get("duplicate_of")):
                found = run.progress(run.results)
                run.stale = 0 if found > run.best else run.stale + 1
                run.best = max(run.best, found)
                if run.stale >= run.stale_after:
                    run.stopped = True
                    reporter.add("categories_stopped_early")
                    reporter.log(f"  {category}: the last {run.stale} documents added nothing new "
                                 f"({found} found); its remaining sources will not be read.")

    def next_document() -> Optional[tuple[str, dict[str, dict]]]:
        """The next queued document that a category still needs (stopped ones dropped)."""
        while queue and not reporter.cancelled():
            url, wanted = queue.pop(0)
            wanted = {c: row for c, row in wanted.items() if not by_category[c].stopped}
            if wanted:
                return url, wanted
        return None

    running: dict = {}
    workers = max(1, workers)
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="document") as pool:
        # Keep at most `workers` documents in flight, so stopping early wastes little.
        def submit_next() -> None:
            item = next_document()
            if item is not None:
                running[pool.submit(work, *item)] = item[0]

        for _ in range(workers):
            submit_next()
        while running:
            finished, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in finished:
                url = running.pop(future)
                record(url, future.result())
                submit_next()
    if reporter.cancelled():
        reporter.log("  Stop requested; not starting more sources.")
    return {run.category: run.results for run in runs}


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
    extra_terms: Optional[list[str]] = None,
    reporter: Optional[Reporter] = None,
) -> list[dict]:
    """Step 2 for one category (the command-line scripts); see run_extractions."""
    if rows is None:
        rows = read_csv_sources(workspace.source_list(spec.category))
    run = CategoryRun(spec, rows, output or workspace.extractions_file(spec.category), limit, stop_when)
    return run_extractions([run], workspace, sector=sector, model=model, workers=workers,
                           use_cache=use_cache, extra_terms=extra_terms, reporter=reporter)[spec.category]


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
