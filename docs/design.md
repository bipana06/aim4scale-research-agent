# AIM for Scale Country Research Agent — Design

Follows the project specification: search-driven research that produces three research sheets,
with user-provided documents going through the same workflow.

## Workflow

```
 Input: country + Innovation Package
        │
 1. SEARCH ── starting sources (World Bank, FAO, IFAD, ADB, ILRI, WOAH), then a broad
        │     search including government sites; triage narrows to relevant links
        │        ── review point: aim4scale sources / exclude / include
 2. READ ──── download webpages and PDFs            ◄── aim4scale add-document (user files)
        │
 3. EXTRACT ─ findings per document: field, value, exact quote, page
        │
 4. VERIFY ── quote check, duplicate merge, cross-source agreement and conflicts
        │
 5. PRODUCE ─ summary from checked findings, then the Excel workbook
```

Code controls the steps; the model only works inside a step. Each step is a separate command,
so results can be reviewed and a step re-run without repeating the others.

## Research rules

- Search broadly, then narrow to livestock findings in the country.
- Prioritize government, official organization, development bank and UN sources.
- Every finding carries a direct link and a quote from that source.
- Nothing is invented. Missing values appear as `Not found`.

Search result URLs are read from the search tool's results, never from the model's text, so a
link cannot be made up. Web and document text is passed to the model as data, not instructions.

## Models

The pipeline talks to models only through `llm.py`, which picks a provider module from the model
name (`AIM4SCALE_MODEL` or `--model`). Each provider offers the same three functions:
`check_credentials`, `structured` and `web_search`, and raises only `LLMError`.

| | Claude (`providers/claude.py`) | Gemini (`providers/gemini.py`) |
|---|---|---|
| Access | Anthropic API key | Vertex AI service account |
| Structured replies | JSON schema output | `response_schema` |
| Web search | Server web search tool, restricted to a site, capped per pass | Google Search grounding; `site:` queries, off-site results filtered out, no cap |
| Safety refusals | Automatic retry on a fallback model | Reported as a failure |

Choosing between them is meant to be settled by `aim4scale score` on the Tajikistan answer key.

## Verification labels

| Label | Meaning |
|---|---|
| `verified` | The quote was found in the stored document |
| `corroborated` | Verified, and two or more documents give the same value |
| `unverified` | The quote was not found; shown as `[Requires verification]` |
| conflict flag | Verified sources disagree on status, dates or financing; shown as `[Sources disagree]` |

The quote check confirms a passage exists. It does not confirm the passage supports the value;
that needs a model check, which is not built yet.

## Output

`Research (<Country>).xlsx`, in the layout of the team's existing workbooks:
- **Organizations** and **Projects Being Implemented**, with sources and a Gaps column.
- **Summary**: themes with evidence kept apart from interpretation, plus a coverage table of
  package activities against projects (Gap / Covered / Possible overlap).
- **Sources**: every link, including failed and excluded ones, so failures stay visible.

## Storage

Database: SQLite now, written with SQLAlchemy so it can move to Postgres.

| Table | Holds | Kept |
|---|---|---|
| `documents` | Links, status, download metadata | Permanently |
| files in `data/documents/` | Downloaded content and page text | 90 days (`aim4scale purge`) |
| `entities` | One row per organization or project | Permanently |
| `claims` | Findings with quotes and verification | Permanently |
| `runs` | One per country and package, with the summary | Permanently |

## Evaluation

`aim4scale score` compares results to `evals/tajikistan_livestock.yaml`, transcribed from the human
workbook: recall of the 10 projects, and accuracy of status, dates and financing. That set is
accurate but not exhaustive, so extra projects are reviewed by hand rather than counted wrong.
Cambodia is the planned held-out test once its workbook can be exported.

## Open questions

- Confirm the three sheets are Organizations, Projects and Summary.
- Is "digital assessment" a separate report from the country assessment?
- Confirm the 90-day document retention.
- Spec workflow steps 5–7 are still blank.

## Not built yet

- Model check that a quote supports its value.
- Asking questions of the research database in chat.
- Direct donor database connectors, if search misses projects.
- Separate tables for relationships; funders and implementers are multi-value project fields.
