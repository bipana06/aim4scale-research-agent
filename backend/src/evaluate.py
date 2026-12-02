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
from merge_digital import tool_keys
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
        if any(len(h) > 60 for h in headers):
            continue  # a sentence, not a header row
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


NAMED_ITEM = re.compile(r"^\s*(?:[-•*·]\s*)?(?P<name>[^:\n]{3,90}?)\s*:\s+\S")
BULLET = re.compile(r"^\s*[-•*·]\s+(?P<name>.{3,90}?)(?:\s+[-–—]\s+|\s*$)")


def read_narrative(ws) -> list[dict]:
    """Items from a sheet written as prose: "Name: description" lines and bullet points.
    Returns rows shaped like read_table's ({"name": ..., "text": the whole line})."""
    items = []
    for row in ws.iter_rows(values_only=True):
        for cell in row:
            for line in str(cell or "").splitlines():
                if not line.strip() or line.strip().startswith("http"):
                    continue
                named, bullet = NAMED_ITEM.match(line), BULLET.match(line)
                # "Name: description" lines; bullets without a colon only when short like a name
                match = named or (bullet if bullet and len(bullet["name"].split()) <= 8 else None)
                if match and len(match["name"].split()) <= 12:
                    items.append({"name": match["name"].strip(" -•*·"), "text": line.strip()})
    return items


def split_entities(cell) -> list[str]:
    """Entity names in a manual name cell: the first line (later lines are usually notes),
    split on ";" ("Alliance of Bioversity International and CIAT; ILRI (Asia)" is two)."""
    first = next((line for line in str(cell or "").splitlines() if line.strip()), "")
    return [part.strip(" .;") for part in first.split(";") if part.strip(" .;")]


# ─── Matching entities ───────────────────────────────────────────────────────────────────

SMALL_WORDS = {"of", "and", "the", "for", "in", "on", "to", "a", "an", "&"}
ACRONYM = re.compile(r"\b[A-Z][A-Za-z0-9+]*[A-Z][A-Za-z0-9+]*\b")


def _variants(name: str) -> list[str]:
    """The name, its core before a descriptive suffix (", World Bank", " -- NCBC Subproject",
    " — AsCGG ..."), and each side of "A and B" when both look like names."""
    variants = [name]
    for separator in (" -- ", " — ", " – ", ", "):
        if separator in name:
            variants.append(name.split(separator, 1)[0])
    if " and " in name and "," not in name:
        left, right = name.split(" and ", 1)
        if len(left.split()) >= 2 and len(right.split()) >= 2:
            variants += [left, right]
    return [v.strip() for v in variants if len(v.strip()) >= 2]


def _acronyms(name: str) -> set[str]:
    """Acronyms written in the name: "(FAO)", "NCBC", "AsCGG", "CamPPR"."""
    return {a.lower() for a in ACRONYM.findall(name) if 2 <= len(a) <= 10 and sum(c.isupper() for c in a) >= 2}


def _initials(name: str) -> str:
    """"Food and Agricultural Organization" -> "fao" (compared only with written acronyms)."""
    words = [w for w in re.findall(r"[A-Za-z]+", re.sub(r"\([^)]*\)", "", name)) if w.lower() not in SMALL_WORDS]
    return "".join(w[0] for w in words).lower() if len(words) >= 3 else ""


def _tokens(name: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", re.sub(r"\([^)]*\)", "", name.lower()))
    return {w[:-1] if len(w) > 4 and w.endswith("s") else w for w in words if w not in SMALL_WORDS}


COUNTRY: Optional[str] = None  # set by --country (or the auto workbook's name): "FAO Cambodia" = "FAO"


def _pair_score(category: str, a: str, b: str) -> float:
    if name_keys(a, COUNTRY) & name_keys(b, COUNTRY):
        return 1.0
    # Digital tools: the merge step's own tool rules ("Chamka" = "Chamka App", "EWAR" =
    # "EWAR system", plurals and version marks ignored).
    if category == "Digital" and tool_keys(a) & tool_keys(b):
        return 1.0
    acronyms_a, acronyms_b = _acronyms(a), _acronyms(b)
    if acronyms_a & acronyms_b:
        return 0.95
    if (_initials(a) and _initials(a) in acronyms_b) or (_initials(b) and _initials(b) in acronyms_a):
        return 0.9
    if category == "Projects" and similar_names(a, b):
        return 0.95
    ta, tb = _tokens(a), _tokens(b)
    if min(len(ta), len(tb)) >= 3 and len(ta & tb) / min(len(ta), len(tb)) >= 0.8:
        return 0.9
    na, nb = _normalize(re.sub(r"\([^)]*\)", "", a)), _normalize(re.sub(r"\([^)]*\)", "", b))
    return difflib.SequenceMatcher(None, na, nb).ratio() if na and nb else 0.0


def _name_score(category: str, a: str, b: str) -> float:
    """How surely two names are the same entity (1.0 = by the merge step's own rules).
    Lenient on purpose: it only decides scoring, and every match is listed for checking."""
    return max(_pair_score(category, x, y) for x in _variants(a) for y in _variants(b))


def match_entities(category: str, auto_names: list[str], manual_names: list[str]) -> list[tuple[int, int, float]]:
    """One-to-one matches (auto index, manual index, score), best pairs first."""
    pairs = []
    for i, a in enumerate(auto_names):
        for j, m in enumerate(manual_names):
            score = _name_score(category, a, m)
            if score >= FUZZY_RATIO:
                pairs.append((score, i, j))
    used_a, used_m, matches = set(), set(), []
    for score, i, j in sorted(pairs, key=lambda p: (-p[0], p[1], p[2])):
        if i not in used_a and j not in used_m:
            used_a.add(i)
            used_m.add(j)
            matches.append((i, j, score))
    return matches


# ─── Comparing fields ────────────────────────────────────────────────────────────────────

TEXT_FIELDS = {"focus", "contact"}  # free text: compared by shared words, not equality
# Generated columns whose values are looked for anywhere in the manual row, for manual
# sheets that keep dates, status or partners inside free text.
MENTION_COLUMNS = ["approval date", "start date", "end date", "status", "funders", "implementers",
                   "operator", "funders / partners", "linked projects", "launch date"]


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


def compare_field(field: str, auto_value, manual_value, text: bool = False) -> Optional[str]:
    if text:
        a, m = _tokens(str(auto_value or "")), _tokens(str(manual_value or ""))
        if not a and not m:
            return None
        if not a:
            return "missing in auto"
        if not m:
            return "only in auto"
        return "match" if len(a & m) / min(len(a), len(m)) >= 0.3 else "different"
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


def _auto_values(column: str, cell) -> list[str]:
    """What to look for in the manual text: years for dates, names for everything else."""
    text = re.sub(r"\[\d+\]", "", str(cell or ""))
    if "date" in column:
        return sorted(set(re.findall(r"\b(?:19|20)\d{2}\b", text)))
    return [v.strip(" .") for v in re.split(r"[|;\n]", text) if len(v.strip(" .")) >= 2]


def mentioned(value: str, manual_text: str) -> bool:
    if re.fullmatch(r"(19|20)\d{2}", value):
        return value in manual_text
    lowered = manual_text.lower()
    if any(k and k in _normalize(manual_text) for k in name_keys(value)):
        return True
    return any(re.search(rf"\b{re.escape(a)}\b", lowered) for a in _acronyms(value) | ({_initials(value)} - {""}))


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
        narrative = m_name is None
        if narrative:  # prose: take "Name: description" items and bullets
            m_rows = read_narrative(manual_ws)
            m_headers, m_name = ["name", "text"], "name"
        if not m_rows:
            report[category] = {"error": f"No entities found in manual sheet {manual_ws.title!r}"}
            continue
        a_headers, a_rows, a_name = read_table(auto_ws, category) if auto_ws is not None else ([], [], None)

        # One manual entity per name (a cell can list several); each keeps its row's text.
        manual = [(name, row) for row in m_rows for name in (split_entities(row[m_name]) if not narrative else [row[m_name]])]
        m_names = [name for name, _ in manual]
        a_names = [str(r[a_name]).strip() for r in a_rows] if a_name else []
        matches = match_entities(category, a_names, m_names)
        matched_m = {j for _, j, _ in matches}
        matched_a = {i for i, _, _ in matches}

        a_fields, m_fields = _field_columns(a_headers), ({} if narrative else _field_columns(m_headers))
        fields = {f: {"match": 0, "different": 0, "missing in auto": 0, "only in auto": 0}
                  for f in a_fields if f in m_fields}
        text_fields = TEXT_FIELDS | ({"type"} if category == "Projects" else set())
        mentions = {c: {"mentioned": 0, "not mentioned": 0} for c in MENTION_COLUMNS if c in a_headers}
        differences = []
        for i, j, _ in matches:
            m_row = manual[j][1]
            for field in fields:
                outcome = compare_field(field, a_rows[i].get(a_fields[field]), m_row.get(m_fields[field]),
                                        text=field in text_fields)
                if outcome:
                    fields[field][outcome] += 1
                    if outcome in ("different", "missing in auto"):
                        differences.append({"entity": m_names[j], "field": field, "outcome": outcome,
                                            "auto": a_rows[i].get(a_fields[field]), "manual": m_row.get(m_fields[field])})
            row_text = " ".join(str(v) for v in m_row.values() if v)
            for column in mentions:
                for value in _auto_values(column, a_rows[i].get(column)):
                    mentions[column]["mentioned" if mentioned(value, row_text) else "not mentioned"] += 1
        report[category] = {
            "manual_sheet": manual_ws.title,
            "auto_sheet": auto_ws.title if auto_ws is not None else None,
            "narrative": narrative,
            "manual_count": len(m_names),
            "auto_count": len(a_names),
            "matched_count": len(matches),
            "recall": round(len(matches) / len(m_names), 3) if m_names else None,
            "share_of_auto_in_manual": round(len(matches) / len(a_names), 3) if a_names else None,
            "matched": [{"auto": a_names[i], "manual": m_names[j], "score": round(s, 2)} for i, j, s in matches],
            "missed": [m_names[j] for j in range(len(m_names)) if j not in matched_m],
            "extra": [a_names[i] for i in range(len(a_names)) if i not in matched_a],
            "fields": fields,
            "mentions": {c: v for c, v in mentions.items() if sum(v.values())},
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
        note = "  (manual sheet is prose: items parsed from 'Name: description' lines; approximate)" if r["narrative"] else ""
        print(f"  manual {r['manual_count']} | auto {r['auto_count']} | matched {r['matched_count']} | recall {recall}{note}")
        for field, counts in r["fields"].items():
            compared = counts["match"] + counts["different"]
            agreement = f"{counts['match'] / compared:.0%} agree" if compared else "nothing to compare"
            print(f"  {field:13} {agreement:18} " + ", ".join(f"{k} {v}" for k, v in counts.items() if v))
        for column, counts in r.get("mentions", {}).items():
            total = sum(counts.values())
            print(f"  {column:18} {counts['mentioned']}/{total} generated values also appear in the manual row")
        for m in r["matched"]:
            if m["score"] < 1:
                print(f"  ~ matched {m['auto']!r} with {m['manual']!r} ({m['score']})")
        if r["missed"]:
            print(f"  missed ({len(r['missed'])}): " + "; ".join(r["missed"][:30]) + (" ..." if len(r["missed"]) > 30 else ""))
        if r["extra"]:
            print(f"  only in auto ({len(r['extra'])}): " + "; ".join(r["extra"][:30]) + (" ..." if len(r["extra"]) > 30 else ""))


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
    parser.add_argument("--country", help="country researched (default: from the auto workbook's name, "
                                          "e.g. Cambodia_research.xlsx)")
    args = parser.parse_args()
    global COUNTRY
    COUNTRY = args.country or args.auto.stem.split("_")[0] or None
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
