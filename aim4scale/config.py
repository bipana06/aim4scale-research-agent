"""Settings for the whole agent.

Every value can be changed in one place here. The ones read from environment variables can
also be overridden per run without editing code, e.g. `AIM4SCALE_MODEL=... aim4scale search`,
or set once in a .env file in the project folder (see .env.example).
"""

import os
from pathlib import Path

from dotenv import load_dotenv

# Read .env from the folder the command is run in. Values already set in the shell win.
load_dotenv()

# ─── Storage locations ───────────────────────────────────────────────────────────────────
# Everything the agent writes lives under DATA_DIR (git-ignored). Defaults to ./data in the
# folder the command is run from.

DATA_DIR = Path(os.environ.get("AIM4SCALE_DATA_DIR", Path.cwd() / "data"))
DOCUMENT_CACHE_DIR = DATA_DIR / "documents"  # Downloaded PDFs/pages and their extracted text
OUTPUT_DIR = DATA_DIR / "output"  # Generated Excel workbooks
DATABASE_URL = os.environ.get("AIM4SCALE_DATABASE_URL", f"sqlite:///{DATA_DIR / 'research.db'}")

# ─── Model ───────────────────────────────────────────────────────────────────────────────
# MODEL picks which model answers every step. Override per command with --model.
#   Claude (Anthropic API):  claude-opus-5-5, claude-sonnet-5-5, ...
#   Gemini (Vertex AI):      gemini-3.1-pro-preview, gemini-3.1-flash-lite, ...
# The provider is worked out from the name's prefix. PROVIDER ("claude" or "gemini") is only
# needed for a model whose name doesn't start with either.

MODEL = os.environ.get("AIM4SCALE_MODEL", "claude-opus-5-5")
PROVIDER = os.environ.get("AIM4SCALE_PROVIDER") or None

# How hard the model thinks: low / medium / high / xhigh / max. Higher is slower and costs
# more. Gemini treats xhigh and max as high.
EFFORT = os.environ.get("AIM4SCALE_EFFORT", "high")

# ─── Retention ───────────────────────────────────────────────────────────────────────────
# Links and extracted findings are kept permanently; downloaded files only this long.
# `aim4scale purge` deletes files older than this.

DOCUMENT_RETENTION_DAYS = int(os.environ.get("AIM4SCALE_RETENTION_DAYS", "90"))

# ─── Search scope ────────────────────────────────────────────────────────────────────────
# Spec starting points, in priority order: display name -> website domain to search within.
# The country's government sites are covered by the broad search because their domains
# differ per country.

STARTING_SOURCES = {
    "World Bank": "worldbank.org",
    "FAO": "fao.org",
    "IFAD": "ifad.org",
    "ADB": "adb.org",
    "ILRI": "ilri.org",
    "WOAH": "woah.org",
}

# ─── Limits ──────────────────────────────────────────────────────────────────────────────
# These cap cost per run. Raise them for more thorough (and more expensive) research.

SEARCHES_PER_SOURCE = 5  # Web searches the model may run on each starting source's site
SEARCHES_BROAD = 10  # Web searches for the open-web pass (government sites, NGOs, news)
MAX_PAGES_PER_EXTRACTION = 40  # Long documents are sent to the model in chunks of this many pages
