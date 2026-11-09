"""Command-line entry point: `aim4scale <command> --country <Country>`.

Each spec step is its own command, so results can be reviewed before moving on:

    search      1. search the web, then triage to relevant links      (uses the model)
    sources        list links; `exclude` / `include` to adjust triage
    read        2. download sources (--retry to try failures again)
    add-document   add your own PDF or report
    extract     3. pull findings with quotes                          (uses the model)
    verify      4. check quotes, merge duplicates, flag conflicts
    summarize   5a. write the Summary themes                          (uses the model)
    sheets      5b. write the Excel workbook

Utilities: status, score, purge, taxonomy.

Every command except `taxonomy` works on one run, chosen by --country and --package.
--model picks the model for that command, e.g. --model gemini-3.1-pro-preview.
Command handlers are named cmd_<command> and take (session, run, args).
"""

import argparse
import sys
from collections import Counter
from pathlib import Path

from sqlalchemy import select

from aim4scale import config, db, documents, llm, research, sheets, verify
from aim4scale.db import Claim, Document, Entity
from aim4scale.evals import load_gold, score_projects
from aim4scale.taxonomy import load_taxonomy


def require_credentials():
    """Stop with a clear message before a model step if the chosen provider isn't set up."""
    problem = llm.check_credentials()
    if problem:
        sys.exit(f"This step calls {config.MODEL}. {problem}")
    print(f"Using {config.MODEL}")


# ─── Step 1: search and review ───────────────────────────────────────────────────────────


def cmd_search(session, run, args):
    """Search, then triage, and report how many links were kept."""
    require_credentials()
    print(f"Found {research.search(session, run)} new links.")
    kept, excluded = research.triage(session, run)
    print(f"Triage kept {kept} and excluded {excluded}. Review them with: aim4scale sources")


def cmd_sources(session, run, args):
    """List the run's sources: ID, status, how found, title and link. --status filters."""
    query = select(Document).where(Document.run_id == run.id).order_by(Document.id)
    if args.status:
        query = query.where(Document.status == args.status)
    for doc in session.scalars(query):
        print(f"{doc.id:>5} {doc.status:<11} {doc.found_via:<14} {doc.title or ''} | {doc.url}")


def _set_status(session, run, ids, status):
    """Set the status of sources by ID (shared by exclude and include)."""
    docs = session.scalars(select(Document).where(Document.run_id == run.id, Document.id.in_(ids))).all()
    for doc in docs:
        doc.status = status
        doc.error = None
    session.commit()
    print(f"Marked {len(docs)} source(s) {status}.")


def cmd_exclude(session, run, args):
    """Skip sources so they won't be downloaded or extracted."""
    _set_status(session, run, args.ids, "excluded")


def cmd_include(session, run, args):
    """Bring sources back (e.g. ones triage excluded) so `read` will download them."""
    _set_status(session, run, args.ids, "discovered")


# ─── Step 2: read ────────────────────────────────────────────────────────────────────────


def cmd_add_document(session, run, args):
    """Add a local PDF or HTML file, ready for extraction."""
    doc = documents.add_local_file(session, run.id, Path(args.path))
    print(f"Added {doc.url} ({doc.page_count} pages), ready for: aim4scale extract")


def cmd_read(session, run, args):
    """Download pending sources and list any that failed, with the reason."""
    results = documents.fetch_pending(session, run.id, retry_failed=args.retry)
    counts = Counter(d.status for d in results)
    print(f"Fetched {counts['fetched']}, failed {counts['failed']}.")
    for doc in results:
        if doc.status == "failed":
            print(f"  {doc.id}: {doc.url}\n    {doc.error}")


# ─── Steps 3–5 ───────────────────────────────────────────────────────────────────────────


def cmd_extract(session, run, args):
    """Extract findings from every downloaded, not-yet-extracted source."""
    require_credentials()
    print(f"Saved {research.extract(session, run)} findings.")


def cmd_verify(session, run, args):
    """Run all checks and print the counts."""
    report = verify.verify(session, run.id)
    print(
        f"Merged {report.merged_entities} duplicates. Findings: {report.corroborated} corroborated, "
        f"{report.verified} verified, {report.unverified} unverified. Conflicts: {report.conflicts}."
    )


def cmd_summarize(session, run, args):
    """Write the Summary sheet themes from checked findings."""
    require_credentials()
    print(f"Wrote {research.summarize(session, run)} summary themes.")


def cmd_sheets(session, run, args):
    """Write the Excel workbook and print where it went."""
    print(f"Wrote {sheets.build_workbook(session, run)}")


# ─── Utilities ───────────────────────────────────────────────────────────────────────────


def cmd_purge(session, run, args):
    """Delete downloaded files past retention (--days overrides the default)."""
    print(f"Removed {documents.purge_expired(session, args.days)} expired document files.")


def cmd_score(session, run, args):
    """Compare the run's projects with a human answer key (--gold path/to/key.yaml)."""
    # Database field name -> answer-key field name
    field_map = {"status": "status", "approved_date": "approved", "end_date": "end", "financing_usd": "financing_usd"}

    # Build one dict per project from its checked findings
    predicted = []
    projects = session.scalars(select(Entity).where(Entity.run_id == run.id, Entity.sheet == "project"))
    for entity in projects:
        row = {"name": entity.name, "external_id": entity.external_id}
        for claim in entity.claims:
            if claim.field in field_map and claim.verification != "unverified":
                row[field_map[claim.field]] = claim.value
        predicted.append(row)

    score = score_projects(load_gold(Path(args.gold)), predicted)
    print(f"Recall: {score.recall:.0%} ({len(score.found)} found, {len(score.missed)} missed)")
    for name in score.field_totals:
        print(f"  {name}: {score.field_accuracy(name):.0%}")
    print("Missed:", *score.missed, sep="\n  ")
    print("Not in the answer key (review by hand):", *score.extras, sep="\n  ")


def cmd_status(session, run, args):
    """Counts of sources by status, rows by sheet, and findings by verification label."""
    docs = Counter(session.scalars(select(Document.status).where(Document.run_id == run.id)))
    claims = Counter(session.scalars(select(Claim.verification).join(Entity).where(Entity.run_id == run.id)))
    entities = Counter(session.scalars(select(Entity.sheet).where(Entity.run_id == run.id)))
    print(f"{run.country} / {run.package}\nSources: {dict(docs)}\nRows: {dict(entities)}\nFindings: {dict(claims)}")


def cmd_taxonomy(args):
    """Print a package's components and activities. Needs no country or database."""
    taxonomy = load_taxonomy(args.package)
    print(taxonomy.name)
    for component in taxonomy.components:
        print(f"\n{component.id}  {component.name}")
        for activity in component.activities:
            print(f"  {activity.id:<7} {activity.name}")


# ─── Argument parsing ────────────────────────────────────────────────────────────────────


def main():
    """Parse the command line, open the database and run the chosen command."""
    parser = argparse.ArgumentParser(prog="aim4scale")
    sub = parser.add_subparsers(required=True)

    def step(name, func, help):
        """Register a command that works on a run (so it takes --country and --package)."""
        p = sub.add_parser(name, help=help)
        p.add_argument("--country", required=True)
        p.add_argument("--package", default="livestock")
        p.add_argument("--model", help=f"Model for this command (default: {config.MODEL})")
        p.set_defaults(step=func)
        return p

    # Commands in pipeline order, with any extra arguments they take
    step("search", cmd_search, "1. Search the web and narrow to relevant links")
    step("sources", cmd_sources, "List sources").add_argument("--status")
    step("exclude", cmd_exclude, "Skip sources").add_argument("ids", nargs="+", type=int)
    step("include", cmd_include, "Bring back excluded sources").add_argument("ids", nargs="+", type=int)
    step("add-document", cmd_add_document, "Add your own PDF or report").add_argument("path")
    step("read", cmd_read, "2. Download sources").add_argument("--retry", action="store_true")
    step("extract", cmd_extract, "3. Extract findings from read sources")
    step("verify", cmd_verify, "4. Check quotes, merge duplicates, flag conflicts")
    step("summarize", cmd_summarize, "5a. Write the summary from checked findings")
    step("sheets", cmd_sheets, "5b. Produce the Excel research sheets")
    step("status", cmd_status, "Show progress for a country")
    step("score", cmd_score, "Score against a human answer key").add_argument("--gold", required=True)
    step("purge", cmd_purge, "Delete expired document files").add_argument("--days", type=int)

    # taxonomy doesn't need a run or the database
    p = sub.add_parser("taxonomy", help="Show a package's components and activities")
    p.add_argument("package", default="livestock", nargs="?")
    p.set_defaults(plain=cmd_taxonomy)

    args = parser.parse_args()
    if hasattr(args, "plain"):
        return args.plain(args)
    if args.model:
        config.MODEL = args.model  # The llm module reads this on every call

    engine = db.init_db()
    with db.session(engine) as session:
        run = research.get_run(session, args.country, args.package)
        try:
            args.step(session, run, args)
        except llm.LLMError as e:
            # Search, triage and summary stop on a model failure; progress so far is saved.
            sys.exit(f"Model call failed: {e}")


if __name__ == "__main__":
    main()
