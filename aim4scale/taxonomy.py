"""Innovation Package taxonomies: the components and activities findings are tagged with.

A taxonomy is a YAML file in aim4scale/packages/ (e.g. livestock.yaml), hand-encoded from the
package document. It scopes every step: search prompts, what counts as relevant, which
activity IDs a project can be tagged with, and the coverage table in the Summary sheet.

    Taxonomy ──< Component (C1 … C5) ──< Activity (C1.A1, C1.A2, …)
"""

from dataclasses import dataclass, field
from importlib import resources

import yaml


# ─── Data structures ─────────────────────────────────────────────────────────────────────


@dataclass
class Activity:
    """One package activity, e.g. C4.A4 'Artificial insemination, breeding and genetics supply'."""

    id: str
    name: str
    keywords: list[str] = field(default_factory=list)  # Hints for searching and tagging


@dataclass
class Component:
    """One of the package's components (investment areas), e.g. C4 'Better Inputs'."""

    id: str
    name: str
    goal: str
    activities: list[Activity]


@dataclass
class Taxonomy:
    """A whole Innovation Package."""

    id: str  # File name without .yaml, e.g. "livestock"
    name: str
    components: list[Component]

    def activity_ids(self) -> list[str]:
        """Every activity ID, e.g. ['C1.A1', 'C1.A2', …]. Used to reject made-up tags."""
        return [a.id for c in self.components for a in c.activities]

    def activity(self, activity_id: str) -> Activity:
        """Look up one activity by ID. Raises KeyError if it doesn't exist."""
        for c in self.components:
            for a in c.activities:
                if a.id == activity_id:
                    return a
        raise KeyError(activity_id)

    def outline(self) -> str:
        """The whole taxonomy as compact text, for inserting into prompts."""
        lines = [self.name]
        for c in self.components:
            lines.append(f"{c.id} {c.name}: {c.goal}")
            lines += [f"  {a.id} {a.name} ({', '.join(a.keywords)})" for a in c.activities]
        return "\n".join(lines)


# ─── Loading ─────────────────────────────────────────────────────────────────────────────


def load_taxonomy(package_id: str) -> Taxonomy:
    """Load aim4scale/packages/<package_id>.yaml.

    Args:
        package_id: e.g. "livestock". This is the --package value on the command line.
    """
    text = resources.files("aim4scale.packages").joinpath(f"{package_id}.yaml").read_text()
    raw = yaml.safe_load(text)
    components = [
        Component(
            id=c["id"],
            name=c["name"],
            goal=c["goal"],
            activities=[Activity(**a) for a in c["activities"]],
        )
        for c in raw["components"]
    ]
    return Taxonomy(id=raw["id"], name=raw["name"], components=components)
