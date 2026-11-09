# aim4scale-research-agent

Country research agent for AIM for Scale Innovation Packages. It searches for organizations,
projects, policies and digital systems in a country's livestock sector, and produces research
sheets where every finding links to a quoted source. See [docs/design.md](docs/design.md).

## Setup

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
export ANTHROPIC_API_KEY=...
```

## Running an assessment

Each step is its own command, so you can review results before moving on.

```bash
aim4scale search --country Tajikistan      # 1. search the web, narrow to relevant links
aim4scale sources --country Tajikistan     #    review; `exclude` / `include` by ID
aim4scale read --country Tajikistan        # 2. download sources (--retry for failures)
aim4scale extract --country Tajikistan     # 3. extract findings with quotes
aim4scale verify --country Tajikistan      # 4. check quotes, merge duplicates, flag conflicts
aim4scale summarize --country Tajikistan   # 5. write the summary from checked findings
aim4scale sheets --country Tajikistan      #    produce data/output/Research (Tajikistan).xlsx
```

Other commands: `add-document` (your own PDF or report), `status`, `purge` (delete expired
document files), `taxonomy`, and `score --gold evals/tajikistan_livestock.yaml`.

## Layout

| Path | What |
|---|---|
| `aim4scale/research.py` | Search, triage, extraction and summary steps |
| `aim4scale/documents.py` | Fetching, PDF/HTML text, quote lookup, retention |
| `aim4scale/verify.py` | Duplicate merging, quote checks, corroboration, conflicts |
| `aim4scale/sheets.py` | Excel output |
| `aim4scale/llm.py` | All model calls |
| `aim4scale/prompts.py`, `aim4scale/schemas.py` | Prompts, research sheet fields, model output shapes |
| `aim4scale/db.py` | Database schema |
| `aim4scale/packages/`, `aim4scale/taxonomy.py` | Innovation Package components and activities |
| `aim4scale/evals.py`, `evals/` | Answer keys and scoring |
| `Documents/` | Reference material (git-ignored: contains contact details) |
| `data/` | Local database, downloads and output (git-ignored) |
