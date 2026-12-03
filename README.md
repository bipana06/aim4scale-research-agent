# AIM for Scale Country Research Agent

Give it a country and a sector (e.g. Cambodia, Livestock) and it produces a workbook with three
sheets for a country assessment:

1. **Organizations**: who works on the sector in the country (government, donors, UN agencies,
   NGOs, research and training, companies, associations), what they do, and contact details,
   including named in-country contact people.
2. **Projects**: projects that are ongoing or ended in the last 3 years (animal health and
   vaccination, animal health workers, feed and rations, value chains, One Health, breeding,
   climate, research, policy), with funders, implementers, dates, financing and locations.
3. **Digital**: digital tools used in the sector: advisory apps, SMS and hotlines, AI
   advisories, government information systems, registries, databases, marketplaces, digital
   finance.

Every row links to the pages that support it, with exact quotes. Rows backed by a checked quote
are **Verified**; rows the model confirmed but the checks could not fully back up are marked
**REQUIRES VERIFICATION** (red); anything else is left out. Missing a row is preferred to
reporting a wrong one. Themes with little evidence are listed on the workbook's About sheet
("little or no evidence found for …").

The app is a FastAPI backend (Python, Gemini on Vertex AI, SerpAPI for Google search) and a
React web interface.

## How it works

```
Country + sector
  │
  ├─ 0. Country profile ......... ministries, government domains, local terms, donors
  │                               (a few searches + one Gemini call; once per country, editable)
  ├─ 1. Source discovery ........ a short set of Google searches per sheet → de-duplicated,
  │                               ranked list of links with titles and snippets (nothing downloaded)
  ├─ 2. Donor registries ........ Projects: World Bank and IATI APIs (no AI); older projects left out
  │
  ├─ 3. Web research, per sheet: Organizations → Projects → Digital
  │     a. Candidates: names in the discovery snippets + answers to 7–9 themed questions to
  │        Gemini with Google Search + names handed over (seeds you typed; for Digital, the
  │        tools verified projects and organizations run) → duplicates merged
  │        The list is saved per country and sheet for 30 days and reused by later runs and
  │        sessions: only new discovery results are listed and only unasked questions asked
  │        (`--refresh-candidates` asks again)
  │     b. Pre-screen: one cheap call per ~60 new names drops the clearly out-of-scope ones
  │     c. Up to 80 candidates checked, 8 at a time:
  │          open free pages first (pages that name it, its own website and that site's
  │          country and contact pages, the page a search question cited); one Google search
  │          only if none shows it in the country (budget: 25 new searches per sheet)
  │          → one Gemini Flash call reads the excerpts and answers with exact quotes
  │          → code checks: quote on the page and naming the candidate, page names the
  │            country; emails, phones, websites, project IDs present in the pages;
  │            contact people named in connection with the country
  │          → Verified / REQUIRES VERIFICATION / left out (result cached per candidate, and
            reused for the same entity under another wording, e.g. "ADB Cambodia")
  │     d. Gap round: themes with nothing verified get one more search
  │
  ├─ 4. Merge ................... one row per entity (names, acronyms when the names agree, donor IDs); no AI
  └─ 5. Export .................. Excel: three sheets + Conflicts, Needs review, Evidence, About
```

Pages and PDFs are read straight from their links, in memory; their text is cached per country
so each is fetched and parsed once. Long PDFs are skimmed: only the pages that name the
candidate are sent.

Rough cost of a first run for a country (three sheets): about 1M tokens before the thinking cap
(`WEB_THINKING_BUDGET`, now the default) and roughly half that with it; about 15–30 discovery
searches plus at most 25 searches per sheet; 25–30 minutes. A repeat run reuses every checked
candidate, page and search, so it is fast and nearly free.

## Setup

Python 3.9 or newer (3.12 recommended) and Node.js 18+. From the project folder:

```
python3.12 -m venv venv            # or: uv venv --python 3.12 venv
source venv/bin/activate           # Windows: venv\Scripts\activate
pip install -r backend/requirements.txt
cp backend/.env.example backend/.env    # then fill it in
```

`backend/requirements-lock.txt` has the exact versions this project was tested with.

Put the Google Cloud service-account key in `credentials/` and set
`GOOGLE_APPLICATION_CREDENTIALS` to it (relative paths are read from the project folder), plus
`GOOGLE_CLOUD_PROJECT`, `GEMINI_MODEL` and `SERPAPI_API_KEY`. Keys stay in `backend/.env`, which
is never committed and never sent to the web interface.

### Settings (`backend/.env`)

| Setting | Default | What it does |
|---|---|---|
| `GEMINI_MODEL` | required | Large model: country profile (and the document-reading method) |
| `GEMINI_FAST_MODEL` | `gemini-3-flash-preview` | Checks each candidate and answers the search questions |
| `GEMINI_TRIAGE_MODEL` | `gemini-3.1-flash-lite` | Cheap model: listing names in snippets, pre-screen |
| `WEB_THINKING_BUDGET` | `1024` | Thinking tokens per candidate check; `auto` lets the model decide (same verdicts on a Cambodia sample, far more tokens) |
| `WEB_SEARCHES_PER_SHEET` | `25` | Most new SerpAPI searches per sheet while checking; `0` = none; cached searches are free |
| `SERPAPI_API_KEY` | required | Google search via SerpAPI (cached in `data/cache/search/`) |
| `SERPAPI_MAX_CONCURRENT` | `4` | Searches run at once during discovery (speed only) |
| `IATI_API_KEY` | unset | Free IATI Datastore key; adds ADB, IFAD, FAO, UNDP and other donors' projects (World Bank only without it) |
| `GEMINI_MAX_CONCURRENT_CALLS` | `6` | Gemini requests in flight at once; lower it if runs log many rate-limit retries |
| `GEMINI_THINKING_BUDGET` | unset | Thinking cap for the document-reading method only |
| `DOCUMENT_RETENTION_DAYS` | `15` | How long downloaded PDFs are kept (only if Download PDFs is on) |

## Run the app

First time, build the web interface:

```
cd frontend
npm install
npm run build
```

Then start the backend from `backend/`; it also serves the interface:

```
../venv/bin/uvicorn app.main:app --port 8000
```

Open http://localhost:8000. Restart the backend after pulling code changes, and run
`npm run build` again after frontend changes. Don't use `--reload` while research runs: a
restart stops the job (it is marked failed and can be started again; checked candidates are
reused).

To work on the interface, also run `cd frontend && npm run dev` and open http://localhost:5173
(changes reload instantly; `/api` calls go to the backend on port 8000).

In the app:
- **New research**: country, sector, sheets, known organizations (checked first). Search
  breadth "standard" runs a quick discovery in web research; "comprehensive" searches more.
  Target entries and the advanced options apply only to the document-reading method.
- **Workspace**: live progress (steps, candidates checked, verified / need verification / left
  out, pages opened, tokens, activity log), the research chat (below), and the
  Organizations, Projects, Digital Systems and Sources tables.
- **Research chat** (`app/services/assistant.py`): one AI call reads the message with the
  session's rows and either
  - answers from the rows ("which projects end in 2025?", "is ADB financing anything?",
    "write an assessment of the projects"), citing each row with its links; what the rows
    don't hold is said, never filled in; no searches;
  - or proposes a task with its cost: *check* named organizations, projects or tools, or
    *find more* of a kind (one Google-grounded question, then up to 10 new names checked).
    Nothing runs until you click "Run it"; the results come back to the chat, and you add
    them to the sheet or keep them in the chat only.
- **Editable tables**: click a cell to edit; edits are kept when research is re-run, with the
  extracted value on hover and a revert button. Each row's quotes open under it; you can add
  rows and attach evidence. Deleted rows can be restored.
- **Export to Excel** downloads the current, edited tables. **History** reopens earlier sessions.

## Command line

Run from `backend/`.

**Whole pipeline** (what the app runs):

```
python src/pipeline.py --country Cambodia --categories Organizations,Projects,Digital --session my-run
```

`--session NAME` keeps results in `data/countries/<Country>/sessions/NAME/` (default: the
country folder). `--seed-orgs "A,B"` adds organizations to check, `--mode` sets discovery
breadth, `--skip-discovery` reuses the session's source lists, `--refresh-candidates` asks the
search questions again instead of reusing the country's candidate list, `--method documents` uses the
document-reading method instead of web research.

**One sheet at a time** (after discovery, which they read if present):

```
python src/research_organizations.py --country Cambodia --session my-run
python src/research_projects.py --country Cambodia --session my-run
python src/research_digital.py --country Cambodia --session my-run      # after the other two
```

Each checks the candidates, merges the sheet and prints counts, tokens and searches.
`--max-candidates N` (default 80), `--no-search-questions`, `--no-cache` (check again).

**Single steps**:

```
python src/country_profile.py --country Mongolia --sector Livestock [--refresh]
python src/source_discovery.py --country Mongolia --category Organizations --mode quick
python src/project_registries.py --country Mongolia --session my-run
python src/export_sheets.py --country Mongolia
```

The profile is written to `data/countries/<Country>/profile_<sector>.json`; check it and
correct anything wrong (fields filled from the model's own knowledge are listed under
`needs_review`).

## Code

```
backend/
  common/                     shared helpers
    env.py                    loads backend/.env; model names
    llm.py                    Gemini on Vertex AI: retries, concurrency cap, token counting
    search.py                 SerpAPI search with an on-disk cache
    paths.py                  every folder location (country and session workspaces)
    progress.py               progress reporter (steps, counters, log) shown by the app
  src/
    pipeline.py               runs the steps in order (used by the app; also a command)
    country_profile.py        step 0: country profile
    source_discovery.py       step 1: search plan, de-duplication, ranking
    project_registries.py     step 2: World Bank and IATI projects
    web_research.py           step 3: the web research engine shared by the three sheets
    research_organizations.py   what an Organizations row is: themes, questions, contact checks
    research_projects.py        what a Projects row is: themes, period rule, donor ID check
    research_digital.py         what a Digital row is: themes, tools handed over by the other sheets
    read_document.py          reads pages and PDFs (text cache), checks quotes
    merge_organizations.py    step 4: one row per organization; status labels
    merge_projects.py         step 4: one row per project (donor IDs, conflicting values kept)
    merge_digital.py          step 4: one row per digital tool
    export_sheets.py          step 5: Excel workbook
    evaluate.py               scores a workbook against a hand-made one
    baseline_search.py        "plain Gemini with Google Search" baseline, for comparison
    source_triage.py, extract_projects.py, extract_digital.py
                              the document-reading method (below); field definitions reused
  app/
    main.py                   FastAPI app; serves the built interface
    routes.py                 API endpoints
    schemas.py                request and response models
    db.py                     SQLite (data/app.db; APP_DB_PATH to change)
    services/                 sessions, research jobs, records, export, documents
  tests/                      pytest; no network (search and Gemini are faked)
  data/                       generated, not committed
    cache/search/             search results, shared by all countries
    countries/<Country>/
      profile_<sector>.json
      cache/text/             page and PDF text
      cache/candidates/       the candidate list per sheet (30 days)
      cache/org_research/, cache/project_research/, cache/digital_research/
                              one checked result per candidate, reused across sessions
      sessions/<id>/          one app session: sources/, extractions/, merged/, runs/, workbook
frontend/src/
  pages/                      NewResearch (the form), Workspace (progress, chat, tables)
  components/                 progress, chat, results tables, sources, sidebar
  api.ts                      calls to the backend
```

## API

Interactive docs with every request and response: http://localhost:8000/docs. All paths start
with `/api`. Grouped as in `app/routes.py`:

| Group | Methods | What it covers |
|---|---|---|
| App | GET | Health check; form options (countries researched before, sectors, sheets, modes, defaults) |
| Sessions and chat | GET, POST | Create a session and start its research; list history; one session with its latest job and row counts; read and send chat messages; run or decline a task the chat proposed; add its results to the sheet |
| Jobs | GET, POST | Start follow-up research; list a session's jobs; job status with steps, counters, failures and log (polled every 2 s); cancel a job (results so far are kept) |
| Research tables | GET, POST, PATCH, DELETE | Read a sheet; add a row; edit cells; revert a cell; attach evidence; delete and restore a row; a row's edit history |
| Export and documents | GET, POST | Download the workbook from the current tables; list every source with its status; delete expired downloads |

Your edits are stored per column and always win over re-runs; research only ever adds evidence;
deleted rows stay deleted; every change is in the row's history.

## Evaluate

```
python src/evaluate.py --auto data/countries/Cambodia/sessions/<id>/Cambodia_research.xlsx \
                       --manual documents/cambodia_answer_key.xlsx --out documents/eval_cambodia.xlsx
python src/baseline_search.py --country Cambodia
```

`evaluate.py` matches entities by name and acronym (country-aware) and reports recall, missed
entities, entities only in the automatic file, and agreement on shared columns.
`baseline_search.py` writes what a single Gemini call with Google Search produces, to score the
same way.

## Document-reading method (optional)

The earlier method, still available with `--method documents` on the command line: Gemini
scores the discovered sources from their titles and snippets (`source_triage.py`), then reads
the best documents in full (`read_document.py`, `extract_projects.py`, `extract_digital.py`)
until each sheet reaches its target (`--target`, `--max-sources`), optionally keeping PDF
copies (`--download-pdfs`). It costs more tokens than web research and finds fewer entities.

## Tests

```
cd backend && ../venv/bin/python -m pytest
```

## Not done yet

- Narrative country assessment.
- Tavily or another search provider behind `common/search.py`.
- Removing unused code (an old Tavily discovery script and commented-out code in
  `source_discovery.py`).

## Principles

- Every fact carries a source link and an exact quote that is checked against the page.
- Missing information is left empty or marked "REQUIRES VERIFICATION"; nothing is guessed.
- Conflicting figures are kept side by side with their sources.
- A person reviews flagged rows before anything is shared.
