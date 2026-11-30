#!/usr/bin/env python3
"""Compare an automatically produced research workbook with a manually produced one.

    python src/evaluate.py --auto  data/countries/Cambodia/sessions/<id>/Cambodia_research.xlsx \
                           --manual ../documents/cambodia_manual_research.xlsx
    python src/evaluate.py --auto A.xlsx --manual M.xlsx --out report.xlsx
    python src/evaluate.py --auto A.xlsx --manual M.xlsx --sheet-map "Organizations=Stakeholders"

For each category (Organizations, Projects, Digital) it finds the matching sheet in both
workbooks, matches entities by name (same rules as the merge step: acronyms, "The ...",
leading acronyms, plus fuzzy matching), and reports:
    recall      share of the manual entities the pipeline found
    matched / extra / missed entities by name
    field agreement for columns both sheets have (type, website, email, phone, dates...):
                match, different, missing in auto, only in auto
"Extra" entities are not necessarily wrong: the manual sheet may not be complete. Use them
to judge precision by hand. No Gemini calls; works for any country.
"""

import argparse
import difflib
import re
import sys
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from openpyxl import Workbook, load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # so `common` imports work
from merge_organizations import _normalize, name_keys
from merge_projects import similar_names

CATEGORIES = {
    # category: (words that identify its sheet, header names of the entity name column, best first)
    "Organizations": (["organi", "stakeholder", "actor", "institution"],
                      ["organization", "organisation", "organization name", "name", "institution", "agency"]),
    "Projects": (["project", "programme", "program", "investment"],
                 ["project", "project name", "project title", "programme", "program", "name", "title"]),
    "Digital": (["digital", "tool", "ict", "system", "platform", "service"],
                ["name", "tool", "tool name", "system", "platform", "service", "digital tool"]),
}

# Field -> header spellings, so differently named columns of the two sheets are compared.
FIELD_SYNONYMS = {
    "type": ["type", "organization type", "organisation type", "category", "tool type"],
    "website": ["website", "web", "url", "web site", "link"],
    "email": ["email", "e-mail", "organization email", "organisation email", "contact email"],
    "phone": ["phone", "phone number", "telephone", "tel", "contact number"],
    "focus": ["what they do (focus area)", "focus area", "focus", "description", "what it does", "role"],
    "contact": ["contact person & details (public)", "contact person", "contact", "focal point"],
    "project id": ["project id", "id", "project number"],
    "start date": ["start date", "start", "effective date"],
    "end date": ["end date", "closing date", "end", "completion date"],
    "status": ["status"],
    "financing": ["financing", "budget", "amount", "funding", "total cost"],
    "funders": ["funders", "funder", "donor", "donors", "funded by", "funders / partners"],
    "implementers": ["implementers", "implementer", "implementing agency", "executing agency", "implementing partner"],
    "operator": ["operator", "owner", "operated by", "managed by"],
}
FUZZY_RATIO = 0.86


# ─── Reading a sheet ─────────────────────────────────────────────────────────────────────


def _header(text) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip().lower())


def find_sheet(wb, category: str, override: Optional[str] = None):
    if override:
        return wb[override] if override in wb.sheetnames else None
    words = CATEGORIES[category][0]
    for name in wb.sheetnames:  # an exact sheet name wins
        if name.strip().lower() in (category.lower(), category.lower().rstrip("s")):
            return wb[name]
    for name in wb.sheetnames:  # words match at word starts ("ICT tools", not "Conflicts")
        if any(re.search(rf"\b{w}", name.lower()) for w in words):
            return wb[name]
    return None


def read_table(ws, category: str) -> tuple[list[str], list[dict], Optional[str]]:
    """(headers, rows, name column). The header row is the first of the top 15 rows that has
    a recognizable name column (manual sheets often start with title rows)."""
    rows = list(ws.iter_rows(values_only=True))
    name_headers = CATEGORIES[category][1]
    for index, row in enumerate(rows[:15]):
        headers = [_header(c) for c in row]
        name_col = next((h for wanted in name_headers for h in headers if h == wanted), None)
        if name_col is None:
            name_col = next((h for wanted in name_headers for h in headers if h and wanted in h), None)
        if name_col and sum(1 for h in headers if h) >= 2:
            body = []
            for values in rows[index + 1:]:
                record = {h: v for h, v in zip(headers, values) if h}
                if str(record.get(name_col) or "").strip():
                    body.append(record)
            return headers, body, name_col
    return [], [], None


# ─── Matching entities ───────────────────────────────────────────────────────────────────


def _name_score(category: str, a: str, b: str) -> float:
    """1.0 for the same entity by the merge step's rules, else a fuzzy similarity."""
    if name_keys(a) & name_keys(b):
        return 1.0
    if category == "Projects" and similar_names(a, b):
        return 0.95
    na, nb = _normalize(re.sub(r"\([^)]*\)", "", a)), _normalize(re.sub(r"\([^)]*\)", "", b))
    return difflib.SequenceMatcher(None, na, nb).ratio() if na and nb else 0.0


def match_entities(category: str, auto_names: list[str], manual_names: list[str]) -> list[tuple[int, int, float]]:
    """One-to-one matches (auto index, manual index, score), best pairs first."""
    pairs = []
    for i, a in enumerate(auto_names):
        for j, m in enumerate(manual_names):
            score = _name_score(category, a, m)
            if score >= FUZZY_RATIO:
                pairs.append((score, i, j))
    used_a, used_m, matches = set(), set(), []
    for score, i, j in sorted(pairs, reverse=True):
        if i not in used_a and j not in used_m:
            used_a.add(i)
            used_m.add(j)
            matches.append((i, j, score))
    return matches


# ─── Comparing fields ────────────────────────────────────────────────────────────────────


def _field_columns(headers: list[str]) -> dict[str, str]:
    out = {}
    for field, spellings in FIELD_SYNONYMS.items():
        column = next((h for s in spellings for h in headers if h == s), None)
        if column:
            out[field] = column
    return out


def _clean_value(field: str, value) -> str:
    text = re.sub(r"\[\d+\]", "", str(value or "")).strip()
    if field == "website":
        hosts = [urlparse(u if "://" in u else "http://" + u).netloc.lower().removeprefix("www.")
                 for u in re.findall(r"[\w./:-]+\.[a-z]{2,}[\w./-]*", text.lower())]
        return " ".join(sorted(set(hosts)))
    if field in ("email", "phone"):
        return " ".join(sorted(set(re.findall(r"[\w.+-]+@[\w.-]+" if field == "email" else r"\d{6,}",
                                              text.lower().replace(" ", "").replace("-", "")))))
    return _normalize(text)


def compare_field(field: str, auto_value, manual_value) -> Optional[str]:
    a, m = _clean_value(field, auto_value), _clean_value(field, manual_value)
    if not a and not m:
        return None
    if not a:
        return "missing in auto"
    if not m:
        return "only in auto"
    if a == m or a in m or m in a or (set(a.split()) & set(m.split()) and field in ("website", "email", "phone")):
        return "match"
    return "different"


# ─── Evaluation ──────────────────────────────────────────────────────────────────────────


def evaluate(auto_path: Path, manual_path: Path, sheet_map: Optional[dict[str, str]] = None) -> dict:
    """Compare the two workbooks. Returns {category: {...metrics and lists...}}."""
    auto_wb = load_workbook(auto_path, read_only=True, data_only=True)
    manual_wb = load_workbook(manual_path, read_only=True, data_only=True)
    report = {}
    for category in CATEGORIES:
        manual_ws = find_sheet(manual_wb, category, (sheet_map or {}).get(category))
        auto_ws = find_sheet(auto_wb, category)
        if manual_ws is None:
            continue
        m_headers, m_rows, m_name = read_table(manual_ws, category)
        a_headers, a_rows, a_name = read_table(auto_ws, category) if auto_ws is not None else ([], [], None)
        if not m_name:
            report[category] = {"error": f"No name column found in manual sheet {manual_ws.title!r}"}
            continue
        m_names = [str(r[m_name]).strip() for r in m_rows]
        a_names = [str(r[a_name]).strip() for r in a_rows] if a_name else []
        matches = match_entities(category, a_names, m_names)
        matched_m = {j for _, j, _ in matches}
        matched_a = {i for i, _, _ in matches}

        a_fields, m_fields = _field_columns(a_headers), _field_columns(m_headers)
        fields = {f: {"match": 0, "different": 0, "missing in auto": 0, "only in auto": 0}
                  for f in a_fields if f in m_fields}
        differences = []
        for i, j, _ in matches:
            for field in fields:
                outcome = compare_field(field, a_rows[i].get(a_fields[field]), m_rows[j].get(m_fields[field]))
                if outcome:
                    fields[field][outcome] += 1
                    if outcome in ("different", "missing in auto"):
                        differences.append({"entity": m_names[j], "field": field, "outcome": outcome,
                                            "auto": a_rows[i].get(a_fields[field]), "manual": m_rows[j].get(m_fields[field])})
        report[category] = {
            "manual_sheet": manual_ws.title,
            "auto_sheet": auto_ws.title if auto_ws is not None else None,
            "manual_count": len(m_names),
            "auto_count": len(a_names),
            "matched_count": len(matches),
            "recall": round(len(matches) / len(m_names), 3) if m_names else None,
            "share_of_auto_in_manual": round(len(matches) / len(a_names), 3) if a_names else None,
            "matched": [{"auto": a_names[i], "manual": m_names[j], "score": round(s, 2)} for i, j, s in matches],
            "missed": [m_names[j] for j in range(len(m_names)) if j not in matched_m],
            "extra": [a_names[i] for i in range(len(a_names)) if i not in matched_a],
            "fields": fields,
            "differences": differences,
        }
    return report


def print_report(report: dict) -> None:
    for category, r in report.items():
        print(f"\n== {category}")
        if "error" in r:
            print(f"  {r['error']}")
            continue
        recall = f"{r['recall']:.0%}" if r["recall"] is not None else "n/a"
        print(f"  manual {r['manual_count']} | auto {r['auto_count']} | matched {r['matched_count']} | recall {recall}")
        for field, counts in r["fields"].items():
            compared = counts["match"] + counts["different"]
            agreement = f"{counts['match'] / compared:.0%} agree" if compared else "nothing to compare"
            print(f"  {field:13} {agreement:18} " + ", ".join(f"{k} {v}" for k, v in counts.items() if v))
        if r["missed"]:
            print(f"  missed ({len(r['missed'])}): " + "; ".join(r["missed"][:25]) + (" ..." if len(r["missed"]) > 25 else ""))
        if r["extra"]:
            print(f"  only in auto ({len(r['extra'])}): " + "; ".join(r["extra"][:25]) + (" ..." if len(r["extra"]) > 25 else ""))


def write_report(report: dict, path: Path) -> None:
    wb = Workbook()
    summary = wb.active
    summary.title = "Summary"
    summary.append(["Category", "Manual", "Auto", "Matched", "Recall", "Share of auto in manual"])
    for category, r in report.items():
        if "error" not in r:
            summary.append([category, r["manual_count"], r["auto_count"], r["matched_count"], r["recall"],
                            r["share_of_auto_in_manual"]])
    sheets = {"Matched": ["Category", "Auto", "Manual", "Score"], "Missed": ["Category", "Manual entity"],
              "Only in auto": ["Category", "Auto entity"], "Field differences": ["Category", "Entity", "Field", "Outcome", "Auto", "Manual"]}
    for title, header in sheets.items():
        ws = wb.create_sheet(title)
        ws.append(header)
    for category, r in report.items():
        if "error" in r:
            continue
        for m in r["matched"]:
            wb["Matched"].append([category, m["auto"], m["manual"], m["score"]])
        for name in r["missed"]:
            wb["Missed"].append([category, name])
        for name in r["extra"]:
            wb["Only in auto"].append([category, name])
        for d in r["differences"]:
            wb["Field differences"].append([category, d["entity"], d["field"], d["outcome"],
                                            str(d["auto"] or ""), str(d["manual"] or "")])
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare an auto-produced research workbook with a manual one.")
    parser.add_argument("--auto", required=True, type=Path, help="workbook produced by the pipeline or the app")
    parser.add_argument("--manual", required=True, type=Path, help="workbook researched by hand (the reference)")
    parser.add_argument("--sheet-map", default="", help='manual sheet names if not detected, e.g. "Organizations=Stakeholders;Projects=Investments"')
    parser.add_argument("--out", type=Path, help="also write the full comparison to this .xlsx")
    args = parser.parse_args()
    sheet_map = dict(part.split("=", 1) for part in args.sheet_map.split(";") if "=" in part)
    for path in (args.auto, args.manual):
        if not path.exists():
            sys.exit(f"No such file: {path}")
    report = evaluate(args.auto, args.manual, sheet_map)
    if not report:
        sys.exit("No Organizations, Projects or Digital sheet found in the manual workbook; use --sheet-map.")
    print_report(report)
    if args.out:
        write_report(report, args.out)
        print(f"\nSaved {args.out}")


if __name__ == "__main__":
    main()
