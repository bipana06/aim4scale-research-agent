"""The research chat: each message becomes one action.

    answer     questions about the research and writing from it ("which projects end in
               2025?", "who funds animal health?", "write an assessment of the projects").
               One Gemini call over the session's rows; every fact cites its row, and what the
               rows don't hold is said, never filled in from memory. No searches.
    check      named organizations, projects or tools to check ("does Heifer work here?" when
               it isn't in the sheet). Proposed first; runs only when the user confirms.
    find_more  more entries of a kind ("more value chain projects"). One Google-grounded
               question finds names, up to REQUEST_CHECKS new ones are checked. Proposed first.
    unsupported  anything else: says what the chat can do.

A check or search ends in a results message; the user adds what was found to the sheet or
leaves it in the chat (some findings don't belong in a sheet).

The same Gemini call decides the action and writes the answer, so a question costs one call.
"""

import re
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

import merge_organizations
import merge_projects
import read_document
import research_digital
import research_organizations
import research_projects
import web_research
from app.services import records, sessions
from app.services.export import export_session
from common.progress import QuietReporter, Reporter, log_usage, use_reporter

SPECS = {"Organizations": research_organizations.SPEC, "Projects": research_projects.SPEC,
         "Digital": research_digital.SPEC}
PREFIX = {"Organizations": "O", "Projects": "P", "Digital": "D"}
# Columns that don't help answer questions (links are added to the reply from the rows instead).
SKIP_COLUMNS = {"Sources", "Evidence count", "Quotes not found", "Conflicts", "Evidence"}
CELL_CHARS = 180      # longest cell text sent per row
HISTORY = 6           # recent chat messages sent with a question
MAX_NAMES = 5         # names one check request may hold
SOURCES_PER_ROW = 2   # links shown under an answer for each row it cites
# Reasoning tokens for a chat turn. Matching a question to the right rows needs more than a
# candidate check: at 1024 answers cited merely related rows; 4096 cited only the right ones
# for about 1-3k more tokens per question.
CHAT_THINKING = 4096


class ChatTurn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["answer", "check", "find_more", "unsupported"]
    reply: str = Field(description="The answer (citing row IDs like [P3]), or one or two sentences on the proposed task")
    sheet: Optional[Literal["Organizations", "Projects", "Digital"]] = Field(
        None, description="check and find_more: the sheet the entities belong in")
    names: list[str] = Field(default_factory=list, description="check: the names to check, as the user gave them")
    ask: str = Field("", description="find_more: what to search for, a short phrase without the country")


PROMPT = """You are the research assistant for a {sector} sector scan of {country}. The rows below
are the research so far (O = organizations, P = projects, D = digital tools); each row starts
with its ID in brackets. Rows marked REQUIRES VERIFICATION are only partly confirmed.

{rows}

Recent conversation:
{history}

User message: {message}

Choose exactly one action:
- "answer": a question about the research (does X work here, is Y funding anything in the
  sector, which projects end in 2025, who funds what, what's missing) or a request to write
  from it (an assessment paragraph or section, a summary, a comparison). Use ONLY the rows
  above and cite every fact with its row ID, e.g. "ADB funds two projects [P4][P9]". Never
  add facts from memory. Cite only rows that directly answer what was asked: for "is ADB
  funding digital systems?" a row counts only if it shows both ADB and a digital system;
  leave out rows that are merely related. If no row answers it, say so plainly. For "what's missing",
  name the kinds of actors, projects or tools a {sector} scan of {country} would usually
  cover that the rows lack, as gaps to search for, not as facts. If a partly answered
  question could be completed by checking a named entity or searching, end by offering that.
  Write plain text, no Markdown (no asterisks or # headings); for a list, start lines with
  "- ". Keep it short unless asked to write a section. Mark partly confirmed rows as such.
- "check": the user names specific organizations, projects or tools to check or add, or asks
  about a named one that is NOT in the rows. names: those names (at most {max_names});
  sheet: where they belong. reply: one or two sentences saying what will be checked.
- "find_more": the user wants more entries of a kind ("more government organizations",
  "value chain projects", "digital advisory services"). sheet: the sheet; ask: what to look
  for, a short phrase without the country (e.g. "government agencies working on animal health
  and livestock production"). reply: one or two sentences on what will be searched for.
- "unsupported": anything else. reply: say briefly that you can answer questions about these
  sheets, write from them, check named organizations, projects or tools, and find more."""


# ─── The rows as the model sees them ─────────────────────────────────────────────────────


def _cell(value) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= CELL_CHARS else text[:CELL_CHARS - 1] + "…"


def session_rows(session_id: str) -> dict[str, dict]:
    """{row ID: {"category", "name", "line", "sources"}} for every row the user sees."""
    rows = {}
    for category, prefix in PREFIX.items():
        name_column = records.SHEETS[category]["name_column"]
        for number, row in enumerate(records.list_records(session_id, category)["rows"], start=1):
            values = row["values"]
            cells = [f"{column}: {_cell(value)}" for column, value in values.items()
                     if column not in SKIP_COLUMNS and column != name_column and str(value or "").strip()]
            name = str(values.get(name_column) or "").strip() or "(no name)"
            rows[f"{prefix}{number}"] = {
                "category": category, "name": name,
                "line": f"[{prefix}{number}] {name} | " + " | ".join(cells),
                "sources": re.findall(r"https?://\S+", str(values.get("Sources") or ""))[:SOURCES_PER_ROW]}
    return rows


def _history(session_id: str) -> str:
    lines = [f"{m['role']}: {_cell(m['content'])}" for m in sessions.list_messages(session_id)[-HISTORY:]]
    return "\n".join(lines) or "(none)"


def _tokens(reporter: Reporter) -> int:
    return int(reporter.counters.get("tokens_total", 0))


# ─── A message ───────────────────────────────────────────────────────────────────────────


def handle_message(session: dict, content: str) -> dict:
    """Store the user's message and reply: an answer, or a task proposal to confirm."""
    session_id = session["id"]
    history = _history(session_id)
    sessions.add_message(session_id, "user", content)
    rows = session_rows(session_id)
    prompt = PROMPT.format(sector=session["sector"].lower(), country=session["country"], max_names=MAX_NAMES,
                           rows="\n".join(r["line"] for r in rows.values()) or "(no rows yet)",
                           history=history, message=content)
    counter = QuietReporter()
    with use_reporter(counter):
        turn = read_document._call_with_retry(
            lambda: web_research._ask_structured(web_research.fast_model(), prompt, ChatTurn, CHAT_THINKING),
            counter)
    usage = {"tokens": _tokens(counter)}
    log_usage(f"chat answer ({turn.action}) in {session['country']} session {session_id}", counter.counters)
    if turn.action == "answer":
        cited = [label for label in dict.fromkeys(re.findall(r"\[([OPD]\d+)\]", turn.reply)) if label in rows]
        data = {"kind": "answer", "rows": [{"id": label, "category": rows[label]["category"],
                                            "name": rows[label]["name"], "sources": rows[label]["sources"]}
                                           for label in cited], **usage}
        return sessions.add_message(session_id, "assistant", turn.reply, data=data)
    if turn.action in ("check", "find_more") and turn.sheet:
        names = [n.strip() for n in turn.names if n.strip()][:MAX_NAMES]
        if turn.action == "check" and names:
            plan = {"action": "check", "sheet": turn.sheet, "names": names,
                    "estimate": f"{len(names)} check(s): up to {len(names)} web search(es) and {len(names)} AI "
                                f"call(s). Names checked before are reused for free."}
        elif turn.action == "find_more" and turn.ask.strip():
            n = web_research.REQUEST_CHECKS
            plan = {"action": "find_more", "sheet": turn.sheet, "ask": turn.ask.strip(),
                    "estimate": f"1 Google-grounded AI search for names, then up to {n} new names checked: "
                                f"up to {n} web searches and about {n + 2} AI calls."}
        else:
            plan = None
        if plan:
            return sessions.add_message(session_id, "assistant", turn.reply,
                                        data={"kind": "plan", "state": "proposed", "plan": plan, **usage})
    return sessions.add_message(session_id, "assistant", turn.reply, data={"kind": "note", **usage})


# ─── Running a confirmed task ────────────────────────────────────────────────────────────


class TaskError(ValueError):
    pass


def _summary(spec: web_research.WebSpec, result: dict) -> dict:
    """What the chat shows for one checked name."""
    entry = (result.get(spec.items_key) or [{}])[0]
    about = next((entry.get(f) for f in ("focus_area", "description", "financing_note", "category") if entry.get(f)), "")
    links = list(dict.fromkeys(e.get("source_url") for e in entry.get("evidence", []) if e.get("source_url")))
    return {"name": entry.get(spec.name_field) or result["candidate"], "candidate": result["candidate"],
            "status": result["status"], "reason": result.get("reason", ""), "about": about or "",
            "sources": links[:3] or result.get("pages", [])[:2]}


def confirm(manager, session: dict, message_id: int) -> dict:
    """Start the task a proposal describes. Returns the job."""
    message = sessions.get_message(message_id)
    data = (message or {}).get("data") or {}
    if not message or message["session_id"] != session["id"] or data.get("kind") != "plan":
        raise TaskError("No task proposal with that id in this session")
    if data.get("state") != "proposed":
        raise TaskError(f"This task was already {data.get('state')}")
    plan = data["plan"]
    spec = SPECS[plan["sheet"]]
    workspace = sessions.workspace(session)
    label = (f"Checking {', '.join(plan['names'])}" if plan["action"] == "check"
             else f"Finding more: {plan['ask']}")

    def run(reporter: Reporter) -> None:
        reporter.log(f"{label} ({plan['sheet']})")
        found = web_research.research_request(spec, workspace, session["sector"], names=plan.get("names"),
                                              ask=plan.get("ask", ""), reporter=reporter)
        results = found["results"]
        shown = [_summary(spec, r) for r in results]
        addable = [r for r in results if r["status"] in (web_research.VERIFIED, web_research.REQUIRES_VERIFICATION)]
        if reporter.cancelled():
            text = "Stopped. Names already checked are kept for next time."
        elif not results:
            text = "Nothing new to check." + (f" Already in the sheet: {', '.join(found['already_in_sheet'])}."
                                               if found["already_in_sheet"] else "")
        else:
            text = (f"Checked {len(results)}: {len(addable)} can go in the {plan['sheet']} sheet"
                    + (f" ({sum(r['status'] == web_research.REQUIRES_VERIFICATION for r in addable)} need verification)"
                       if addable else "") + ". Add them to the sheet, or keep them here only.")
        sessions.add_message(session["id"], "assistant", text, job_id=getattr(reporter, "job_id", None), data={
            "kind": "results", "state": "pending" if addable else "done", "sheet": plan["sheet"],
            "results": shown, "full": addable, "already_in_sheet": found["already_in_sheet"],
            "left_out": found["left_out"], "searches": found["searches"], "tokens": _tokens(reporter)})

    job = manager.start_task(session, label, run)
    sessions.update_message(message_id, {**data, "state": "confirmed", "job_id": job["id"]})
    return job


def decline(session: dict, message_id: int) -> dict:
    message = sessions.get_message(message_id)
    data = (message or {}).get("data") or {}
    if not message or message["session_id"] != session["id"] or data.get("state") not in ("proposed", "pending"):
        raise TaskError("Nothing to decline in that message")
    return sessions.update_message(message_id, {**data, "state": "declined" if data["kind"] == "plan" else "kept"})


def add_to_sheet(session: dict, message_id: int) -> dict:
    """Put a results message's findings in the sheet: extraction file, merge, table, workbook."""
    message = sessions.get_message(message_id)
    data = (message or {}).get("data") or {}
    if not message or message["session_id"] != session["id"] or data.get("kind") != "results":
        raise TaskError("No results with that id in this session")
    if data.get("state") != "pending":
        raise TaskError("These results were already added or kept in the chat")
    category = data["sheet"]
    workspace = sessions.workspace(session)
    web_research.add_results(SPECS[category], workspace, data["full"])
    merged, _ = MERGES[category](workspace, include_indirect=True)
    counts = records.sync_from_pipeline(session["id"], category, merged)
    if category not in session["categories"]:
        sessions.update_session(session["id"], categories=[c for c in PREFIX if c in session["categories"] + [category]])
    export_session(sessions.get_session(session["id"]))
    return sessions.update_message(message_id, {**data, "state": "added", "table": counts})


MERGES = {"Organizations": merge_organizations.run_merge, "Projects": merge_projects.run_merge,
          "Digital": research_digital.run_merge}
