"""Innovation Package taxonomies: components and activities that findings are tagged with."""

from dataclasses import dataclass, field
from importlib import resources

import yaml


@dataclass
class Activity:
    id: str
    name: str
    keywords: list[str] = field(default_factory=list)


@dataclass
class Component:
    id: str
    name: str
    goal: str
    activities: list[Activity]


@dataclass
class Taxonomy:
    id: str
    name: str
    components: list[Component]

    def activity_ids(self) -> list[str]:
        return [a.id for c in self.components for a in c.activities]

    def activity(self, activity_id: str) -> Activity:
        for c in self.components:
            for a in c.activities:
                if a.id == activity_id:
                    return a
        raise KeyError(activity_id)

    def outline(self) -> str:
        """Compact text form for prompts."""
        lines = [self.name]
        for c in self.components:
            lines.append(f"{c.id} {c.name}: {c.goal}")
            lines += [f"  {a.id} {a.name} ({', '.join(a.keywords)})" for a in c.activities]
        return "\n".join(lines)


def load_taxonomy(package_id: str) -> Taxonomy:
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
