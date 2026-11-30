"""Where every file lives. Everything for one country sits in one folder:

    backend/data/
      cache/search/                  shared search cache (reused across countries)
      countries/<Country>/
        profile_<sector>.json        step 0  country_profile.py
        sources/<category>_sources.csv/.json   step 1  source_discovery.py
        sources/<category>_triaged.csv/.json   step 1.5 source_triage.py
        downloads/                   step 1  PDFs (--download-pdfs)
        runs/                        step 1  run logs
        extractions/                 step 2  read_document.py
        merged/                      step 3  merge_organizations.py

Scripts create folders when they write; these helpers only build paths.
"""

import re
from pathlib import Path
from typing import Optional, Union

BACKEND_DIR = Path(__file__).resolve().parents[1]
PROJECT_DIR = BACKEND_DIR.parent  # holds credentials/
DATA_DIR = BACKEND_DIR / "data"
CACHE_DIR = DATA_DIR / "cache"
COUNTRIES_DIR = DATA_DIR / "countries"


def _safe(text: str) -> str:
    """Make a name safe for a file or folder: "Burkina Faso" -> "Burkina_Faso"."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text.strip()).strip("_")


def country_dir(country: str) -> Path:
    return COUNTRIES_DIR / _safe(country)


def profile_path(country: str, sector: str) -> Path:
    return country_dir(country) / f"profile_{_safe(sector).lower()}.json"


def sources_csv(country: str, category: str) -> Path:
    return country_dir(country) / "sources" / f"{category.lower()}_sources.csv"


def triaged_csv(country: str, category: str) -> Path:
    return country_dir(country) / "sources" / f"{category.lower()}_triaged.csv"


def downloads_dir(country: str) -> Path:
    return country_dir(country) / "downloads"


def runs_dir(country: str) -> Path:
    return country_dir(country) / "runs"


def extractions_dir(country: str) -> Path:
    return country_dir(country) / "extractions"


def merged_dir(country: str) -> Path:
    return country_dir(country) / "merged"


def show(path: Union[str, Path]) -> str:
    """Path for messages: relative to the project folder when inside it, e.g.
    "backend/data/countries/Cambodia/extractions/organizations_extractions.json"."""
    path = Path(path).resolve()
    try:
        return path.relative_to(PROJECT_DIR.resolve()).as_posix()
    except ValueError:
        return str(path)


def relative_to_country(country: str, path: Union[str, Path]) -> str:
    """Path to store in a source list: relative to the country folder when inside it
    ("downloads/abc.pdf"), so the list works on any computer."""
    path = Path(path).resolve()
    try:
        return path.relative_to(country_dir(country).resolve()).as_posix()
    except ValueError:
        return str(path)


def resolve_local_path(country: str, local_path: str) -> Optional[Path]:
    """The downloaded file a source list points to, or None if it isn't on this computer.

    Handles relative paths ("downloads/abc.pdf") and, for older lists, full paths from
    another computer, by looking for the same file name in this country's downloads folder.
    """
    if not local_path:
        return None
    path = Path(local_path)
    if not path.is_absolute():
        path = country_dir(country) / path
    if path.is_file():
        return path
    same_name = downloads_dir(country) / Path(local_path).name
    return same_name if same_name.is_file() else None
