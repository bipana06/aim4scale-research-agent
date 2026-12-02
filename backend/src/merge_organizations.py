"""Merge organizations found across many documents into one row per organization.

Reads the per-document output of read_document.py and combines entries for the same
organization ("World Bank", "The World Bank", "MAFF" and "Ministry of Agriculture, Forestry
and Fisheries (MAFF)" become one row each), keeping every activity, contact and quote.

Reads and writes a country's folder:
    in:  data/countries/<Country>/extractions/organizations_extractions.json
    out: data/countries/<Country>/merged/organizations.json  (full detail)
         data/countries/<Country>/merged/organizations.csv   (one row per organization, for Excel)

Usage (from backend/, or anywhere):
    python src/merge_organizations.py --country Cambodia
    python src/merge_organizations.py --country Cambodia --include-indirect
    python src/merge_organizations.py --country Cambodia --input path/to/other_extractions.json

Indirectly related organizations are left out unless --include-indirect is given; their names are printed so nothing disappears silently.
"""

import argparse
import csv
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # so `common` imports work
from common.paths import Workspace, extractions_dir, merged_dir, show


# ─── Recognizing the same organization under different names ─────────────────────────────


def _normalize(text: str) -> str:
    """Lowercase letters and digits only: "The World Bank" -> "theworldbank"."""
    return re.sub(r"[^\w]", "", text.lower())


def _is_acronym(text: str) -> bool:
    """True for short all-caps names like MAFF, GDAHP, DH-TMH or IFAD."""
    letters = re.sub(r"[^A-Za-z]", "", text)
    return 2 <= len(letters) <= 10 and letters.isupper()


def _is_short_name(text: str) -> bool:
    """A one-word mixed-case short name in brackets, like "CelAgrid" or "iDE" (two or more
    capitals, so ordinary words like "(Cambodia)" don't count)."""
    word = text.strip()
    return (" " not in word and 3 <= len(word) <= 12 and word.isalnum()
            and sum(c.isupper() for c in word) >= 2)


OFFICE_WORDS = re.compile(r"\b(country|office|mission|representation|delegation|team)\b", re.I)


COMPANY_SUFFIX = re.compile(r"[\s,]+(co\.?,?\s*ltd\.?|company\s+limited|limited|ltd\.?|inc\.?|plc|llc|"
                            r"corporation|corp\.?|co\.?)$", re.I)


def name_keys(name: str, country: Optional[str] = None) -> set[str]:
    """Every key an organization can be recognized by.

    "Ministry of Agriculture, Forestry and Fisheries (MAFF)" gives the full name and "maff";
    "The World Bank" gives "worldbank"; "MAFF" on its own gives "maff". Two entries that
    share any key are treated as the same organization.
    A company suffix doesn't count ("CamCow Co., Ltd." = "CamCow"). With country given, the
    country's name doesn't either ("Heifer International Cambodia" = "Heifer International").
    """
    keys = set()
    full = re.sub(r"\s*\(([^)]*)\)", "", name).strip()      # name without "(...)"
    full = re.sub(r"^the\s+", "", full, flags=re.I)          # drop a leading "The"
    if full:
        keys.add(_normalize(full))
        bare = COMPANY_SUFFIX.sub("", full).strip()
        if country:
            bare = re.sub(rf"\b(in\s+)?{re.escape(country)}\b", " ", bare, flags=re.I).strip(" ,-")
        if len(_normalize(bare)) >= 3 and _normalize(bare) != _normalize(full):
            keys.add(_normalize(bare))
    for inside in re.findall(r"\(([^)]*)\)", name):          # "(MAFF)", "(CelAgrid)"
        if _is_acronym(inside) or _is_short_name(inside):
            keys.add(_normalize(inside))
    # A leading acronym names the parent body: "FAO Cambodia Country Office" -> "fao",
    # "ADB Cambodia Resident Mission" -> "adb". Only when what follows is an office or
    # place, so "WHO Collaborating Centre"-style names of other bodies are not swept in.
    first, _, rest = full.partition(" ")
    if _is_acronym(first) and rest and OFFICE_WORDS.search(rest):
        keys.add(_normalize(first))
    return {k for k in keys if k}


def group_entries(entries: list[dict], keys=None) -> list[list[dict]]:
    """Group entries that share a name key (directly or through a chain of entries).

    keys(entry) -> set of keys; by default the organization name keys. Digital tools pass
    their own (see merge_digital.tool_keys).
    """
    keys = keys or (lambda entry: name_keys(entry["organization_name"]))
    parent = list(range(len(entries)))

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    owner: dict[str, int] = {}  # key -> first entry seen with it
    for i, entry in enumerate(entries):
        for key in keys(entry):
            if key in owner:
                parent[root(i)] = root(owner[key])
            else:
                owner[key] = i

    groups: dict[int, list[dict]] = {}
    for i, entry in enumerate(entries):
        groups.setdefault(root(i), []).append(entry)
    return list(groups.values())


# ─── Combining a group into one organization ─────────────────────────────────────────────


def _most_common(values: list) -> Optional[str]:
    """The most frequent non-empty value; ties go to the one seen first."""
    values = [v for v in values if v]
    return Counter(values).most_common(1)[0][0] if values else None


def _distinct(values: list[str]) -> list[str]:
    """Non-empty values in first-seen order, ignoring case and punctuation differences."""
    seen, result = set(), []
    for value in values:
        key = _normalize(value or "")
        if key and key not in seen:
            seen.add(key)
            result.append(value)
    return result


def _best_name(names: list[str]) -> str:
    """Prefer a full name with its acronym, e.g. "Ministry of ... (MAFF)", else the longest."""
    with_acronym = [n for n in names if re.search(r"\(([^)]*)\)", n)]
    return max(with_acronym or names, key=len)


def merge_group(group: list[dict]) -> dict:
    """Combine every entry for one organization into a single record."""
    relevances = {e.get("relevance") for e in group}
    people: dict[str, dict] = {}
    for entry in group:
        for person in entry.get("contact_people", []):
            people.setdefault(_normalize(person["name"]), person)

    evidence = []
    for entry in group:
        for item in entry["evidence"]:
            if item not in evidence:
                evidence.append(item)

    return {
        "organization_name": _best_name([e["organization_name"] for e in group]),
        "other_names": _distinct([e["organization_name"] for e in group]),
        "organization_type": _most_common([e.get("organization_type") for e in group]),
        "country_coverage": _most_common([e.get("country_coverage") for e in group]),
        # Different documents describe different parts of an organization's work, so all
        # focus areas are kept rather than picking one.
        "focus_areas": _distinct([e.get("focus_area") for e in group]),
        "relevance": "direct" if "direct" in relevances else ("indirect" if "indirect" in relevances else None),
        "activities": _distinct([a for e in group for a in e.get("activities", [])]),
        "contact_details": {
            field: _most_common([e.get("contact_details", {}).get(field) for e in group])
            for field in ("email", "phone", "website")
        },
        "contact_people": list(people.values()),
        # Web research cites several pages per organization: their evidence links count too.
        "sources": _distinct([e["source_url"] for e in group]
                             + [item.get("source_url") for e in group for item in e["evidence"]]),
        "evidence": evidence,
        "unmatched_evidence_count": sum(e.get("unmatched_evidence_count", 0) for e in group),
        "verification_status": merge_status([e.get("verification_status") for e in group]),
    }


VERIFIED, REQUIRES_VERIFICATION = "verified", "requires_verification"
STATUS_LABELS = {VERIFIED: "Verified", REQUIRES_VERIFICATION: "REQUIRES VERIFICATION"}


def merge_status(statuses: list) -> str:
    """Verified if any source verified it (web research), else requires verification if web
    research could not, else the document-reading default "needs_review"."""
    if VERIFIED in statuses:
        return VERIFIED
    if REQUIRES_VERIFICATION in statuses:
        return REQUIRES_VERIFICATION
    return "needs_review"


# ─── Reading and writing ─────────────────────────────────────────────────────────────────


def load_entries(path: Path) -> list[dict]:
    """Flatten read_document.py output into one entry per organization per document."""
    return entries_from(json.loads(path.read_text(encoding="utf-8")))


def entries_from(data) -> list[dict]:
    """One entry per organization per document, from step 2 results (failed sources skipped)."""
    documents = data if isinstance(data, list) else [data]
    entries = []
    for document in documents:
        for organization in document.get("organizations", []):
            if organization.get("organization_name"):
                entries.append({**organization, "source_url": document["source_url"]})
    return entries


def merge_organizations(documents: list[dict], include_indirect: bool = False,
                        country: Optional[str] = None) -> tuple[list[dict], list[dict]]:
    """Step 2 results -> (organizations, left_out). No files, no Gemini: cheap enough to run
    after every source to count how many organizations have been found so far.
    country: also match names that differ only by the country's name (see name_keys)."""
    keys = (lambda entry: name_keys(entry["organization_name"], country)) if country else None
    organizations = [merge_group(g) for g in group_entries(entries_from(documents), keys)]
    organizations.sort(key=lambda o: (-len(o["sources"]), o["organization_name"].lower()))
    if include_indirect:
        return organizations, []
    return ([o for o in organizations if o["relevance"] != "indirect"],
            [o for o in organizations if o["relevance"] == "indirect"])


def save_merged(records: list[dict], json_path: Path, csv_path: Path, write_csv_fn) -> None:
    json_path.parent.mkdir(parents=True, exist_ok=True)
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(records, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    write_csv_fn(records, csv_path)


def run_merge(workspace: Workspace, include_indirect: bool = False) -> tuple[list[dict], list[dict]]:
    """Step 3 for a workspace: merge its organization extractions and save JSON + CSV."""
    path = workspace.extractions_file("Organizations")
    documents = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    organizations, left_out = merge_organizations(documents, include_indirect, workspace.country)
    save_merged(organizations, workspace.merged_json("Organizations"), workspace.merged_csv("Organizations"), write_csv)
    return organizations, left_out


COLUMNS = ["Type", "Organization", "Other names", "What they do (focus area)", "Activities",
           "Contact person & details (public)", "Title", "Organization Email", "Phone Number", "Website",
           "Sources", "Relevance", "Evidence count", "Quotes not found", "Verification"]


def table_rows(organizations: list[dict]) -> list[dict]:
    """One row per organization in the research sheet's layout (also used by export_sheets.py).
    Several contact people go on separate lines, with their titles on matching lines."""
    rows = []
    for o in organizations:
        people = o["contact_people"]
        rows.append({
            "Type": o["organization_type"] or "",
            "Organization": o["organization_name"],
            "Other names": "; ".join(n for n in o["other_names"] if n != o["organization_name"]),
            "What they do (focus area)": "; ".join(o["focus_areas"]),
            "Activities": "; ".join(o["activities"]),
            "Contact person & details (public)": "\n".join(
                ", ".join(x for x in (p["name"], p.get("email"), p.get("phone")) if x) for p in people),
            "Title": "\n".join(p.get("title") or "" for p in people) if any(p.get("title") for p in people) else "",
            "Organization Email": o["contact_details"].get("email") or "",
            "Phone Number": o["contact_details"].get("phone") or "",
            "Website": o["contact_details"].get("website") or "",
            "Sources": "\n".join(f"[{n}] {url}" for n, url in enumerate(o["sources"], start=1)),
            "Relevance": o["relevance"],
            "Evidence count": len(o["evidence"]),
            "Quotes not found": o["unmatched_evidence_count"],
            "Verification": STATUS_LABELS.get(o["verification_status"], o["verification_status"]),
        })
    return rows


def write_csv(organizations: list[dict], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as file:  # utf-8-sig so Excel reads accents
        writer = csv.DictWriter(file, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(table_rows(organizations))


def main() -> None:
    parser = argparse.ArgumentParser(description="Merge organizations found across documents.")
    parser.add_argument("--country", default="Cambodia", help="country folder to read and write (default: Cambodia)")
    parser.add_argument(
        "--input",
        type=Path,
        help="extraction JSON (default: data/countries/<Country>/extractions/organizations_extractions.json)",
    )
    parser.add_argument("--include-indirect", action="store_true", help="keep indirectly related organizations")
    parser.add_argument("--out", type=Path, help="JSON output (default: data/countries/<Country>/merged/organizations.json)")
    parser.add_argument("--csv", type=Path, help="CSV output (default: data/countries/<Country>/merged/organizations.csv)")
    args = parser.parse_args()
    args.input = args.input or extractions_dir(args.country) / "organizations_extractions.json"
    args.out = args.out or merged_dir(args.country) / "organizations.json"
    args.csv = args.csv or merged_dir(args.country) / "organizations.csv"

    try:
        documents = json.loads(args.input.read_text(encoding="utf-8"))
        entries = entries_from(documents)
    except (OSError, json.JSONDecodeError, KeyError) as error:
        sys.exit(f"Couldn't read {show(args.input)}: {getattr(error, 'strerror', None) or error}")

    organizations, indirect = merge_organizations(documents, args.include_indirect)
    if indirect:
        names = ", ".join(o["organization_name"] for o in indirect)
        print(f"Left out {len(indirect)} indirectly related (use --include-indirect to keep): {names}")

    save_merged(organizations, args.out, args.csv, write_csv)
    print(f"{len(entries)} entries from documents -> {len(organizations)} organizations")
    print(f"Saved {show(args.out)} and {show(args.csv)}")


if __name__ == "__main__":
    main()
