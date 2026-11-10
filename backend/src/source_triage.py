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
import sys
from pathlib import Path
from google.genai import errors, types
from pydantic import BaseModel, Field, ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # so `common` imports work
from common.env import gemini_model, load_env
from common.llm import get_client
from common.paths import show, sources_csv, triaged_csv

BATCH_SIZE = 40
LABELS = {3: "high", 2: "medium", 1: "low", 0: "irrelevant"}
UNSCORED = "unscored"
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


def _prompt(rows: list[tuple[int, dict]], country: str, sector: str, category: str) -> str:
    """The scoring request for one batch. Rows are referred to by ID, never by URL."""
    high = HIGH_MEANS.get(category, HIGH_MEANS["Organizations"]).format(country=country, sector=sector.lower())
    listing = "\n\n".join(
        f"ID {i} | {row.get('title', '').strip() or '(no title)'} | {row.get('domain', '')} | "
        f"{row.get('domain_type', '')} | {'PDF' if row.get('is_pdf') == 'True' else 'web page'}\n"
        f"{row.get('snippet', '').strip() or '(no snippet)'}"
        for i, row in rows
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

{listing}
"""


def score_batch(model: str, rows: list[tuple[int, dict]], country: str, sector: str,
                category: str) -> dict[int, tuple[int, str]]:
    """Score one batch. Returns {id: (score, reason)} for the IDs Gemini answered."""
    response = get_client().models.generate_content(
        model=model,
        contents=_prompt(rows, country, sector, category),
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
    if not os.environ.get("GOOGLE_CLOUD_PROJECT"):
        sys.exit("Set GOOGLE_CLOUD_PROJECT in backend/.env.")
    model = args.model or gemini_model()

    # Reuse earlier scores; everything else gets scored now.
    previous = {} if args.rescore else load_previous(output)
    to_score: list[tuple[int, dict]] = []
    for i, row in enumerate(rows, start=1):
        earlier = previous.get(row["url"])
        if earlier:
            row.update({k: earlier[k] for k in ("triage_score", "triage_label", "triage_reason")})
        else:
            row.update(triage_score="", triage_label=UNSCORED, triage_reason="")
            to_score.append((i, row))

    country = args.country
    sector = rows[0].get("sector") or "Livestock"
    print(f"{len(rows)} sources in {show(input_csv)}; {len(rows) - len(to_score)} already scored, "
          f"{len(to_score)} to score with {model}")

    calls = 0
    for start in range(0, len(to_score), BATCH_SIZE):
        batch = to_score[start:start + BATCH_SIZE]
        print(f"  scoring {start + 1}-{start + len(batch)} of {len(to_score)}")
        try:
            scores = score_batch(model, batch, country, sector, args.category)
            calls += 1
        except (errors.APIError, ValidationError, ValueError) as error:
            print(f"  ! batch failed, its rows stay unscored and are kept: {error}", file=sys.stderr)
            continue
        for i, row in batch:
            if i in scores:
                score, reason = scores[i]
                row.update(triage_score=str(score), triage_label=LABELS[score], triage_reason=reason)
        missing = len(batch) - len(scores)
        if missing:
            print(f"  ! {missing} row(s) got no score; they are kept as unscored", file=sys.stderr)

    # Rank, then decide what step 2 reads. Unscored rows are read: better to spend a call
    # than to lose a source because triage failed.
    order = sorted(range(len(rows)), key=lambda p: _rank_key(rows[p], p))
    ranked = [rows[p] for p in order]
    for rank, row in enumerate(ranked, start=1):
        row["triage_rank"] = rank
        if args.top:
            read = rank <= args.top
        else:
            read = row["triage_label"] == UNSCORED or int(row["triage_score"]) >= args.min_score
        row["read"] = "yes" if read else "no"

    save(ranked, fieldnames, output)
    counts = {label: sum(1 for r in ranked if r["triage_label"] == label)
              for label in ["high", "medium", "low", "irrelevant", UNSCORED]}
    marked = sum(1 for r in ranked if r["read"] == "yes")
    rule = f"top {args.top}" if args.top else f"score >= {args.min_score}"
    print(f"\n{len(rows)} sources ({calls} Gemini call(s)): "
          + ", ".join(f"{n} {label}" for label, n in counts.items()))
    print(f"Marked {marked} to read ({rule}). Saved {show(output)} and {output.with_suffix('.json').name}")


if __name__ == "__main__":
    main()
