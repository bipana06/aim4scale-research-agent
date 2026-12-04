"""Export a session's current tables (with the user's edits) to Excel."""

from pathlib import Path
from typing import Optional

import export_sheets
import web_research
from app.services import records
from app.services.sessions import workspace


def export_session(session: dict, sheets: Optional[list[str]] = None) -> tuple[Path, dict]:
    """Write the latest edited tables to the session's workbook and return its path.

    Rows come from SQLite, not from the merged JSON files, so manual edits, added rows and
    deletions are what gets exported. Categories with no rows yet are left out. sheets limits
    the export to those categories (e.g. ["Organizations"]); they go to a separate file so the
    full workbook is untouched. Raises ValueError for an unknown sheet.
    """
    ws = workspace(session)
    unknown = [s for s in sheets or [] if s not in records.SHEETS]
    if unknown:
        raise ValueError(f"Unknown sheet(s): {', '.join(unknown)}. Choose from {', '.join(records.SHEETS)}.")
    chosen = [c for c in records.SHEETS if not sheets or c in sheets]
    by_sheet = {}
    for category in chosen:
        rows = records.structured_records(session["id"], category)
        if rows or category in session["categories"] or sheets:
            by_sheet[category] = rows
    wb, counts = export_sheets.build_workbook(by_sheet, session["country"], export_sheets.documents_in(ws),
                                              web_research.coverage_notes(ws))
    output = ws.workbook
    if len(chosen) < len(records.SHEETS):
        output = output.with_name(f"{output.stem}_{'_'.join(c.lower() for c in chosen)}{output.suffix}")
    output.parent.mkdir(parents=True, exist_ok=True)
    wb.save(output)
    return output, counts
