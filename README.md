# Livestock Sector Research Agent (backend)

Goal: given a country and a sector, research and produce three sheets, each cell traceable to a source:

1. **Organizations**
2. **Projects**
3. **Digital** (infrastructure, services, advisories)

This is a fixed pipeline with LLM steps (Gemini on Vertex AI), not a free-roaming agent. Each step reads the previous step's output, so every stage can be checked.

## Folder structure

```
aim4scale-research-agent/
  credentials/              # service-account key (git-ignored)
  backend/
    .env                    # settings and keys (never commit; copy .env.example)
    requirements.txt
    common/
      paths.py              # every folder location
      env.py                # loads backend/.env
      llm.py                # Gemini via Vertex AI
      search.py             # cached search (SerpAPI)
    src/
      country_profile.py    # step 0
      source_discovery.py   # step 1
      source_triage.py      # step 1.5: score sources, pick which to read
      read_document.py      # step 2: read sources, extract organizations
      merge_organizations.py # step 3: one row per organization
      extract_projects.py   # step 2 (projects): read sources, extract projects
      merge_projects.py     # step 3 (projects): one row per project
      extract_digital.py    # step 2 (digital): read sources, extract digital tools
      merge_digital.py      # step 3 (digital): one row per tool
      export_sheets.py      # step 4: one Excel workbook with all sheets
      pipeline.py           # steps 0-4 in one call (used by the app; also a command)
    tests/                  # pytest, no network: search and Gemini are faked
    data/                   # generated, not committed
      cache/search/         # shared by all countries
      countries/<Country>/  # everything for one country
        profile_<sector>.json
        sources/            # step 1 source lists, step 1.5 triaged lists
        downloads/          # step 1 PDFs
        runs/               # step 1 run logs
        extractions/        # step 2 results
        merged/             # step 3 results
        <Country>_research.xlsx # step 4 workbook
        cache/extractions/  # step 2 results per document, reused across sessions
        sessions/<id>/      # an app session: its own sources/, extractions/, merged/, runs/
  frontend/                 # later
```

## One-time setup

Works with Python 3.9 to 3.12+ (3.12 recommended; tested on 3.9.6 and 3.12.11). From the project folder:

```
python3.12 -m venv venv            # or: uv venv --python 3.12 venv
source venv/bin/activate           # Windows: venv\Scripts\activate
pip install -r backend/requirements.txt
cp backend/.env.example backend/.env    # then fill it in
```

`backend/requirements.txt` gives minimum versions, so a newer Python gets newer libraries.
For the exact versions this project was tested with, install `backend/requirements-lock.txt`
instead. No Python? `uv` (https://docs.astral.sh/uv/) installs one: `uv venv --python 3.12 venv`.

Put the service-account key in `credentials/` and point `GOOGLE_APPLICATION_CREDENTIALS` at it
(`credentials/<file>.json`; relative paths are read from the project folder). Set `GEMINI_MODEL`
to a model your Vertex project can use. Optional settings:

- `GEMINI_TRIAGE_MODEL` (default `gemini-3.1-flash-lite`, falls back to `GEMINI_MODEL`): triage only
- `GEMINI_FAST_MODEL` (default `gemini-3-flash-preview`): web research, which checks every organization, project and digital tool on its own pages (`src/web_research.py`; one call per candidate, at most 80 candidates per sheet and run)
  reads titles and snippets, so a flash-lite model is enough and far cheaper.
- `GEMINI_THINKING_BUDGET`: caps hidden reasoning tokens per extraction call. Unset by default: in
  a test on a 34-page project document a cap of 1024 saved 25% of tokens but found 20 instead of 27
  organizations, so only set it if the evaluation (below) shows quality holds.
- `DOCUMENT_RETENTION_DAYS` (default 15): how long downloaded PDFs are kept.
- `GEMINI_MAX_CONCURRENT_CALLS` (default 6): most Gemini requests in flight at once, across all
  jobs, documents and chunks. Rate-limit responses (429) are retried with backoff; lower this if
  runs log many of them.
- `SERPAPI_MAX_CONCURRENT` (default 4): searches run at once during discovery (speed only).
- `WEB_SEARCHES_PER_SHEET` (default 25; 0 = none): most new SerpAPI searches web research runs per sheet. Each candidate is read first from free pages (discovery pages that name it, its own website and its country and contact pages, the page a search question cited); it is searched only if none of those shows it in the country. Cached searches are free. With web research, discovery runs in quick mode unless another mode than standard is chosen. A new country uses roughly 30 discovery searches plus at most 25 per sheet; a repeat run mostly reads the cache.
- `IATI_API_KEY`: a free IATI Datastore v3 key (https://developer.iatistandard.org/). With it,
  Projects research also takes projects from the IATI registry (ADB, IFAD, FAO, UNDP and most
  donors publish there). Without it, only the World Bank registry is used.

### Project registries

When Projects is researched, the pipeline first asks donors' official registries
(`src/project_registries.py`): the World Bank Projects API (public) and, with a key, the IATI
Datastore. Registry projects cost no Gemini tokens, count toward the Projects target, and merge
with projects found in documents (matched by donor ID, then name). Each field cites the
registry record and is badged "registry record" in the evidence panel. A project counts only if
it is for the country and tagged with the sector (direct) or names it in its title (indirect).

Sites that refuse automated access (HTTP 401/403, e.g. some donor project pages) are labelled
"blocked" in the Sources tab and not requested again during the run. The reader does not try
to get around a refusal; the same projects usually come through the registries.

## Run the app

Needs Python 3.9+ (setup above) and Node.js 18+ (https://nodejs.org) for the web interface.

**First time**, build the web interface:

```
cd frontend
npm install
npm run build
```

**Every time**, start the backend; it also serves the built interface:

```
cd backend
../venv/bin/uvicorn app.main:app --port 8000      # Windows: ..\venv\Scripts\uvicorn app.main:app --port 8000
```

Open http://localhost:8000. (API docs: http://localhost:8000/docs.) Rebuild with `npm run build`
after pulling frontend changes.

**Working on the interface**: run the backend as above and, in a second terminal,
`cd frontend && npm run dev`, then open http://localhost:5173. Changes reload instantly; `/api`
calls are forwarded to the backend on port 8000 (`API_TARGET=http://localhost:8001 npm run dev`
for another port).

What the interface does:
- **New research**: country (pick a researched one or type a new one), sector, categories,
  target entries, search breadth, known organizations, instructions; advanced: document cap
  and keeping PDF copies.
- **Workspace**: live progress (steps, sources found and read, failures, PDFs, tokens), the
  research chat (follow-up research such as "find more government organizations"), and
  tabs for Organizations, Projects, Digital Systems and Sources.
- **Editable tables**: click a cell to edit; edited cells are yellow with the extracted value on
  hover and a revert button; rows you add are blue; grey columns come from evidence and can't
  be edited. Each row's quotes (with page, link, and "not found" / "may not be about this
  entry" flags) open under it, and you can attach evidence. Deleted rows can be restored.
- **Export to Excel** downloads the current, edited tables.
- **History** on the left reopens any earlier session.

## Run everything at once

```
python src/pipeline.py --country Cambodia --categories Organizations --target 10
python src/pipeline.py --country Cambodia --categories Organizations,Projects,Digital --session my-run --download-pdfs
```

Runs steps 0 to 4 in order. `--target` is the number of entities wanted per category: step 2
reads triaged sources best first and stops once the merged results reach it (`--max-sources`,
default 25, caps the documents read per category). `--session NAME` keeps the results in
`sessions/NAME/` instead of the country folder. `--instructions "..."` steers triage,
`--seed-orgs` adds organization lookups, `--mode` sets search breadth, `--skip-discovery`
reuses the existing source lists. With `--download-pdfs`, only PDFs triage picked to read are
downloaded. Rerunning in the same workspace only searches, scores and reads what is new.

## Local app: API

Start it from `backend/` (first time: `pip install -r backend/requirements.txt`):

```
../venv/bin/uvicorn app.main:app --port 8000
```

Interactive docs with every request and response schema: http://localhost:8000/docs. Data goes
to `backend/data/app.db` (set `APP_DB_PATH` to use another file). Don't use `--reload` while
research runs: a restart stops the job (it is then marked failed and can be started again
without re-reading documents). At startup, downloaded files older than the retention period
are deleted.

| Method | Path | What it does |
|---|---|---|
| GET | `/api/options` | Countries (researched before), sectors, categories, modes, form defaults |
| POST | `/api/sessions` | Create a session and start its research job (`start: false` to only create it) |
| GET | `/api/sessions` | Research history, newest first, with row counts and last job status |
| GET | `/api/sessions/{id}` | Session, its latest job and row counts per category |
| GET / POST | `/api/sessions/{id}/messages` | Chat history / send an instruction (starts follow-up research unless `start_research: false`) |
| POST | `/api/sessions/{id}/jobs` | Follow-up research: `additional_entries`, `categories`, `instructions`, `extra_queries`, `seed_orgs` |
| GET | `/api/sessions/{id}/jobs` | All jobs of a session |
| GET | `/api/jobs/{job_id}` | Status, steps, counters, failures, files and log; poll every 2 s while running |
| POST | `/api/jobs/{job_id}/cancel` | Stop after the documents being read; results so far are kept |
| GET / POST | `/api/sessions/{id}/records/{category}` | A results table / add a row by hand (with optional evidence) |
| PATCH | `/api/records/{record_id}` | Edit cells: `{"values": {"Column": "new value"}}` |
| POST | `/api/records/{record_id}/revert` | Undo one cell's edit: `{"column": "..."}` |
| POST | `/api/records/{record_id}/evidence` | Attach evidence (each item needs a `source_url`) |
| DELETE | `/api/records/{record_id}` | Delete a row (soft; `POST .../restore` brings it back) |
| GET | `/api/records/{record_id}/history` | Every manual change to the row |
| GET | `/api/sessions/{id}/export` | Build and download the workbook from the current tables |
| GET | `/api/sessions/{id}/documents` | Every source: triage decision, read/failed/not read, downloaded file and expiry |
| POST | `/api/maintenance/cleanup` | Delete expired downloads (`days`, `dry_run`); results are never deleted |

How results are kept honest:
- A row's extracted data and evidence change only when research runs; evidence is only ever added.
- Your edits are stored per column, always win over re-runs, and the row shows the extracted
  value each edit replaced (`edited`). Sources and quote counts can't be edited; attach evidence.
- Deleted rows stay deleted after re-runs; every change is in the row's history.
- The workbook exports the edited tables with a Manual changes column, plus Summary and Sources.

Follow-up research reuses the session: only new sources are triaged and read, entities already
found are matched rather than duplicated, and the target becomes "found so far + N more". For
now a chat message is used as the triage focus and as one web search; turning messages into
targeted searches, verification and edits with Gemini comes in the chat stage.

Code: `app/routes.py` (endpoints), `app/schemas.py` (request/response models),
`app/services/` (sessions, research, jobs, records, export, documents), `app/db.py` (SQLite).

## Run steps

Run from `backend/`. Paths don't depend on the current folder, so other folders work too.

**Step 0. Build the country profile (once per country and sector)**

```
python src/country_profile.py --country Tajikistan --sector Livestock
```

Output: `data/countries/Tajikistan/profile_livestock.json` with government agencies and acronyms, government domains, languages, local-language sector terms, the frontline animal health worker term, key donors and known organizations. It also lists `needs_review` fields.

Open the file and correct anything wrong before step 1. Use `--refresh` to rebuild it.

**Step 1. Discover sources (once per category)**

```
python src/source_discovery.py --country Tajikistan --category Organizations --download-pdfs
python src/source_discovery.py --country Tajikistan --category Projects --download-pdfs
python src/source_discovery.py --country Tajikistan --category Digital --download-pdfs
```

Categories: `Organizations`, `Projects`, `Digital`, `Policy` (optional). Modes: `--mode quick | standard | comprehensive`.

Optional flags:

- `--seed-orgs "AVSF,CelAgrid"` looks up named organizations directly (Organizations only).
- `--download-pdfs` downloads discovered PDFs to `data/countries/<Country>/downloads/`; step 2 then reads them from disk.
- `--no-cache` ignores cached searches.
- `--profile path.json` uses a specific profile file.
- `--output path.csv` overrides the output location.

Output:

- `data/countries/<Country>/sources/<category>_sources.csv` and `.json`: one row per unique URL, with title, snippet, domain, provisional domain type, `source_tier` (primary or secondary), whether it is a PDF, search position, matched queries, date clues and `local_path` (relative to the country folder).
- `data/countries/<Country>/runs/<timestamp>_<category>.json`: the queries used and run parameters.
- `data/cache/search/`: cached search results, so reruns do not spend search credits.

Notes: domain types and search position are clues, not verified classifications or relevance scores. Dates inferred from snippets must be checked at the source.

**Step 1.5. Triage: pick which sources to read**

```
python src/source_triage.py --country Tajikistan --category Organizations
python src/source_triage.py --country Tajikistan --category Projects --top 30
```

Scores every source 0-3 from its title, snippet and domain only (no document is opened), about
40 sources per Gemini call, with a one-line reason. Writes `sources/<category>_triaged.csv`
(+ `.json`): the same rows, best first, plus `triage_rank`, `triage_score`, `triage_label`,
`triage_reason` and `read` (yes/no). By default score 2 or 3 is marked to read (`--min-score`);
`--top N` marks the best N instead. `--focus "..."` adds the researcher's focus to the scoring prompt. Rows triage couldn't score are kept and marked to read.
Rerunning only scores new rows (`--rescore` scores all again). The cheaper model is usually
enough: `--model gemini-3.1-flash-lite`. You can edit the `read` column by hand.

**Step 2. Read sources and extract organizations**

```
python src/read_document.py --country Tajikistan --limit 10            # best 10 Organizations sources
python src/read_document.py --country Tajikistan --category Projects   # read another source list
```

Reads `sources/<category>_triaged.csv` when triage has run (skipping rows marked `read = no`,
best first), otherwise `sources/<category>_sources.csv`. Uses downloaded PDFs when `local_path` points to one, and
writes `extractions/<category>_extractions.json`, saving after every source. One Gemini call per
source for most documents.

Shared by all three extractors (`read_document.run_extraction`):
- Sources already extracted in the output file are skipped; failed ones are retried. `--limit`
  caps how many new sources are read.
- Each document's result is cached in `cache/extractions/`, keyed by URL, sector, model and a
  fingerprint of the prompt and schema, so another session (or a rerun) never pays twice for the
  same document, and editing a prompt automatically invalidates old results (`--no-cache` to
  force a re-read).
- `--workers` (default 3) documents are read at once; Gemini rate limits and server errors are
  retried with backoff. A failed document (403, scanned PDF without a text layer, bad output)
  is recorded with its error and the run continues.

**Step 3. Merge organizations across documents**

```
python src/merge_organizations.py --country Tajikistan
```

Writes `merged/organizations.json` and `merged/organizations.csv`.

**Projects: steps 2 and 3**

```
python src/source_triage.py --country Tajikistan --category Projects
python src/extract_projects.py --country Tajikistan --limit 5
python src/merge_projects.py --country Tajikistan
```

`extract_projects.py` reads `sources/projects_triaged.csv` (or `projects_sources.csv`) with the
same reading and quote checking as step 2, and writes `extractions/projects.json`. Each project
has separate fields for ID, funders, implementers, status (with the date it refers to), approval,
start and end dates, financing, locations, components and digital elements; every quote names the
field it supports. Project documents are long, so a source can take several Gemini calls.

`merge_projects.py` matches projects by donor ID (World Bank P-numbers, ADB and IFAD IDs), then
by name and acronym, never merging two different IDs. Where documents disagree on dates or
financing it keeps every value with its source number (`2030 [1] | 2029-12 [2]`) and names the
field in the Conflicts column. Status is listed with its date, latest first. Writes
`merged/projects.json` and `merged/projects.csv` (Category, Project, Project ID, Approval date,
Start date, End date, Status, Financing, Activities, Digital elements, Locations, Funders,
Implementers, Conflicts, Sources).

**Digital: steps 2 and 3**

```
python src/source_triage.py --country Tajikistan --category Digital
python src/extract_digital.py --country Tajikistan --limit 5
python src/merge_digital.py --country Tajikistan
```

`extract_digital.py` reads `sources/digital_triaged.csv` (or `digital_sources.csv`) and writes
`extractions/digital.json`: one record per digital tool (app, SMS or hotline service, government
information system, platform, payments, sensors) with type, what it does, users, operator,
funders, linked projects, status (with the date it refers to), launch date, scale as stated,
locations and website; every quote names the field it supports.

`merge_digital.py` matches tools by name and acronym, keeps differing launch dates or scale
figures side by side with their source numbers, and also adds the digital systems found inside
project documents (`digital_elements` in `extractions/projects.json`), marked `from project`
with the project linked (`--no-project-elements` leaves them out). Writes `merged/digital.json`
and `merged/digital.csv` (Type, Name, What it does, Users, Operator, Funders / partners, Linked
projects, Status, Launch date, Scale, Locations, Website, Origin, Conflicts, Sources).

**Step 4. Export to Excel**

```
python src/export_sheets.py --country Tajikistan
```

Writes `data/countries/<Country>/<Country>_research.xlsx` from whichever `merged/*.json` files
exist (no Gemini calls). Tabs: Organizations, Projects and Digital (same columns as the CSVs),
Conflicts (every differing value with its source), Needs review (quotes not found, no evidence,
conflicts, tools only seen in project documents), Evidence (every quote with its field, page and
a clickable source link) and About. Close the file in Excel before rerunning.

## Status

**Done**

- Shared helpers: paths, Gemini via Vertex AI, cached paginated search.
- Step 0: auto-generated, editable country profile (no manual config needed for a new country).
- Step 1: source discovery with a profile-driven query plan, round-robin themes, category-specific ranking, donor-database queries for Projects, local-language queries, seed organizations, de-duplication, optional PDF download and run logs.
- Step 1.5: triage that scores sources from title and snippet and marks which to read.
- Output sheet schemas defined (Organizations, Projects, Digital).

**Not done**

- Gap filling and evaluation against a finished sheet.
- Tavily as an alternative search provider (a separate script exists and should be merged behind `common/search.py`).

## Next steps (in order)
1. **`fetch_content.py`:** download pages and PDFs, extract text (OCR fallback for scans), detect language, translate if needed and flag machine translation. Cache by URL hash. Output `data/downloads` and a text store.
2. **`extract_records.py`:** the core step. Gemini extracts records into the three sheet schemas as strict JSON, with an exact supporting quote per field and "Not stated" when absent. Add the extra fields found useful: locations, funder, size, GDAHP-type government collaboration, source date, evidence quote, confidence.
3. **`verify_records.py`:** check that each quote exists in the source text, validate emails, phone numbers and budgets by pattern, and drop or flag anything unconfirmed.
4. **`merge_records.py`:** merge aliases (for example LDC-CelAgrid and CelAgrid), link projects to implementers and funders, and keep conflicting values side by side with their sources.
5. **`fill_gaps.py`:** run targeted searches for empty fields (for example "WCS Cambodia country director") with a loop limit, then re-extract.
6. **`export_sheets.py`:** done (Excel). Google Sheets output could be added later.
7. **`evaluate.py`:** score the pipeline against your finished Cambodia sheets (coverage, wrong facts, missing contacts). Use this to tune prompts.
8. **`run_pipeline.py`:** run steps 0 to 8 for a country and sector in one command, with a human review pause before export.
9. **`draft_report.py` (optional):** build a report from verified rows only, in the structure you used for Cambodia.
10. **API and frontend:** add `backend/api/` (FastAPI) to start runs and read results, then a frontend (Streamlit first, a web app if colleagues need it).

## Efficiency and token use

Every Gemini call's tokens (input, output, thinking, cached) are counted per job, per step
(`tokens_triage`, `tokens_extract`, ...) and per document (`llm_usage` in the extraction files);
the job status and the pipeline's summary show them.

How reading is kept cheap without weakening evidence:
- Each document is fetched and parsed once per country (`cache/text/`, keyed by a hash of its
  text), whatever category or session reads it. The same document under another URL or file
  name is recognized by that hash and recorded as a duplicate, with no model call.
- A document that several categories want in the same run (e.g. a project report in both the
  Projects and Digital lists) is read once: one call per chunk with one section of instructions
  and one output list per category. The document comes first in the prompt and the
  instructions last, as Google recommends for long inputs.
- Extraction results are cached by content too (per category), so another session reuses them.

How runs are kept fast:
- Documents from all categories share one queue (best sources of each category first) and are
  read `workers` at a time; the chunks of a long document are sent in parallel. Once a category
  reaches its target, or 5 documents in a row (`stale_after`) add nothing new to it, it is
  dropped from the documents still waiting, and a document being read only for finished
  categories is abandoned before its next chunk. Registry projects don't count toward the
  Projects target, so project documents are still read for their details.
- Each Gemini call waits at most `GEMINI_TIMEOUT_SECONDS` (default 240) and is retried once;
  a call that never answers can no longer stall a job.
- Discovery runs its searches in parallel (`SERPAPI_MAX_CONCURRENT`) and merges them in plan
  order, so results are the same as running them one by one.
- All Gemini calls in the process share one limit (`GEMINI_MAX_CONCURRENT_CALLS`), so parallel
  reading doesn't flood the API; rate-limit (429) and server errors are retried with
  exponential backoff and jitter.
- Long documents (over 60k characters): only pages with sector terms (plus category terms) and
  their neighbours, plus the first two pages, are sent; local-language terms from the profile
  count. Quotes are still checked against the whole document.
- Text is sent in chunks of about 40k characters (~10k tokens). The earlier 80k chunks failed
  repeatedly on a long project document and bury mid-chunk content.
- Triage uses a flash-lite model; login-walled and listing pages (tags, categories, search
  results) are skipped without a call.
- Every quote is marked `found` (in the document) and `mentions_entity` (the entity is named
  in or near it); quotes that don't name it are listed under Needs review. A quote that runs
  across a page break, or joins verbatim passages with "...", counts as found (`match` says
  how); a quote with any word changed does not.
- Digital tools are matched ignoring plurals, generic words ("system", "platform"), version
  marks ("MAHIS II") and the country's name or adjective. Generic technologies only mentioned in
  project documents ("E-commerce platform") stay in the project's "Digital elements" column
  instead of becoming rows of their own.
- Country names get one spelling ("mongolia" -> "Mongolia"), and an existing folder under
  another capitalization is reused.

## Evaluate against a manual research file

```
python src/evaluate.py --auto data/countries/Cambodia/sessions/<id>/Cambodia_research.xlsx \
                       --manual ../documents/cambodia_manual_research.xlsx --out ../documents/eval_cambodia.xlsx
```

Works for any country's pair of workbooks. For each of Organizations, Projects and Digital it
finds the sheet (or use `--sheet-map "Organizations=Stakeholders"`), finds the header row and
name column, matches entities by name (acronyms, "The ...", fuzzy), and reports recall,
missed entities, entities only in the automatic file, and agreement on shared columns
(type, website, email, phone, dates, funders...). `--out` writes all of it to Excel.

## Tests

```
cd backend && ../venv/bin/python -m pytest
```

## Principles

- Every fact carries a source URL, retrieval date and an exact quote.
- Missing information stays "Not recorded"; the pipeline never guesses.
- Conflicting figures are kept and flagged, not silently resolved.
- Machine-translated sources are labeled.
- A human reviews flagged rows before anything is shared.