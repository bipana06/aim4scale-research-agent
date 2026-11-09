# aim4scale-research-agent

Country research agent for AIM for Scale Innovation Packages. It searches for organizations,
projects, policies and digital systems in a country's livestock sector, and produces research
sheets where every finding links to a quoted source. See [docs/design.md](docs/design.md).

## Setup

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
cp .env.example .env   # then fill in credentials for the provider(s) you use
```

## Choosing a model

Set `AIM4SCALE_MODEL` in `.env`, or pass `--model` to any command. The provider follows
from the name:

| Model name | Provider | Credentials in `.env` |
|---|---|---|
| `claude-opus-5-5`, `claude-sonnet-5-5`, ... | Anthropic API | `ANTHROPIC_API_KEY` |
| `gemini-3.1-pro-preview`, `gemini-3.1-flash-lite`, ... | Google Vertex AI | `GOOGLE_APPLICATION_CREDENTIALS` (key file in `credentials/`), `GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_LOCATION` |

```bash
aim4scale extract --country Tajikistan --model gemini-3.1-flash-lite
```

`credentials/` and `.env` are git-ignored. Gemini's web search can't be restricted to one site
or capped at a number of searches, so site passes filter results afterwards; see
`aim4scale/providers/gemini.py`.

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
| `aim4scale/llm.py` | The pipeline's single doorway to a model; picks the provider |
| `aim4scale/providers/` | One file per provider: `claude.py`, `gemini.py` |
| `aim4scale/prompts.py`, `aim4scale/schemas.py` | Prompts, research sheet fields, model output shapes |
| `aim4scale/db.py` | Database schema |
| `aim4scale/packages/`, `aim4scale/taxonomy.py` | Innovation Package components and activities |
| `aim4scale/evals.py`, `evals/` | Answer keys and scoring |
| `Documents/` | Reference material (git-ignored: contains contact details) |
| `data/` | Local database, downloads and output (git-ignored) |
