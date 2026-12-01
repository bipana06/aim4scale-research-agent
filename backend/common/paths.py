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
        sessions/<id>/               the app's research sessions: their own sources/,
                                     extractions/, merged/ and runs/ (profile, downloads
                                     and caches stay shared at the country level)

Scripts create folders when they write; these helpers only build paths.
"""

import re
from dataclasses import dataclass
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


# Words kept lowercase inside a country name ("Bosnia and Herzegovina", "Republic of Korea").
_LOWERCASE_WORDS = {"and", "of", "the", "da", "de", "du", "del", "la", "le"}


def canonical_country(name: str) -> str:
    """One spelling per country, however it was typed: "mongolia" and "MONGOLIA" ->
    "Mongolia", "bosnia and herzegovina" -> "Bosnia and Herzegovina". A name typed with
    deliberate capitals ("Viet Nam", "Côte d'Ivoire", "DR Congo") is kept as typed."""
    name = " ".join(name.split())
    if name != name.lower() and name != name.upper():
        return name
    words = name.lower().split(" ")
    return " ".join(w if i and w in _LOWERCASE_WORDS else w[:1].upper() + w[1:] for i, w in enumerate(words))


def country_dir(country: str) -> Path:
    """The country's data folder. A folder created earlier under another capitalization
    ("mongolia") is reused, so the same country never gets two folders (on Linux; macOS and
    Windows folders ignore case anyway)."""
    name = _safe(country)
    if COUNTRIES_DIR.exists():
        folders = [f.name for f in COUNTRIES_DIR.iterdir() if f.is_dir()]
        if name not in folders:  # compare listed names, since macOS paths ignore case
            same = [f for f in folders if f.lower() == name.lower()]
            if same:
                return COUNTRIES_DIR / same[0]
    return COUNTRIES_DIR / name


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


# Canonical research categories, and the file each step writes for them. The extraction
# file names are the ones the step 2 and step 3 scripts have always used.
CATEGORIES = ("Organizations", "Projects", "Digital")
EXTRACTION_FILES = {
    "Organizations": "organizations_extractions.json",
    "Projects": "projects.json",
    "Digital": "digital.json",
}
MERGED_FILES = {
    "Organizations": "organizations.json",
    "Projects": "projects.json",
    "Digital": "digital.json",
}


def canonical_category(category: str) -> str:
    """"digital systems" -> "Digital"; raises ValueError for an unknown category."""
    key = category.strip().lower()
    for name in CATEGORIES + ("Policy",):
        if key == name.lower() or (name == "Digital" and key.startswith("digital")):
            return name
    raise ValueError(f"Unknown category {category!r}; choose from {', '.join(CATEGORIES)}")


@dataclass(frozen=True)
class Workspace:
    """Where one piece of research reads and writes.

    for_country() is the original layout (data/countries/<Country>/...), used by the
    command-line scripts. for_session() gives an app research session its own sources,
    extractions and merged results inside the country folder, so two sessions for the same
    country never overwrite each other. The country profile, downloaded PDFs and caches stay
    at the country level and are shared.
    """

    country: str
    root: Path

    @classmethod
    def for_country(cls, country: str) -> "Workspace":
        country = canonical_country(country)  # the name prompts and file names use
        return cls(country, country_dir(country))

    @classmethod
    def for_session(cls, country: str, session_id: str) -> "Workspace":
        country = canonical_country(country)
        return cls(country, country_dir(country) / "sessions" / _safe(session_id))

    @property
    def country_root(self) -> Path:
        return country_dir(self.country)

    def sources_csv(self, category: str) -> Path:
        return self.root / "sources" / f"{category.lower()}_sources.csv"

    def triaged_csv(self, category: str) -> Path:
        return self.root / "sources" / f"{category.lower()}_triaged.csv"

    def source_list(self, category: str) -> Path:
        """The list step 2 reads: the triaged list when triage has run."""
        triaged = self.triaged_csv(category)
        return triaged if triaged.exists() else self.sources_csv(category)

    def extractions_file(self, category: str) -> Path:
        return self.root / "extractions" / EXTRACTION_FILES[category]

    def merged_json(self, category: str) -> Path:
        return self.root / "merged" / MERGED_FILES[category]

    def merged_csv(self, category: str) -> Path:
        return self.merged_json(category).with_suffix(".csv")

    @property
    def runs_dir(self) -> Path:
        return self.root / "runs"

    @property
    def downloads_dir(self) -> Path:
        return downloads_dir(self.country)

    @property
    def extraction_cache_dir(self) -> Path:
        """Per-document extraction results shared by every session of this country."""
        return self.country_root / "cache" / "extractions"

    @property
    def workbook(self) -> Path:
        return self.root / f"{_safe(self.country)}_research.xlsx"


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
