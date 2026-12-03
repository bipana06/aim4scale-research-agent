#!/usr/bin/env python3
"""Step 3 (projects): merge projects found across documents into one row per project.

Projects are matched by donor ID first ("P180535", "WB P180535" and "P180535-xxx" are the
same), then by name, including acronyms ("CILVCP" and "Cambodia Inclusive Livestock Value
Chains Project (CILVCP)"). Two projects with different IDs are never merged.

When documents disagree on dates or financing, every value is kept with its source and the
project is flagged in the Conflicts column; nothing is silently picked. Status is shown with
the date it refers to, latest first, since status changes over time.

    in:  data/countries/<Country>/extractions/projects.json
    out: data/countries/<Country>/merged/projects.json (full detail, every quote)
         data/countries/<Country>/merged/projects.csv  (one row per project, for Excel)

Run from backend/ (or anywhere):
    python src/merge_projects.py --country Cambodia
    python src/merge_projects.py --country Cambodia --include-indirect
"""

import argparse
import csv
import json
import re
import sys
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # so `common` imports work
from common.paths import Workspace, extractions_dir, merged_dir, show
from merge_organizations import (_best_name, _distinct, _normalize, acronym_forms, key_links, name_keys,  # shared name matching
                                 name_words, merge_status, COUNTRY_PREFIX, STATUS_LABELS)

# Fields where documents can disagree; status is handled separately (it changes over time).
CONFLICT_FIELDS = ["approval_date", "start_date", "end_date", "financing"]
LIST_FIELDS = ["funders", "implementers", "locations", "components", "digital_elements"]


# ─── Recognizing the same project ────────────────────────────────────────────────────────

# (pattern, donor, context): a match counts only if `context` (when given) also appears in
# the ID. A bare 10-digit number is too common to mean IFAD on its own, e.g. the Swiss IATI ID
# "CH-4-2008004698" would otherwise look like an IFAD number and keep its sub-activities apart.
ID_PATTERNS = [
    (re.compile(r"\bP\d{6}\b", re.I), "WB", None),            # World Bank: P180535
    (re.compile(r"\b\d{5}-\d{3}\b"), "ADB", None),            # ADB: 57307-001
    (re.compile(r"\b\d{10}\b"), "IFAD", re.compile(r"ifad|41108", re.I)),  # IFAD 2000005039; IATI XM-DAC-41108-...
]


def id_keys(project_id: Optional[str]) -> set[str]:
    """Matching keys for a project ID, ignoring how it's written around the number.

    Recognized donor project IDs give "WB:P180535" style keys. Anything else (a loan, grant
    or credit number such as "Grant No. TF0C7108") gives an "ID:" key: it can still link
    two entries that share it, but it never keeps projects apart (see donor_ids).
    """
    if not project_id:
        return set()
    keys = {f"{donor}:{m.group(0).upper()}" for pattern, donor, context in ID_PATTERNS
            if context is None or context.search(project_id) for m in pattern.finditer(project_id)}
    return keys or {"ID:" + _normalize(project_id)}


def donor_ids(keys: set[str]) -> set[str]:
    """Only recognized donor project IDs decide that two projects are different."""
    return {k for k in keys if not k.startswith("ID:")}


# Words that say nothing about which project it is.
NAME_STOPWORDS = {"the", "of", "and", "for", "in", "to", "a", "an", "on", "project", "projects", "program",
                  "programme", "phase", "support", "kingdom", "royal", "government"}
PROJECT_WORDS = {"project", "projects", "program", "programme", "programs", "programmes", "phase", "support"}
PHASE = re.compile(r"\b(phase\s*(?:[ivx]+|\d+)|[ivx]+$|\d{4}|ii|iii|iv)\b", re.I)


def name_tokens(name: str, country: Optional[str] = None) -> set[str]:
    """Significant words of a project name, singular, with hyphens split ("value-chain" ->
    value, chain), without the country's name or adjective. Used for fuzzy matching of the
    names different donors give one project."""
    stem = (country or "").lower()[:COUNTRY_PREFIX]
    words = re.findall(r"[a-z0-9]+", re.sub(r"\([^)]*\)", " ", name.lower()))
    return {w[:-1] if len(w) > 4 and w.endswith("s") else w for w in words
            if w not in NAME_STOPWORDS and not (len(stem) == COUNTRY_PREFIX and w.startswith(stem))}


def _phases(name: str) -> set[str]:
    return {m.group(0).lower().replace(" ", "") for m in PHASE.finditer(name or "")}


def similar_names(a: str, b: str, country: Optional[str] = None) -> bool:
    """Same project under two names, e.g. the ADB and AIIB names of one co-financed project.

    Most of the shorter name's significant words (at least 5 of them) must appear in the
    longer one, and the names must not name different phases or years.
    """
    ta, tb = name_tokens(a, country), name_tokens(b, country)
    small = min(len(ta), len(tb))
    if small < 5 or _phases(a) != _phases(b):
        return False
    return len(ta & tb) / small >= 0.85


def group_projects(entries: list[dict], country: Optional[str] = None) -> list[list[dict]]:
    """Group entries that share an ID or a name, never joining two different donor IDs. Two
    names sharing only an acronym must also agree in their words (see key_links)."""
    parent = list(range(len(entries)))
    ids = [donor_ids(id_keys(e.get("project_id"))) for e in entries]  # donor IDs held by each group's root

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def join(a: int, b: int) -> None:
        ra, rb = root(a), root(b)
        if ra == rb:
            return
        if ids[ra] and ids[rb] and not ids[ra] & ids[rb]:
            return  # different donor IDs: different projects even if the names match
        parent[rb] = ra
        ids[ra] |= ids[rb]

    owner: dict[str, int] = {}
    for i, entry in enumerate(entries):  # IDs first, so ID matches win over name matches
        for key in sorted(id_keys(entry.get("project_id")), key=lambda k: k.startswith("ID:")):
            owner.setdefault(key, i)
            join(owner[key], i)
    names = [e.get("project_name") or "" for e in entries]
    key_sets = [name_keys(n) for n in names]
    for a, b in key_links(key_sets, [ks & acronym_forms(n) for ks, n in zip(key_sets, names)],
                          [name_words(n, country, PROJECT_WORDS) for n in names]):
        join(a, b)
    for i in range(len(entries)):  # fuzzy names last, still blocked by different donor IDs
        for j in range(i + 1, len(entries)):
            if root(i) != root(j) and similar_names(names[i], names[j], country):
                join(i, j)

    groups: dict[int, list[dict]] = {}
    for i, entry in enumerate(entries):
        groups.setdefault(root(i), []).append(entry)
    return list(groups.values())


# ─── Combining a group into one project ──────────────────────────────────────────────────


def _financing(entry: dict) -> Optional[str]:
    amount = entry.get("financing_amount")
    if amount is None:
        return None
    text = f"{entry.get('currency') or ''} {amount:,.0f}".strip()
    return f"{text} ({entry['financing_note']})" if entry.get("financing_note") else text


def _compatible(a: str, b: str) -> bool:
    """Dates agree if one is a more precise form of the other ("2030" and "2030-06")."""
    return a.startswith(b) or b.startswith(a)


def _field_values(group: list[dict], field: str) -> list[dict]:
    """Distinct values of a field, each with the sources that gave it."""
    values: list[dict] = []
    for entry in group:
        value = _financing(entry) if field == "financing" else entry.get(field)
        if not value:
            continue
        for existing in values:
            if existing["value"] == value:
                if entry["source_url"] not in existing["sources"]:
                    existing["sources"].append(entry["source_url"])
                break
        else:
            values.append({"value": value, "sources": [entry["source_url"]]})
    return values


def _disagree(field: str, values: list[dict]) -> bool:
    if len(values) < 2:
        return False
    if field == "financing":
        amounts = {v["value"].split(" (")[0] for v in values}  # notes may differ; amounts must not
        return len(amounts) > 1
    return any(not _compatible(a["value"], b["value"]) for a in values for b in values)


def merge_group(group: list[dict]) -> dict:
    """Combine every entry for one project into a single record."""
    relevances = {e.get("relevance") for e in group}
    evidence = []
    for entry in group:
        for item in entry.get("evidence", []):
            if item not in evidence:
                evidence.append(item)

    record = {
        "project_name": _best_name([e["project_name"] for e in group if e.get("project_name")] or ["(unnamed)"]),
        "other_names": _distinct([e.get("project_name") for e in group]),
        "project_ids": _distinct([e.get("project_id") for e in group]),
        "category": _distinct([e.get("category") for e in group]),
        "relevance": "direct" if "direct" in relevances else ("indirect" if "indirect" in relevances else None),
        # Status changes over time: keep each stated status with its date, latest first.
        "status": sorted(
            ({"value": e["status"], "as_of": e.get("status_as_of"), "source": e["source_url"]}
             for e in group if e.get("status")),
            key=lambda s: s["as_of"] or "", reverse=True,
        ),
        "conflicts": [],
        # Web research cites several pages per entry: their evidence links count too. A registry
        # record adds the publisher's own documents for it (where the record came from).
        "sources": _distinct([e["source_url"] for e in group]
                             + [item.get("source_url") for e in group for item in e.get("evidence", [])]
                             + [url for e in group for url in e.get("document_links") or []]),
        "evidence": evidence,
        "unmatched_evidence_count": sum(e.get("unmatched_evidence_count", 0) for e in group),
        "verification_status": merge_status([e.get("verification_status") for e in group]),
    }
    for field in CONFLICT_FIELDS:
        values = _field_values(group, field)
        record[field] = values
        if _disagree(field, values):
            record["conflicts"].append(field)
    for field in LIST_FIELDS:
        record[field] = _distinct([v for e in group for v in e.get(field, [])])
    return record


# ─── Reading and writing ─────────────────────────────────────────────────────────────────


def load_entries(path: Path) -> list[dict]:
    """Flatten extract_projects.py output into one entry per project per document."""
    return entries_from(json.loads(path.read_text(encoding="utf-8")))


def entries_from(data) -> list[dict]:
    """One entry per project per document, from step 2 results (failed sources skipped)."""
    documents = data if isinstance(data, list) else [data]
    entries = []
    for document in documents:
        for project in document.get("projects", []):
            if project.get("project_name") or project.get("project_id"):
                entries.append({**project, "source_url": document["source_url"]})
    return entries


def merge_projects(documents: list[dict], include_indirect: bool = False,
                   country: Optional[str] = None) -> tuple[list[dict], list[dict]]:
    """Step 2 results -> (projects, left_out). No files, no Gemini. country: names that differ
    only by the country's name or adjective can match."""
    projects = [merge_group(g) for g in group_projects(entries_from(documents), country)]
    projects.sort(key=lambda p: (-len(p["sources"]), (p["project_name"] or "").lower()))
    if include_indirect:
        return projects, []
    return ([p for p in projects if p["relevance"] != "indirect"],
            [p for p in projects if p["relevance"] == "indirect"])


def run_merge(workspace: Workspace, include_indirect: bool = False) -> tuple[list[dict], list[dict]]:
    """Step 3 for a workspace: merge its project extractions and save JSON + CSV."""
    from merge_organizations import save_merged
    path = workspace.extractions_file("Projects")
    documents = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    projects, left_out = merge_projects(documents, include_indirect, workspace.country)
    save_merged(projects, workspace.merged_json("Projects"), workspace.merged_csv("Projects"), write_csv)
    return projects, left_out


COLUMNS = ["Category", "Project", "Project ID", "Approval date", "Start date", "End date", "Status",
           "Financing", "Activities", "Digital elements", "Locations", "Funders", "Implementers",
           "Conflicts", "Sources", "Relevance", "Evidence count", "Quotes not found", "Verification"]


def cell(values: list[dict], refs: dict[str, int]) -> str:
    """A value given by every source shows plainly; values that differ show each with its
    source number, e.g. "2030 [1] | 2029 [2]"."""
    if not values:
        return ""
    if len(values) == 1:
        return values[0]["value"]
    return " | ".join(f"{v['value']} " + "".join(f"[{refs[s]}]" for s in v["sources"]) for v in values)


def dates(values: list[dict], refs: dict[str, int]) -> str:
    if values and not _disagree("date", values):  # all compatible: show the most precise
        return max((v["value"] for v in values), key=len)
    return cell(values, refs)


def status_cell(statuses: list[dict], refs: dict[str, int]) -> str:
    return " | ".join(
        f"{s['value']}" + (f" (as of {s['as_of']})" if s["as_of"] else "") + f" [{refs[s['source']]}]"
        for s in statuses
    )


def sources_cell(sources: list[str]) -> str:
    return "\n".join(f"[{n}] {url}" for n, url in enumerate(sources, start=1))


def table_rows(projects: list[dict]) -> list[dict]:
    """One row per project (also used by export_sheets.py)."""
    rows = []
    for p in projects:
        refs = {url: n for n, url in enumerate(p["sources"], start=1)}
        status = status_cell(p["status"], refs)
        rows.append({
            "Category": "; ".join(p["category"]),
            "Project": p["project_name"],
            "Project ID": "; ".join(p["project_ids"]),
            "Approval date": dates(p["approval_date"], refs),
            "Start date": dates(p["start_date"], refs),
            "End date": dates(p["end_date"], refs),
            "Status": status,
            "Financing": cell(p["financing"], refs),
            "Activities": "; ".join(p["components"]),
            "Digital elements": "; ".join(p["digital_elements"]),
            "Locations": "; ".join(p["locations"]),
            "Funders": "; ".join(p["funders"]),
            "Implementers": "; ".join(p["implementers"]),
            "Conflicts": ", ".join(p["conflicts"]),
            "Sources": sources_cell(p["sources"]),
            "Relevance": p["relevance"],
            "Evidence count": len(p["evidence"]),
            "Quotes not found": p["unmatched_evidence_count"],
            "Verification": STATUS_LABELS.get(p["verification_status"], p["verification_status"]),
        })
    return rows


def write_csv(projects: list[dict], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as file:  # utf-8-sig so Excel reads accents
        writer = csv.DictWriter(file, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(table_rows(projects))


def main() -> None:
    parser = argparse.ArgumentParser(description="Merge projects found across documents.")
    parser.add_argument("--country", default="Cambodia", help="country folder (default: Cambodia)")
    parser.add_argument("--input", type=Path, help="extraction JSON (default: extractions/projects.json)")
    parser.add_argument("--include-indirect", action="store_true", help="keep projects where livestock is a minor part")
    parser.add_argument("--out", type=Path, help="JSON output (default: merged/projects.json)")
    parser.add_argument("--csv", type=Path, help="CSV output (default: merged/projects.csv)")
    args = parser.parse_args()
    args.input = args.input or extractions_dir(args.country) / "projects.json"
    args.out = args.out or merged_dir(args.country) / "projects.json"
    args.csv = args.csv or merged_dir(args.country) / "projects.csv"

    try:
        entries = load_entries(args.input)
    except (OSError, json.JSONDecodeError, KeyError) as error:
        sys.exit(f"Couldn't read {show(args.input)}: {getattr(error, 'strerror', None) or error}")

    projects, indirect = merge_projects(json.loads(args.input.read_text(encoding="utf-8")), args.include_indirect)
    if indirect:
        print(f"Left out {len(indirect)} indirectly related (use --include-indirect to keep): "
              + ", ".join(p["project_name"] or p["project_id"] or "?" for p in indirect))

    from merge_organizations import save_merged
    save_merged(projects, args.out, args.csv, write_csv)
    conflicted = sum(1 for p in projects if p["conflicts"])
    print(f"{len(entries)} entries from documents -> {len(projects)} projects ({conflicted} with conflicting values)")
    print(f"Saved {show(args.out)} and {show(args.csv)}")


if __name__ == "__main__":
    main()
