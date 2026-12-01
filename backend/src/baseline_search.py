#!/usr/bin/env python3
"""Baseline: what a plain LLM with web search produces, with no agent around it.

One Gemini call per sheet (Organizations, Projects, Digital), with Gemini's built-in Google
Search turned on, asking for the same tables the agent produces. The calls run in parallel.
The workbook it writes can be scored with evaluate.py exactly like the agent's, so the two
can be compared on recall, field completeness, time and tokens.

Nothing here is checked: quotes are not verified and sources are whatever the model cites.
That is the point of a baseline: it shows what "just ask the model" gives.

Run from backend/ (or anywhere):
    python src/baseline_search.py --country Cambodia
    python src/baseline_search.py --country Tajikistan --sector Livestock --out baseline.xlsx

Then:
    python src/evaluate.py --auto <out.xlsx> --manual documents/cambodia_answer_key.xlsx
"""

import argparse
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from google.genai import types
from openpyxl import Workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # so `common` imports work
from common.env import gemini_model, load_env
from common.llm import get_client
from common.paths import Workspace

# Column headers use the same names as the agent's workbook, so evaluate.py compares them.
SHEETS = {
    "Organizations": {
        "columns": ["Type", "Organization", "What they do (focus area)", "Contact person & details (public)",
                    "Title", "Organization Email", "Phone Number", "Website", "Sources"],
        "keys": ["type", "name", "focus", "contact_person", "title", "email", "phone", "website", "sources"],
        "ask": """every organization active in {sector} in {country}: government ministries,
departments and research stations; universities and training institutes; donors and development
banks; UN and intergovernmental agencies; international and local NGOs; research organizations;
producer associations; private companies (feed, veterinary products, breeding, processing);
consulting firms working on {sector} projects. For each give type, name, what they do in {sector}
in {country}, a public contact person and title, a general organizational email, phone number
and website when publicly available.""",
    },
    "Projects": {
        "columns": ["Category", "Project", "Funders", "Implementers", "Financing", "Status", "Start date",
                    "End date", "Activities", "Sources"],
        "keys": ["category", "name", "funders", "implementers", "financing", "status", "start_date",
                 "end_date", "activities", "sources"],
        "ask": """every current or recent (last ~10 years) {sector} project or programme in
{country}, including components and subprojects of larger investments, research projects and
One Health projects with an animal-health component. For each give a short category, the name
(with donor ID if known), funders, implementers, financing amount, status, start and end
dates, and the main activities.""",
    },
    "Digital": {
        "columns": ["Type", "Name", "What it does", "Operator", "Website", "Sources"],
        "keys": ["type", "name", "description", "operator", "website", "sources"],
        "ask": """every digital system or service relevant to {sector} and farmers in {country}:
digital advisory and extension apps (including SMS, voice and hotlines), market information
platforms, government information systems (animal health, identification and traceability,
surveillance), farmer platforms and marketplaces, ration-formulation or feed tools, weather and
early-warning services, and databases or data sources with {sector} data. Include planned
systems and ones from general agriculture that farmers can use. For each give type, name, what it
does, who operates it and its website.""",
    },
}

PROMPT = """You are a country researcher preparing a {sector} sector assessment for {country}.
Use Google Search to find {ask}

Be thorough: search official, donor, NGO, company and news sources. Only report facts you found;
leave a field empty ("") when you did not find it. Never invent contacts, amounts or dates.
Return ONLY a JSON array (no prose, no code fence). Each element is an object with these keys:
{keys}. "sources" is a list of the URLs you used for that entry."""


def _parse(text: str) -> list[dict]:
    """The JSON array in the model's answer (tolerates a code fence or text around it)."""
    match = re.search(r"\[.*\]", text or "", re.S)
    if not match:
        return []
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return []
    return [d for d in data if isinstance(d, dict)]


def ask(sheet: str, country: str, sector: str, model: str) -> dict:
    spec = SHEETS[sheet]
    prompt = PROMPT.format(sector=sector, country=country,
                           ask=spec["ask"].format(sector=sector.lower(), country=country),
                           keys=", ".join(spec["keys"]))
    started = time.time()
    response = get_client().models.generate_content(
        model=model, contents=prompt,
        config=types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())]))
    meta = response.usage_metadata
    grounding = response.candidates[0].grounding_metadata if response.candidates else None
    return {"sheet": sheet, "rows": _parse(response.text), "seconds": round(time.time() - started),
            "tokens": int(getattr(meta, "total_token_count", 0) or 0),
            "searches": len(getattr(grounding, "web_search_queries", None) or [])}


def write(results: list[dict], path: Path) -> None:
    book = Workbook()
    book.remove(book.active)
    for result in results:
        spec = SHEETS[result["sheet"]]
        sheet = book.create_sheet(result["sheet"])
        sheet.append(spec["columns"])
        for row in result["rows"]:
            values = []
            for key in spec["keys"]:
                value = row.get(key, "")
                values.append("\n".join(map(str, value)) if isinstance(value, list) else str(value or ""))
            sheet.append(values)
    path.parent.mkdir(parents=True, exist_ok=True)
    book.save(path)


def main() -> None:
    load_env()
    parser = argparse.ArgumentParser(description="Plain LLM + Google Search baseline for the three sheets.")
    parser.add_argument("--country", required=True)
    parser.add_argument("--sector", default="Livestock")
    parser.add_argument("--model", help="default: GEMINI_MODEL")
    parser.add_argument("--out", type=Path, help="default: data/countries/<Country>/baseline/<Country>_baseline.xlsx")
    args = parser.parse_args()
    model = args.model or gemini_model()
    workspace = Workspace.for_country(args.country)
    out = args.out or workspace.root / "baseline" / f"{workspace.country}_baseline.xlsx"

    started = time.time()
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda s: ask(s, workspace.country, args.sector, model), SHEETS))
    write(results, out)
    for r in results:
        print(f"{r['sheet']}: {len(r['rows'])} rows, {r['searches']} searches, {r['tokens']:,} tokens, {r['seconds']}s")
    print(f"Total: {sum(r['tokens'] for r in results):,} tokens, {round(time.time() - started)}s wall time")
    print(f"Saved {out}")


if __name__ == "__main__":
    main()
