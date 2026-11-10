#!/usr/bin/env python3
"""Step 3 (digital): merge digital tools found across documents into one row per tool.

Tools are matched by name and acronym ("LIS" and "Livestock Information System (LIS)"), the
same way organizations are. Where documents disagree on the launch date or scale, every value
is kept with its source and the tool is flagged in the Conflicts column. Status is shown with
the date it refers to, latest first.

Digital systems mentioned inside project documents (the digital_elements of
extract_projects.py) are added too, marked "from project" with the project as the linked
project. They usually carry only a name and a quote; --no-project-elements leaves them out.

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
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # so `common` imports work
from common.paths import extractions_dir, merged_dir, show
from merge_organizations import _best_name, _distinct, _most_common, _normalize, group_entries
from merge_projects import _compatible, _disagree, _field_values  # shared value comparison

CONFLICT_FIELDS = ["launch_date", "scale"]
LIST_FIELDS = ["users", "funders", "linked_projects", "locations"]
FROM_PROJECT = "from project"
FROM_SOURCE = "own source"


# ─── Reading the extractions ─────────────────────────────────────────────────────────────


def load_tools(path: Path) -> list[dict]:
    """Flatten extract_digital.py output into one entry per tool per document."""
    data = json.loads(path.read_text(encoding="utf-8"))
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
    data = json.loads(path.read_text(encoding="utf-8"))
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
        "sources": _distinct([e["source_url"] for e in group]),
        "evidence": evidence,
        "unmatched_evidence_count": sum(e.get("unmatched_evidence_count", 0) for e in group),
        "verification_status": "needs_review",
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


def write_csv(tools: list[dict], path: Path) -> None:
    """One row per tool. Values that differ show each with its source number."""

    def cell(values: list[dict], refs: dict[str, int]) -> str:
        if not values:
            return ""
        if len(values) == 1:
            return values[0]["value"]
        return " | ".join(f"{v['value']} " + "".join(f"[{refs[s]}]" for s in v["sources"]) for v in values)

    def date(values: list[dict], refs: dict[str, int]) -> str:
        if values and all(_compatible(a["value"], b["value"]) for a in values for b in values):
            return max((v["value"] for v in values), key=len)  # all agree: show the most precise
        return cell(values, refs)

    columns = ["Type", "Name", "What it does", "Users", "Operator", "Funders / partners", "Linked projects",
               "Status", "Launch date", "Scale", "Locations", "Website", "Origin", "Conflicts", "Sources",
               "Relevance", "Evidence count", "Quotes not found", "Verification"]
    with path.open("w", newline="", encoding="utf-8-sig") as file:  # utf-8-sig so Excel reads accents
        writer = csv.DictWriter(file, fieldnames=columns)
        writer.writeheader()
        for t in tools:
            refs = {url: n for n, url in enumerate(t["sources"], start=1)}
            status = " | ".join(
                f"{s['value']}" + (f" (as of {s['as_of']})" if s["as_of"] else "") + f" [{refs[s['source']]}]"
                for s in t["status"]
            )
            writer.writerow({
                "Type": t["tool_type"] or "",
                "Name": t["name"],
                "What it does": t["description"] or "",
                "Users": "; ".join(t["users"]),
                "Operator": "; ".join(t["operator"]),
                "Funders / partners": "; ".join(t["funders"]),
                "Linked projects": "; ".join(t["linked_projects"]),
                "Status": status,
                "Launch date": date(t["launch_date"], refs),
                "Scale": cell(t["scale"], refs),
                "Locations": "; ".join(t["locations"]),
                "Website": "; ".join(t["website"]),
                "Origin": t["origin"],
                "Conflicts": ", ".join(t["conflicts"]),
                "Sources": " ".join(f"[{n}] {url}" for url, n in refs.items()),
                "Relevance": t["relevance"],
                "Evidence count": len(t["evidence"]),
                "Quotes not found": t["unmatched_evidence_count"],
                "Verification": t["verification_status"],
            })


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

    # group_entries matches on organization_name; give it the tool name under that key.
    groups = group_entries([{**e, "organization_name": e["name"]} for e in entries])
    tools = [merge_group(g) for g in groups]
    tools.sort(key=lambda t: (t["origin"] != FROM_SOURCE, -len(t["sources"]), t["name"].lower()))

    if not args.include_indirect:
        indirect = [t for t in tools if t["relevance"] == "indirect"]
        tools = [t for t in tools if t["relevance"] != "indirect"]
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
