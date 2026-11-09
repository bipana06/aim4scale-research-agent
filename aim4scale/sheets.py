"""Produce step: research sheets in the layout of the team's existing workbooks."""

from collections import defaultdict
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from sqlalchemy import select
from sqlalchemy.orm import Session

from aim4scale import config
from aim4scale.db import Claim, Document, Entity, Run
from aim4scale.taxonomy import load_taxonomy

NOT_FOUND = "Not found"
NEEDS_CHECK = "[Requires verification] "
CONFLICT = "[Sources disagree] "
HEADER_FILL = PatternFill("solid", fgColor="3F6B4F")
HEADER_FONT = Font(bold=True, color="FFFFFF")

# Column title -> claim field. Columns after these are built per row.
ORGANIZATION_COLUMNS = {
    "Type": "type",
    "What they do (focus area)": "focus_area",
    "Location(s) of work": "location",
    "Contact person (public)": "contact_person",
    "Title": "contact_title",
    "Organization Email": "email",
    "Phone Number": "phone",
    "Website": "website",
}
PROJECT_COLUMNS = {
    "Category": "category",
    "Status": "status",
    "Approved": "approved_date",
    "Start": "start_date",
    "End": "end_date",
    "Financing (USD)": "financing_usd",
    "What is being implemented": "description",
    "Coverage": "coverage",
    "Documented progress": "progress",
    "Digital relevance": "digital_relevance",
    "Funders": "funder",
    "Involved Organization/s": "implementer",
    "Package activities": "activity_tag",
}


def cell_value(claims: list[Claim]) -> str:
    """Join a field's distinct values, flagging anything that isn't verified or agreed."""
    if not claims:
        return NOT_FOUND
    checked = [c for c in claims if c.verification in ("verified", "corroborated")]
    prefix = "" if checked else NEEDS_CHECK
    if any(c.conflict for c in claims):
        prefix = CONFLICT
    distinct = dict.fromkeys(c.value.strip() for c in (checked or claims))
    return prefix + "; ".join(distinct)


def _row(entity: Entity, columns: dict[str, str]) -> tuple[list[str], str, str]:
    by_field = defaultdict(list)
    for claim in entity.claims:
        by_field[claim.field].append(claim)
    values = [cell_value(by_field[field]) for field in columns.values()]
    sources = "\n".join(dict.fromkeys(c.document.url for c in entity.claims))
    missing = [title for title, field in columns.items() if not by_field[field]]
    gaps = f"Not found: {', '.join(missing)}" if missing else ""
    return values, sources, gaps


def _write_table(sheet, headers: list[str], rows: list[list]) -> None:
    sheet.append(headers)
    for cell in sheet[sheet.max_row]:
        cell.fill, cell.font = HEADER_FILL, HEADER_FONT
    for row in rows:
        sheet.append(row)
    for column in sheet.columns:
        sheet.column_dimensions[column[0].column_letter].width = 32
        for cell in column:
            cell.alignment = Alignment(wrap_text=True, vertical="top")


def _entities(session: Session, run_id: int, sheet: str) -> list[Entity]:
    return session.scalars(
        select(Entity).where(Entity.run_id == run_id, Entity.sheet == sheet).order_by(Entity.name)
    ).all()


def coverage_rows(session: Session, run: Run) -> list[list[str]]:
    """Package activities against projects: no projects is a gap, several is possible overlap."""
    by_tag = defaultdict(set)
    for project in _entities(session, run.id, "project"):
        for claim in project.claims:
            if claim.field == "activity_tag" and claim.verification != "unverified":
                by_tag[claim.value.strip()].add(project.name)
    rows = []
    for component in load_taxonomy(run.package).components:
        for activity in component.activities:
            projects = sorted(by_tag[activity.id])
            label = "Gap" if not projects else "Possible overlap" if len(projects) > 1 else "Covered"
            rows.append([f"{activity.id} {activity.name}", label, "\n".join(projects)])
    return rows


def build_workbook(session: Session, run: Run, path: Path | None = None) -> Path:
    workbook = Workbook()

    organizations = workbook.active
    organizations.title = f"Organizations in {run.country}"[:31]
    rows = []
    for entity in _entities(session, run.id, "organization"):
        values, sources, gaps = _row(entity, ORGANIZATION_COLUMNS)
        rows.append([values[0], entity.name, *values[1:], sources, gaps])
    columns = list(ORGANIZATION_COLUMNS)
    _write_table(organizations, [columns[0], "Organization", *columns[1:], "Source", "Gaps"], rows)

    projects = workbook.create_sheet("Projects Being Implemented")
    rows = []
    for entity in _entities(session, run.id, "project"):
        values, sources, gaps = _row(entity, PROJECT_COLUMNS)
        rows.append([values[0], entity.name, entity.external_id or NOT_FOUND, *values[1:], sources, gaps])
    columns = list(PROJECT_COLUMNS)
    _write_table(projects, [columns[0], "Project", "Project ID", *columns[1:], "Source", "Gaps"], rows)

    summary = workbook.create_sheet("Summary")
    claims = {c.id: c for c in session.scalars(select(Claim).join(Entity).where(Entity.run_id == run.id))}
    rows = []
    for theme in run.summary or []:
        urls = dict.fromkeys(claims[i].document.url for i in theme["claim_ids"] if i in claims)
        rows.append([theme["theme"], theme["evidence"], theme.get("interpretation") or "", "\n".join(urls)])
    _write_table(summary, ["Theme", "Evidence", "Interpretation", "Source"], rows)
    summary.append([])
    _write_table(summary, ["Package activity", "Coverage", "Projects"], coverage_rows(session, run))

    register = workbook.create_sheet("Sources")
    documents = session.scalars(select(Document).where(Document.run_id == run.id)).all()
    _write_table(
        register,
        ["Title", "URL", "Found via", "Status", "Accessed", "Error"],
        [
            [d.title, d.url, d.found_via, d.status, str(d.fetched_at or ""), d.error or ""]
            for d in documents
        ],
    )

    if path is None:
        config.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        path = config.OUTPUT_DIR / f"Research ({run.country}).xlsx"
    workbook.save(path)
    return path
