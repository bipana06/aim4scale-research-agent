"""Score the agent's projects against a human answer key (e.g. evals/tajikistan_livestock.yaml).

Used by `aim4scale score`. Reports:
    - recall: share of the human's projects the agent found
    - field accuracy: share of matched projects where status, dates and financing agree
    - extras: projects the agent found that the human didn't. The answer key isn't
      exhaustive, so these need a human look rather than being counted as wrong.
"""

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path

import yaml

# Two titles at least this similar (0–1) count as the same project when no donor ID matches.
TITLE_MATCH_THRESHOLD = 0.85
# Answer-key fields compared exactly (as text) for each matched project.
SCORED_FIELDS = ("status", "approved", "end", "financing_usd")


# ─── Loading and matching ────────────────────────────────────────────────────────────────


def load_gold(path: Path) -> dict:
    """Read an answer key YAML file."""
    return yaml.safe_load(path.read_text())


def normalize_id(external_id: str | None) -> str | None:
    """'ADB 57307-001' and 'adb-57307001' both become 'adb57307001'."""
    if not external_id:
        return None
    return re.sub(r"[^a-z0-9]", "", external_id.lower())


def normalize_title(title: str) -> str:
    """Lowercase a title and drop punctuation before comparing."""
    return re.sub(r"[^\w ]", "", title.lower()).strip()


def match(gold_project: dict, candidates: list[dict]) -> dict | None:
    """Find the agent's project that corresponds to one answer-key project.

    Donor ID is tried first because titles vary between documents. Falls back to the most
    similar title, if it clears TITLE_MATCH_THRESHOLD.
    """
    gold_id = normalize_id(gold_project.get("external_id"))
    if gold_id:
        for c in candidates:
            if normalize_id(c.get("external_id")) == gold_id:
                return c
    gold_title = normalize_title(gold_project["name"])
    best, best_ratio = None, 0.0
    for c in candidates:
        ratio = SequenceMatcher(None, gold_title, normalize_title(c["name"])).ratio()
        if ratio > best_ratio:
            best, best_ratio = c, ratio
    return best if best_ratio >= TITLE_MATCH_THRESHOLD else None


# ─── Scoring ─────────────────────────────────────────────────────────────────────────────


@dataclass
class ProjectScore:
    """Result of comparing the agent's projects with an answer key."""

    found: list[str] = field(default_factory=list)  # Answer-key projects the agent found
    missed: list[str] = field(default_factory=list)  # Answer-key projects the agent missed
    extras: list[str] = field(default_factory=list)  # Agent projects not in the answer key
    field_hits: dict[str, int] = field(default_factory=dict)  # Field -> matches that agreed
    field_totals: dict[str, int] = field(default_factory=dict)  # Field -> matches that could be compared

    @property
    def recall(self) -> float:
        """Share of answer-key projects found, 0–1."""
        total = len(self.found) + len(self.missed)
        return len(self.found) / total if total else 0.0

    def field_accuracy(self, name: str) -> float | None:
        """Share of comparable matches where this field agreed, or None if none were comparable."""
        total = self.field_totals.get(name, 0)
        return self.field_hits.get(name, 0) / total if total else None


def score_projects(gold: dict, predicted: list[dict]) -> ProjectScore:
    """Compare the agent's projects with the answer key.

    Args:
        gold: Loaded answer key; uses its "projects" list.
        predicted: One dict per agent project with "name", "external_id" and any of
            SCORED_FIELDS (cli.cmd_score builds these from the database).
    """
    score = ProjectScore()
    matched_ids = set()  # Python object ids of matched predictions, to find the extras
    for g in gold["projects"]:
        p = match(g, predicted)
        if p is None:
            score.missed.append(g["name"])
            continue
        score.found.append(g["name"])
        matched_ids.add(id(p))
        for f in SCORED_FIELDS:
            if g.get(f) is None:
                continue  # The answer key has no value to compare against
            score.field_totals[f] = score.field_totals.get(f, 0) + 1
            if str(p.get(f)) == str(g[f]):
                score.field_hits[f] = score.field_hits.get(f, 0) + 1
    score.extras = [p["name"] for p in predicted if id(p) not in matched_ids]
    return score
