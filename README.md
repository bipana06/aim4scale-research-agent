# AIM for Scale Country Research Agent

Give it a country and a sector (e.g. Mongolia, Livestock) and it builds three sheets for a
country assessment:

- **Organizations**: who works on the sector in the country, what they do, and in-country contacts.
- **Projects**: recent and ongoing projects, with funders, implementers, dates, financing and locations.
- **Digital systems**: apps, hotlines, information systems, registries, databases and digital finance tools.

Every row links to the pages that support it, with exact quotes. Rows backed by a checked quote
are **Verified**; rows that couldn't be fully confirmed are marked **REQUIRES VERIFICATION** (in
red). Anything else is left out: nothing is invented.

## Setup

You need Python 3.9+ (3.12 recommended), Node.js 18+, and these keys:

- a Google Cloud service-account key with Vertex AI access (for Gemini)
- a SerpAPI key (Google search)
- optionally, a free IATI Datastore key (adds ADB, IFAD, FAO, UNDP and other donors' projects)

From the project folder:

```bash
python3.12 -m venv venv
source venv/bin/activate            # Windows: venv\Scripts\activate
pip install -r backend/requirements.txt
cp backend/.env.example backend/.env
```

Put the service-account key file in the project folder, then fill in `backend/.env` with the required ENV variables; Keys stay in `backend/.env` and the key file; neither is committed or sent to the web page.

Build the web interface once:

```bash
cd frontend
npm install
npm run build
```

## Run

From `backend/`:

```bash
../venv/bin/uvicorn app.main:app --port 8000
```

Open http://localhost:8000. After pulling new code, restart the backend and run
`npm run build` again in `frontend/`.

Restarting the backend stops a research run in progress. Its checked results are kept and
reused by the next run.

## Using the app

- **New research**: choose the country, sector and sheets. Optionally list organizations you
  already know (checked first) and add instructions. Under Advanced, you can keep copies of
  the PDFs the rows cite (deleted after 15 days).
- **Workspace**: the three sheets and a Sources tab, with live progress on the right. **Stop
  research** ends a run within a few seconds.
- **Editing**: click a cell to edit; your edits are kept when research is re-run. Each row's
  quotes open under it. You can add or delete rows (deleted rows can be restored).
- **Ask Agent**: ask questions about the sheets ("Which projects end in 2025?", "Who funds
  this sector?", "Write a short assessment of the projects"); answers cite the rows they use.
  You can also ask it to check a name or find more. Anything that spends searches is proposed
  first, with its cost, and runs only when you confirm.
- **Export to Excel** downloads the current sheets, with your edits.
- **History** (left panel) reopens earlier research; rename or delete it from the "…" menu.
  Deleting removes it from the app only; its files stay on disk.

## Time and cost

A first run for a country takes about 10–15 minutes and roughly 300k–600k Gemini tokens, plus
up to about 100 SerpAPI searches. Later runs for the same country reuse earlier checks, pages and
searches, so they are faster and much cheaper (about 7 minutes and 170k tokens in our tests).

Refer to local disk for the downloaded files and other related files. 
