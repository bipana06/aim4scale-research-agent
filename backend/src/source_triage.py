#!/usr/bin/env python3
"""Step 1.5: triage. Score step 1's sources so step 2 only reads the promising ones.

Works only from what step 1 already saved (title, snippet, domain); no document is opened.
Gemini scores about 40 sources per call, 0-3, with a one-line reason.

    in:  data/countries/<Country>/sources/<category>_sources.csv
    out: data/countries/<Country>/sources/<category>_triaged.csv (+ .json)
         same rows, best first, plus triage_rank, triage_score, triage_label,
         triage_reason and read (yes/no). Step 2 reads this file when it exists
         and skips rows marked read = no. Edit the read column by hand if you like.

Run from backend/ (or anywhere):
    python src/source_triage.py --country Cambodia --category Organizations
    python src/source_triage.py --country Cambodia --category Projects --top 30
    python src/source_triage.py --country Cambodia --model gemini-3.1-flash-lite

Rerunning keeps earlier scores (matched by URL) and only scores new rows; --rescore
scores everything again.
"""

import argparse
import csv
import json
import os
import re
import sys
from pathlib import Path
from google.genai import errors, types
from pydantic import BaseModel, Field, ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # so `common` imports work
from common.env import gemini_model, load_env, triage_model
from common.llm import get_client
from common.paths import Workspace, show, sources_csv, triaged_csv
from typing import Optional

BATCH_SIZE = 40
LABELS = {3: "high", 2: "medium", 1: "low", 0: "irrelevant"}
UNSCORED = "unscored"
UNREADABLE = "unreadable"
# Sites that show a login wall instead of the page, so step 2 can never read them. Their
# rows are marked read = no without a Gemini call; the snippet alone is not evidence.
LOGIN_WALLED = ("facebook.com", "instagram.com", "linkedin.com", "x.com", "twitter.com", "tiktok.com")


# Index pages (tag, category, archive, search results) list other pages but rarely describe
# anything themselves; in tests they were read and yielded nothing.
LISTING_PAGE = re.compile(r"/(tags?|category|categories|archives?|search|author|topics?)(/|$)|/page/\d+|[?&](s|q|search|page)=", re.I)


def _listing_page(row: dict) -> bool:
    from urllib.parse import urlparse
    parsed = urlparse(row.get("url", ""))
    return bool(LISTING_PAGE.search(parsed.path + ("?" + parsed.query if parsed.query else "")))


def _login_walled(row: dict) -> bool:
    host = (row.get("domain") or "").lower()
    if not host:
        from urllib.parse import urlparse
        host = urlparse(row.get("url", "")).netloc.lower()
    return any(host == d or host.endswith("." + d) for d in LOGIN_WALLED)
NEW_COLUMNS = ["triage_rank", "triage_score", "triage_label", "triage_reason", "read"]

# What "high" (3) means for each category; medium/low/irrelevant are the same for all.
HIGH_MEANS = {
    "Organizations": "likely to name and describe organizations doing {sector} work in {country} "
                     "(e.g. a project report, ministry page, NGO or company page)",
    "Projects": "likely to describe a specific {sector} project or program in {country} "
                "(e.g. project documents, evaluations, donor project pages, progress reports)",
    "Digital": "likely to describe a digital platform, app, information system or digital "
               "service for {sector} in {country}",
    "Policy": "likely to be or describe a {sector} policy, strategy, law or plan in {country}",
}


# ─── What Gemini must return ─────────────────────────────────────────────────────────────


class Score(BaseModel):
    id: int
    score: int = Field(ge=0, le=3)
    reason: str


class BatchScores(BaseModel):
    scores: list[Score]


# ─── Scoring ─────────────────────────────────────────────────────────────────────────────


def _prompt(rows: list[tuple[int, dict]], country: str, sector: str, category: str, focus: str = "") -> str:
    """The scoring request for one batch. Rows are referred to by ID, never by URL."""
    high = HIGH_MEANS.get(category, HIGH_MEANS["Organizations"]).format(country=country, sector=sector.lower())
    listing = "\n\n".join(
        f"ID {i} | {row.get('title', '').strip() or '(no title)'} | {row.get('domain', '')} | "
        f"{row.get('domain_type', '')} | {'PDF' if str(row.get('is_pdf')).lower() == 'true' else 'web page'}\n"
        f"{row.get('snippet', '').strip() or '(no snippet)'}"
        for i, row in rows
    )
    focus_note = (
        "\nThe researcher's focus for this run (score results that match it higher, within the rules "
        f"above): {focus.strip()}\n" if focus.strip() else ""
    )
    return f"""You are triaging search results for research on {sector.lower()} in {country}
({category}). Judge each result only from its title, domain and snippet below; you cannot open it.

Score each result:
3 = about {sector.lower()} in {country} and {high}
2 = about {sector.lower()} in {country} but general (statistics, sector overview, news), or a
    regional or multi-country document that covers {country}
1 = agriculture in general, or another country, with {sector.lower()} in {country} only in passing
0 = unrelated to {sector.lower()} in {country}

Give a reason of at most 15 words. Return exactly one score for every ID listed.
{focus_note}
{listing}
"""


def score_batch(model: str, rows: list[tuple[int, dict]], country: str, sector: str,
                category: str, focus: str = "") -> dict[int, tuple[int, str]]:
    """Score one batch. Returns {id: (score, reason)} for the IDs Gemini answered."""
    response = get_client().models.generate_content(
        model=model,
        contents=_prompt(rows, country, sector, category, focus),
        config=types.GenerateContentConfig(response_mime_type="application/json", response_schema=BatchScores),
    )
    parsed = response.parsed
    if not isinstance(parsed, BatchScores):
        parsed = BatchScores.model_validate_json(response.text or "{}")
    wanted = {i for i, _ in rows}
    result: dict[int, tuple[int, str]] = {}
    for item in parsed.scores:
        if item.id in wanted and item.id not in result:  # ignore unknown or repeated IDs
            result[item.id] = (item.score, item.reason.strip())
    return result


# ─── Ranking and saving ──────────────────────────────────────────────────────────────────


def _rank_key(row: dict, position: int) -> tuple:
    """Best first: score (unscored sits between medium and low), then primary sources,
    then PDFs already downloaded (free to read), then step 1's order."""
    score = row["triage_score"]
    value = 1.5 if score == "" else int(score)
    return (-value, row.get("source_tier") != "primary", not row.get("local_path"), position)


def load_previous(path: Path) -> dict[str, dict]:
    """Earlier scores by URL, so a rerun only scores new rows."""
    if not path.exists():
        return {}
    with path.open(newline="", encoding="utf-8-sig") as file:
        return {row["url"]: row for row in csv.DictReader(file) if row.get("triage_label") != UNSCORED}


def save(rows: list[dict], fieldnames: list[str], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as file:  # utf-8-sig so Excel reads accents
        writer = csv.DictWriter(file, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    path.with_suffix(".json").write_text(json.dumps(rows, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def triage_rows(rows: list[dict], previous: dict[str, dict], country: str, sector: str, category: str,
                min_score: int = 2, top: Optional[int] = None, model: Optional[str] = None,
                focus: str = "", log=print) -> tuple[list[dict], int]:
    """Score rows (reusing earlier scores by URL), rank best first and set read = yes/no.

    Unscored rows are read: better to spend a call than to lose a source because triage
    failed. Returns (ranked rows, Gemini calls made).
    """
    model = model or triage_model()
    to_score: list[tuple[int, dict]] = []
    for i, row in enumerate(rows, start=1):
        earlier = previous.get(row["url"])
        if _login_walled(row):
            row.update(triage_score="0", triage_label=UNREADABLE,
                       triage_reason="Login-walled site; the page cannot be read")
        elif _listing_page(row):
            row.update(triage_score="1", triage_label="low",
                       triage_reason="Index or listing page (tag, category, search); rarely describes anything itself")
        elif earlier:
            row.update({k: earlier[k] for k in ("triage_score", "triage_label", "triage_reason")})
        else:
            row.update(triage_score="", triage_label=UNSCORED, triage_reason="")
            to_score.append((i, row))
    log(f"{len(rows)} sources; {len(rows) - len(to_score)} already scored, {len(to_score)} to score with {model}")

    calls = 0
    for start in range(0, len(to_score), BATCH_SIZE):
        batch = to_score[start:start + BATCH_SIZE]
        log(f"  scoring {start + 1}-{start + len(batch)} of {len(to_score)}")
        try:
            try:
                scores = score_batch(model, batch, country, sector, category, focus)
            except errors.APIError as error:
                if error.code not in (403, 404) or model == gemini_model():
                    raise
                log(f"  ! {model} is not available to this project; using {gemini_model()} for triage")
                model = gemini_model()
                scores = score_batch(model, batch, country, sector, category, focus)
            calls += 1
        except (errors.APIError, ValidationError, ValueError) as error:
            log(f"  ! batch failed, its rows stay unscored and are kept: {error}")
            continue
        for i, row in batch:
            if i in scores:
                score, reason = scores[i]
                row.update(triage_score=str(score), triage_label=LABELS[score], triage_reason=reason)
        missing = len(batch) - len(scores)
        if missing:
            log(f"  ! {missing} row(s) got no score; they are kept as unscored")

    order = sorted(range(len(rows)), key=lambda p: _rank_key(rows[p], p))
    ranked = [rows[p] for p in order]
    for rank, row in enumerate(ranked, start=1):
        row["triage_rank"] = rank
        if top:
            read = rank <= top
        else:
            read = row["triage_label"] == UNSCORED or int(row["triage_score"]) >= min_score
        row["read"] = "yes" if read else "no"
    return ranked, calls


def triage_sources(workspace: Workspace, category: str, sector: str, min_score: int = 2,
                   top: Optional[int] = None, rescore: bool = False, model: Optional[str] = None,
                   focus: str = "", log=print) -> tuple[list[dict], int]:
    """Step 1.5 for the pipeline: triage the workspace's source list and save it.

    Earlier scores in the workspace are reused, so after expanding research only the new
    sources cost a Gemini call. focus is the user's extra instruction for this run.
    """
    input_csv = workspace.sources_csv(category)
    output = workspace.triaged_csv(category)
    with input_csv.open(newline="", encoding="utf-8-sig") as file:
        reader = csv.DictReader(file)
        rows = list(reader)
        fieldnames = [f for f in (reader.fieldnames or []) if f not in NEW_COLUMNS] + NEW_COLUMNS
    previous = {} if rescore else load_previous(output)
    ranked, calls = triage_rows(rows, previous, workspace.country, sector, category,
                                min_score, top, model, focus, log)
    save(ranked, fieldnames, output)
    return ranked, calls


def main() -> None:
    load_env()
    parser = argparse.ArgumentParser(description="Score step 1's sources so step 2 reads the best first.")
    parser.add_argument("--country", default="Cambodia", help="country folder (default: Cambodia)")
    parser.add_argument("--category", default="Organizations", help="which source list (default: Organizations)")
    parser.add_argument("--input-csv", type=Path, help="source list (default: sources/<category>_sources.csv)")
    parser.add_argument("--out", type=Path, help="output CSV (default: sources/<category>_triaged.csv)")
    parser.add_argument("--min-score", type=int, default=2, choices=[1, 2, 3], help="mark read = yes from this score (default: 2)")
    parser.add_argument("--top", type=int, help="instead of --min-score, mark the best N to read")
    parser.add_argument("--rescore", action="store_true", help="ignore earlier scores and score every row again")
    parser.add_argument("--model", help="Gemini model (default: GEMINI_MODEL in backend/.env)")
    parser.add_argument("--focus", default="", help="extra instruction for scoring, e.g. 'government agencies'")
    args = parser.parse_args()

    input_csv = args.input_csv or sources_csv(args.country, args.category)
    output = args.out or triaged_csv(args.country, args.category)
    try:
        with input_csv.open(newline="", encoding="utf-8-sig") as file:
            reader = csv.DictReader(file)
            rows = list(reader)
            fieldnames = [f for f in (reader.fieldnames or []) if f not in NEW_COLUMNS] + NEW_COLUMNS
    except OSError as error:
        sys.exit(f"Couldn't read {show(input_csv)}: {error.strerror or error}")
    if not rows or "url" not in rows[0]:
        sys.exit(f"{show(input_csv)} has no rows with a url column.")
    if not os.environ.get("GCP_SA_KEY_JSON"):
        sys.exit("Set GCP_SA_KEY_JSON (the service-account key's JSON) in backend/.env.")

    previous = {} if args.rescore else load_previous(output)
    sector = rows[0].get("sector") or "Livestock"
    print(f"Triaging {show(input_csv)}")
    ranked, calls = triage_rows(rows, previous, args.country, sector, args.category,
                                args.min_score, args.top, args.model, args.focus)

    save(ranked, fieldnames, output)
    counts = {label: sum(1 for r in ranked if r["triage_label"] == label)
              for label in ["high", "medium", "low", "irrelevant", UNREADABLE, UNSCORED]}
    marked = sum(1 for r in ranked if r["read"] == "yes")
    rule = f"top {args.top}" if args.top else f"score >= {args.min_score}"
    print(f"\n{len(rows)} sources ({calls} Gemini call(s)): "
          + ", ".join(f"{n} {label}" for label, n in counts.items()))
    print(f"Marked {marked} to read ({rule}). Saved {show(output)} and {output.with_suffix('.json').name}")


if __name__ == "__main__":
    main()
