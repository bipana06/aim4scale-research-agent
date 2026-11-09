import os
from pathlib import Path

DATA_DIR = Path(os.environ.get("AIM4SCALE_DATA_DIR", Path.cwd() / "data"))
DOCUMENT_CACHE_DIR = DATA_DIR / "documents"
OUTPUT_DIR = DATA_DIR / "output"
DATABASE_URL = os.environ.get("AIM4SCALE_DATABASE_URL", f"sqlite:///{DATA_DIR / 'research.db'}")

MODEL = os.environ.get("AIM4SCALE_MODEL", "claude-opus-5-5")

# Links and extracted findings are kept permanently; downloaded files only this long.
DOCUMENT_RETENTION_DAYS = int(os.environ.get("AIM4SCALE_RETENTION_DAYS", "90"))

# Spec starting points, in priority order. The country's government sites are covered by
# the broad searches because their domains differ per country.
STARTING_SOURCES = {
    "World Bank": "worldbank.org",
    "FAO": "fao.org",
    "IFAD": "ifad.org",
    "ADB": "adb.org",
    "ILRI": "ilri.org",
    "WOAH": "woah.org",
}

SEARCHES_PER_SOURCE = 5
SEARCHES_BROAD = 10
MAX_PAGES_PER_EXTRACTION = 40
