"""Export a session's current tables (with the user's edits) to Excel."""

from pathlib import Path

import export_sheets
import web_research
from app.services import records
from app.services.sessions import workspace


def export_session(session: dict) -> tuple[Path, dict]:
    """Write the latest edited tables to the session's workbook and return its path.

    Rows come from SQLite, not from the merged JSON files, so manual edits, added rows and
    deletions are what gets exported. Categories with no rows yet are left out.
    """
    ws = workspace(session)
    by_sheet = {}
    for category in records.SHEETS:
        rows = records.structured_records(session["id"], category)
        if rows or category in session["categories"]:
            by_sheet[category] = rows
    wb, counts = export_sheets.build_workbook(by_sheet, session["country"], export_sheets.documents_in(ws),
                                              web_research.coverage_notes(ws))
    output = ws.workbook
    output.parent.mkdir(parents=True, exist_ok=True)
    wb.save(output)
    return output, counts
