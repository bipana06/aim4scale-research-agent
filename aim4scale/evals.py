"""Score agent output against a human gold set."""

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path

import yaml

TITLE_MATCH_THRESHOLD = 0.85
SCORED_FIELDS = ("status", "approved", "end", "financing_usd")


def load_gold(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def normalize_id(external_id: str | None) -> str | None:
    if not external_id:
        return None
    return re.sub(r"[^a-z0-9]", "", external_id.lower())


def normalize_title(title: str) -> str:
    return re.sub(r"[^\w ]", "", title.lower()).strip()


def match(gold_project: dict, candidates: list[dict]) -> dict | None:
    """Match by donor ID first, then by title similarity."""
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


@dataclass
class ProjectScore:
    found: list[str] = field(default_factory=list)
    missed: list[str] = field(default_factory=list)
    extras: list[str] = field(default_factory=list)
    field_hits: dict[str, int] = field(default_factory=dict)
    field_totals: dict[str, int] = field(default_factory=dict)

    @property
    def recall(self) -> float:
        total = len(self.found) + len(self.missed)
        return len(self.found) / total if total else 0.0

    def field_accuracy(self, name: str) -> float | None:
        total = self.field_totals.get(name, 0)
        return self.field_hits.get(name, 0) / total if total else None


def score_projects(gold: dict, predicted: list[dict]) -> ProjectScore:
    score = ProjectScore()
    matched_ids = set()
    for g in gold["projects"]:
        p = match(g, predicted)
        if p is None:
            score.missed.append(g["name"])
            continue
        score.found.append(g["name"])
        matched_ids.add(id(p))
        for f in SCORED_FIELDS:
            if g.get(f) is None:
                continue
            score.field_totals[f] = score.field_totals.get(f, 0) + 1
            if str(p.get(f)) == str(g[f]):
                score.field_hits[f] = score.field_hits.get(f, 0) + 1
    score.extras = [p["name"] for p in predicted if id(p) not in matched_ids]
    return score
