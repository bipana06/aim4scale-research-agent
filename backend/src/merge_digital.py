#!/usr/bin/env python3
"""Step 3 (digital): merge digital tools found across documents into one row per tool.

Tools are matched by name and acronym ("LIS" and "Livestock Information System (LIS)"). Tool
names vary more than organization names, so matching also ignores plurals ("Systems"),
generic words ("EWAR system" = "EWAR"), version marks ("MAHIS II", "MAHIS-2" = "MAHIS") and
the country's name or adjective ("Mongolian ... System" = "Mongolia ... System"); see
tool_keys. Where documents disagree on the launch date or scale, every value
is kept with its source and the tool is flagged in the Conflicts column. Status is shown with
the date it refers to, latest first.

Digital systems mentioned inside project documents (the digital_elements of
extract_projects.py) are added too, marked "from project" with the project as the linked
project. They usually carry only a name and a quote. A generic one ("E-commerce platform",
"Blockchain network") that matches no tool from the Digital sources is left out of this sheet:
it isn't a named, findable system, and it still shows in the project's "Digital elements"
column. --no-project-elements leaves all of them out.

    in:  data/countries/<Country>/extractions/digital.json
         data/countries/<Country>/extractions/projects.json (if it exists)
    out: data/countries/<Country>/merged/digital.json (full detail, every quote)
         data/countries/<Country>/merged/digital.csv  (one row per tool, for Excel)

Run from backend/ (or anywhere):
    python src/merge_digital.py --country Cambodia
    python src/merge_digital.py --country Cambodia --include-indirect --no-project-elements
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
from merge_organizations import _best_name, _distinct, _is_acronym, _most_common, _normalize, group_entries, merge_status, STATUS_LABELS
from merge_projects import _disagree, _field_values, cell, dates, sources_cell, status_cell  # shared

CONFLICT_FIELDS = ["launch_date", "scale"]
LIST_FIELDS = ["users", "funders", "linked_projects", "locations"]
FROM_PROJECT = "from project"
FROM_SOURCE = "own source"


# ─── Reading the extractions ─────────────────────────────────────────────────────────────


def load_tools(path: Path) -> list[dict]:
    """Flatten extract_digital.py output into one entry per tool per document."""
    return tools_from(json.loads(path.read_text(encoding="utf-8")))


def tools_from(data) -> list[dict]:
    entries = []
    for document in data if isinstance(data, list) else [data]:
        for tool in document.get("tools", []):
            if tool.get("name"):
                entries.append({**tool, "source_url": document["source_url"], "origin": FROM_SOURCE})
    return entries


def _element_evidence(element: str, evidence: list[dict]) -> list[dict]:
    """The project's digital_elements quotes that are about this element (all of them if
    none mentions it by name, since the project then has one quote for all its elements)."""
    items = [e for e in evidence if e.get("field") == "digital_elements"]
    key = _normalize(element)
    named = [e for e in items if key in _normalize(e.get("claim", "") + e.get("supporting_text", ""))]
    return named or items


def load_project_elements(path: Path) -> list[dict]:
    """Turn each project's digital_elements into tool entries linked to that project."""
    return project_elements_from(json.loads(path.read_text(encoding="utf-8")))


def project_elements_from(data) -> list[dict]:
    entries = []
    for document in data if isinstance(data, list) else [data]:
        for project in document.get("projects", []):
            label = project.get("project_name") or project.get("project_id") or ""
            if project.get("project_id") and project.get("project_name"):
                label = f"{project['project_name']} ({project['project_id']})"
            for element in project.get("digital_elements", []):
                entries.append({
                    "name": element,
                    "linked_projects": [label] if label else [],
                    "relevance": project.get("relevance"),
                    "evidence": _element_evidence(element, project.get("evidence", [])),
                    "unmatched_evidence_count": 0,
                    "source_url": document["source_url"],
                    "origin": FROM_PROJECT,
                })
    return entries


# ─── Recognizing the same tool ───────────────────────────────────────────────────────────

# Words that describe what kind of thing a tool is rather than which tool it is.
GENERIC_WORDS = {"system", "platform", "dashboard", "app", "application", "database", "module",
                 "tool", "portal", "software", "network", "pilot", "service"}
VERSION = re.compile(r"^(?:i{1,3}|iv|v\d*|\d{1,2}|phase|version)$")  # II, 2, v2, phase ...
COUNTRY_PREFIX = 5  # "Mongolia"/"Mongolian", "Cambodia"/"Cambodian", "Tajikistan"/"Tajik"


def _singular(word: str) -> str:
    """systems -> system, resources -> resource; leaves "analysis", "access", "gis" alone."""
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "is", "us")):
        return word[:-1]
    return word


def _core_words(text: str, country: Optional[str]) -> list[str]:
    """The words that identify a tool: lowercase, singular, without version marks, the
    country's name or adjective, or (unless nothing else is left) generic words."""
    stem = (country or "").lower()[:COUNTRY_PREFIX]
    words = [_singular(w) for w in re.findall(r"[a-z0-9]+", text.lower())]
    words = [w for w in words if not VERSION.match(w) and not (len(stem) == COUNTRY_PREFIX and w.startswith(stem))]
    specific = [w for w in words if w not in GENERIC_WORDS]
    return specific or words


def tool_words(name: str, country: Optional[str] = None) -> set[str]:
    """The words that say which tool a name is, without acronyms ("MAHIS dashboard" has none,
    so it is just MAHIS): what two names sharing only an acronym must agree on."""
    words = set()
    for part in re.split(r"\s+/\s+", name):
        full = re.sub(r"\s*\(([^)]*)\)", "", part).strip()
        tokens = {t.lower() for t in re.findall(r"[A-Za-z0-9]+", full) if _is_acronym(t)}
        words |= {w[:5] for w in _core_words(full, country) if w not in tokens and w not in GENERIC_WORDS}
    return words


def tool_keys(name: str, country: Optional[str] = None) -> set[str]:
    """Every key a tool can be recognized by; two entries sharing a key are the same tool.

    "Mongolia Animal Health Information System (MAHIS) / MAHIS II" gives
    "animalhealthinformation" and "mahis"; "MAHIS dashboard" and "MAHIS-2" give "mahis";
    "Laboratory Information Management Systems (LIMS)" gives "laboratoryinformationmanagement"
    and "lims".
    """
    keys = set()
    for part in re.split(r"\s+/\s+", name):  # "MAHIS / MAHIS II": either name identifies it
        full = re.sub(r"\s*\(([^)]*)\)", "", part).strip()
        full = re.sub(r"^the\s+", "", full, flags=re.I)
        core = _core_words(full, country)
        if core:
            keys.add("".join(core))
        for inside in re.findall(r"\(([^)]*)\)", part):  # "(LIMS)", "(MAHIS-2)"
            acronym = re.sub(r"[-\s]*(?:\d+|[IVX]+)$", "", inside.strip())
            if _is_acronym(acronym):
                keys.add(_normalize(acronym))
        # A leading acronym followed only by generic or version words: "EWAR system",
        # "MAHIS II systems", "MAHIS dashboard".
        first, _, rest = full.partition(" ")
        rest_words = [_singular(w) for w in re.findall(r"[a-z0-9]+", rest.lower())]
        if _is_acronym(first) and all(w in GENERIC_WORDS or VERSION.match(w) for w in rest_words):
            keys.add(_normalize(re.sub(r"[-]?(?:\d+|[IVX]+)$", "", first)))
    return {k for k in keys if k}


# Acronyms of kinds of technology, not names of systems.
TECH_ACRONYMS = {"ict", "sms", "gis", "gps", "iot", "ai", "it", "ivr", "ussd", "erp", "api", "qr", "rfid", "mis"}


def is_named_tool(name: str) -> bool:
    """True if a name identifies a particular system (its own acronym, such as "MFoS" or
    "LIMS") rather than describing a kind of technology ("ICT platforms via SMS")."""
    tokens = re.findall(r"[A-Za-z][A-Za-z0-9-]*", name)
    return any((_is_acronym(t) or re.fullmatch(r"[A-Z][a-z]?[A-Z][A-Za-z]{0,6}", t))
               and _normalize(t) not in TECH_ACRONYMS for t in tokens)


# ─── Combining a group into one tool ─────────────────────────────────────────────────────


def merge_group(group: list[dict]) -> dict:
    """Combine every entry for one tool into a single record."""
    relevances = {e.get("relevance") for e in group}
    evidence = []
    for entry in group:
        for item in entry.get("evidence", []):
            if item not in evidence:
                evidence.append(item)
    descriptions = _distinct([e.get("description") for e in group])

    record = {
        "name": _best_name([e["name"] for e in group]),
        "other_names": _distinct([e["name"] for e in group]),
        "tool_type": _most_common([e.get("tool_type") for e in group]),
        "description": max(descriptions, key=len) if descriptions else None,
        "other_descriptions": descriptions,
        "operator": _distinct([e.get("operator") for e in group]),
        "website": _distinct([e.get("website") for e in group]),
        "origin": FROM_SOURCE if any(e["origin"] == FROM_SOURCE for e in group) else FROM_PROJECT,
        "relevance": "direct" if "direct" in relevances else ("indirect" if "indirect" in relevances else None),
        "status": sorted(
            ({"value": e["status"], "as_of": e.get("status_as_of"), "source": e["source_url"]}
             for e in group if e.get("status")),
            key=lambda s: s["as_of"] or "", reverse=True,
        ),
        "conflicts": [],
        # Web research cites several pages per entry: their evidence links count too.
        "sources": _distinct([e["source_url"] for e in group]
                             + [item.get("source_url") for e in group for item in e.get("evidence", [])]),
        "evidence": evidence,
        "unmatched_evidence_count": sum(e.get("unmatched_evidence_count", 0) for e in group),
        "verification_status": merge_status([e.get("verification_status") for e in group]),
    }
    for field in CONFLICT_FIELDS:
        values = _field_values(group, field)
        record[field] = values
        # Scale figures are free text, so any two different ones are worth a look.
        differ = _disagree(field, values) if field == "launch_date" else len(values) > 1
        if differ:
            record["conflicts"].append(field)
    for field in LIST_FIELDS:
        record[field] = _distinct([v for e in group for v in e.get(field, [])])
    return record


# ─── Writing ─────────────────────────────────────────────────────────────────────────────


def merge_tools(entries: list[dict], include_indirect: bool = False,
                country: Optional[str] = None) -> tuple[list[dict], list[dict]]:
    """Tool entries (own sources and project elements) -> (tools, left_out). No files, no Gemini.

    country: lets "Mongolian X" and "Mongolia X" match (optional).
    """
    groups = group_entries(entries, keys=lambda entry: tool_keys(entry["name"], country),
                           name=lambda entry: entry["name"], words=lambda entry: tool_words(entry["name"], country))
    tools = [merge_group(g) for g in groups]
    # A tool only mentioned in project documents, under generic names only, is not a findable
    # system; it stays in the project's "Digital elements" column.
    tools = [t for t in tools if t["origin"] == FROM_SOURCE or any(is_named_tool(n) for n in t["other_names"])]
    tools.sort(key=lambda t: (t["origin"] != FROM_SOURCE, -len(t["sources"]), t["name"].lower()))
    if include_indirect:
        return tools, []
    return ([t for t in tools if t["relevance"] != "indirect"],
            [t for t in tools if t["relevance"] == "indirect"])


def merge_digital(digital_documents: list[dict], project_documents: Optional[list[dict]] = None,
                  include_indirect: bool = False, country: Optional[str] = None) -> tuple[list[dict], list[dict]]:
    entries = tools_from(digital_documents) + project_elements_from(project_documents or [])
    return merge_tools(entries, include_indirect, country)


def run_merge(workspace: Workspace, include_indirect: bool = False,
              project_elements: bool = True) -> tuple[list[dict], list[dict]]:
    """Step 3 for a workspace: merge digital tools (plus tools named in its project
    documents, unless project_elements is False) and save JSON + CSV."""
    def read(path: Path) -> list[dict]:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    projects = read(workspace.extractions_file("Projects")) if project_elements else []
    tools, left_out = merge_digital(read(workspace.extractions_file("Digital")), projects, include_indirect,
                                    workspace.country)
    workspace.merged_json("Digital").parent.mkdir(parents=True, exist_ok=True)
    workspace.merged_json("Digital").write_text(json.dumps(tools, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    write_csv(tools, workspace.merged_csv("Digital"))
    return tools, left_out


COLUMNS = ["Type", "Name", "What it does", "Users", "Operator", "Funders / partners", "Linked projects",
           "Status", "Launch date", "Scale", "Locations", "Website", "Origin", "Conflicts", "Sources",
           "Relevance", "Evidence count", "Quotes not found", "Verification"]


def table_rows(tools: list[dict]) -> list[dict]:
    """One row per tool (also used by export_sheets.py). Values that differ show each with
    its source number."""
    rows = []
    for t in tools:
        refs = {url: n for n, url in enumerate(t["sources"], start=1)}
        rows.append({
            "Type": t["tool_type"] or "",
            "Name": t["name"],
            "What it does": t["description"] or "",
            "Users": "; ".join(t["users"]),
            "Operator": "; ".join(t["operator"]),
            "Funders / partners": "; ".join(t["funders"]),
            "Linked projects": "; ".join(t["linked_projects"]),
            "Status": status_cell(t["status"], refs),
            "Launch date": dates(t["launch_date"], refs),
            "Scale": cell(t["scale"], refs),
            "Locations": "; ".join(t["locations"]),
            "Website": "; ".join(t["website"]),
            "Origin": t["origin"],
            "Conflicts": ", ".join(t["conflicts"]),
            "Sources": sources_cell(t["sources"]),
            "Relevance": t["relevance"],
            "Evidence count": len(t["evidence"]),
            "Quotes not found": t["unmatched_evidence_count"],
            "Verification": STATUS_LABELS.get(t["verification_status"], t["verification_status"]),
        })
    return rows


def write_csv(tools: list[dict], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as file:  # utf-8-sig so Excel reads accents
        writer = csv.DictWriter(file, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(table_rows(tools))


def main() -> None:
    parser = argparse.ArgumentParser(description="Merge digital tools found across documents.")
    parser.add_argument("--country", default="Cambodia", help="country folder (default: Cambodia)")
    parser.add_argument("--input", type=Path, help="extraction JSON (default: extractions/digital.json)")
    parser.add_argument("--projects", type=Path, help="project extractions (default: extractions/projects.json)")
    parser.add_argument("--no-project-elements", action="store_true",
                        help="leave out digital systems that only appear inside project documents")
    parser.add_argument("--include-indirect", action="store_true", help="keep tools where livestock is a minor part")
    parser.add_argument("--out", type=Path, help="JSON output (default: merged/digital.json)")
    parser.add_argument("--csv", type=Path, help="CSV output (default: merged/digital.csv)")
    args = parser.parse_args()
    args.input = args.input or extractions_dir(args.country) / "digital.json"
    args.projects = args.projects or extractions_dir(args.country) / "projects.json"
    args.out = args.out or merged_dir(args.country) / "digital.json"
    args.csv = args.csv or merged_dir(args.country) / "digital.csv"

    inputs = [(args.input, load_tools)]
    if not args.no_project_elements:
        inputs.append((args.projects, load_project_elements))
    entries: list[dict] = []
    for path, loader in inputs:
        if not path.exists():
            print(f"No {show(path)} yet; skipping it")
            continue
        try:
            found = loader(path)
        except (OSError, json.JSONDecodeError, KeyError) as error:
            sys.exit(f"Couldn't read {show(path)}: {getattr(error, 'strerror', None) or error}")
        print(f"{len(found)} entries from {show(path)}")
        entries += found
    if not entries:
        sys.exit("Nothing to merge: run extract_digital.py (or extract_projects.py) first.")

    tools, indirect = merge_tools(entries, args.include_indirect, args.country)
    if indirect:
        print(f"Left out {len(indirect)} indirectly related (use --include-indirect to keep): "
              + ", ".join(t["name"] for t in indirect))

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(tools, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    write_csv(tools, args.csv)
    from_projects = sum(1 for t in tools if t["origin"] == FROM_PROJECT)
    conflicted = sum(1 for t in tools if t["conflicts"])
    print(f"{len(entries)} entries -> {len(tools)} tools ({from_projects} only from project documents, "
          f"{conflicted} with conflicting values)")
    print(f"Saved {show(args.out)} and {show(args.csv)}")


if __name__ == "__main__":
    main()
