#!/usr/bin/env python3
"""Step 4: export the merged sheets to one Excel workbook for review and sharing.

No Gemini calls; it only reformats what steps 3 produced, so rerun it as often as you like.

    in:  data/countries/<Country>/merged/organizations.json, projects.json, digital.json
         (any that are missing are skipped)
    out: data/countries/<Country>/<Country>_research.xlsx with tabs
         Organizations, Projects, Digital  the three research sheets (same columns as the CSVs)
         Conflicts     every value that differs between sources, one row per value, with its source
         Needs review  rows to check first: quotes not found, no evidence, conflicts
         Evidence      every quote behind every row: field, claim, quote, page, source link
         About         what the notation means and when the file was made

Run from backend/ (or anywhere):
    python src/export_sheets.py --country Cambodia
"""

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # so `common` imports work
import merge_digital
import merge_organizations
import merge_projects
from common.paths import country_dir, merged_dir, show

# sheet name, merged file, row builder, column order, name field
SHEETS = [
    ("Organizations", "organizations.json", merge_organizations.table_rows, merge_organizations.COLUMNS, "organization_name"),
    ("Projects", "projects.json", merge_projects.table_rows, merge_projects.COLUMNS, "project_name"),
    ("Digital", "digital.json", merge_digital.table_rows, merge_digital.COLUMNS, "name"),
]

WIDE = {"What they do (focus area)", "Activities", "What it does", "Digital elements", "Financing",
        "Contact person & details (public)", "Title", "Status", "Users", "Funders", "Implementers",
        "Linked projects", "Funders / partners", "Claim", "Quote", "Issue", "Value", "Scale"}
LINKS = {"Sources", "Source", "Website"}
HEADER_FILL = PatternFill("solid", fgColor="2F5D3A")  # dark green, like the research sheets
HEADER_FONT = Font(bold=True, color="FFFFFF")
TOP_WRAP = Alignment(vertical="top", wrap_text=True)
MAX_CELL = 32_000  # Excel's limit is 32,767 characters


def _clean(value):
    """Make a value safe for a cell: no control characters, no accidental formulas."""
    if not isinstance(value, str):
        return value
    value = ILLEGAL_CHARACTERS_RE.sub("", value)[:MAX_CELL]
    return "'" + value if value.startswith("=") else value


def add_table(wb: Workbook, title: str, columns: list[str], rows: list[dict], freeze: str = "C2") -> None:
    """A tab with a styled header, filters, frozen panes, wrapped text and clickable links."""
    ws = wb.create_sheet(title)
    ws.append(columns)
    for row in rows:
        ws.append([_clean(row.get(c, "")) for c in columns])
    for cell in ws[1]:
        cell.fill, cell.font, cell.alignment = HEADER_FILL, HEADER_FONT, TOP_WRAP
    for index, column in enumerate(columns, start=1):
        letter = get_column_letter(index)
        ws.column_dimensions[letter].width = 50 if column in WIDE or column in LINKS else 18
        for cell in ws[letter][1:]:
            cell.alignment = TOP_WRAP
            text = str(cell.value or "")
            if column in LINKS:  # link a cell holding one URL ("[1] https://..." counts)
                url = text.split("] ", 1)[-1].strip()
                if url.startswith("http") and "\n" not in text and " " not in url:
                    cell.hyperlink = url
                    cell.font = Font(color="0563C1", underline="single")
    ws.freeze_panes = freeze
    ws.auto_filter.ref = ws.dimensions


def conflict_rows(sheet: str, records: list[dict], name_field: str) -> list[dict]:
    """One row per differing value, so each can be checked at its source."""
    rows = []
    for record in records:
        for field in record.get("conflicts", []):
            for value in record[field]:
                for source in value["sources"]:
                    rows.append({"Sheet": sheet, "Name": record[name_field], "Field": field,
                                 "Value": value["value"], "Source": source})
    return rows


def review_rows(sheet: str, records: list[dict], name_field: str) -> list[dict]:
    """Rows a reviewer should look at first, with the reasons."""
    rows = []
    for record in records:
        issues = []
        if record.get("unmatched_evidence_count"):
            issues.append(f"{record['unmatched_evidence_count']} quote(s) not found in the source")
        if not record.get("evidence"):
            issues.append("no supporting quotes")
        if record.get("conflicts"):
            issues.append("sources disagree on " + ", ".join(record["conflicts"]))
        if record.get("origin") == merge_digital.FROM_PROJECT:
            issues.append("only mentioned in a project document; few details")
        if issues:
            rows.append({"Sheet": sheet, "Name": record[name_field], "Issue": "; ".join(issues),
                         "Sources": merge_projects.sources_cell(record.get("sources", []))})
    return rows


def evidence_rows(sheet: str, records: list[dict], name_field: str) -> list[dict]:
    return [
        {"Sheet": sheet, "Name": record[name_field], "Field": item.get("field", ""), "Claim": item.get("claim", ""),
         "Quote": item.get("supporting_text", ""), "Page": item.get("page"), "Source": item.get("source_url", "")}
        for record in records for item in record.get("evidence", [])
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description="Export the merged sheets to one Excel workbook.")
    parser.add_argument("--country", default="Cambodia", help="country folder (default: Cambodia)")
    parser.add_argument("--out", type=Path, help="output .xlsx (default: data/countries/<Country>/<Country>_research.xlsx)")
    args = parser.parse_args()
    folder = country_dir(args.country)
    output = args.out or folder / f"{folder.name}_research.xlsx"

    wb = Workbook()
    wb.remove(wb.active)
    conflicts, review, evidence, counts = [], [], [], []
    for sheet, filename, table_rows, columns, name_field in SHEETS:
        path = merged_dir(args.country) / filename
        if not path.exists():
            print(f"No {show(path)} yet; skipping the {sheet} tab")
            continue
        try:
            records = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            sys.exit(f"Couldn't read {show(path)}: {getattr(error, 'strerror', None) or error}")
        add_table(wb, sheet, columns, table_rows(records))
        conflicts += conflict_rows(sheet, records, name_field)
        review += review_rows(sheet, records, name_field)
        evidence += evidence_rows(sheet, records, name_field)
        counts.append(f"{sheet}: {len(records)} rows")
    if not counts:
        sys.exit("Nothing to export: run the merge scripts (step 3) first.")

    add_table(wb, "Conflicts", ["Sheet", "Name", "Field", "Value", "Source"], conflicts)
    add_table(wb, "Needs review", ["Sheet", "Name", "Issue", "Sources"], review)
    add_table(wb, "Evidence", ["Sheet", "Name", "Field", "Claim", "Quote", "Page", "Source"], evidence)

    about = wb.create_sheet("About")
    for line in [
        f"{folder.name} research, exported {date.today().isoformat()}",
        "; ".join(counts),
        "",
        "Every row is machine-extracted and marked needs_review until a person has checked it.",
        "[1], [2] ... refer to the numbered URLs in that row's Sources column.",
        'Values that differ between sources are all kept, e.g. "2030 [1] | 2029-12 [2]", and listed in Conflicts.',
        "Status is shown with the date it refers to, latest first.",
        "Evidence lists the exact quote behind each fact; Quotes not found counts quotes that could not be "
        "matched to the source text and should be checked by hand.",
    ]:
        about.append([line])
    about.column_dimensions["A"].width = 120
    about["A1"].font = Font(bold=True, size=13)

    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        wb.save(output)
    except PermissionError:
        sys.exit(f"Couldn't write {show(output)}: close it in Excel and run again.")
    print("; ".join(counts))
    print(f"{len(conflicts)} conflicting values, {len(review)} rows to review, {len(evidence)} quotes")
    print(f"Saved {show(output)}")


if __name__ == "__main__":
    main()
