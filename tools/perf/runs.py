"""A perf run as it is kept: var/perf/<run>.json, rewritten as each measurement finishes."""

import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

Report = dict[str, Any]
# What `manage.py page_costs` counts of each page, each a key of its `server` numbers.
QUERIES = ("queries", "repeated_queries")


def name(here: str, base: str | None, target: str, at: datetime) -> str:
    sides = f"{here}-vs-{base}" if base else here
    return f"{sides}-{target.replace(':', '-')}-{at.astimezone(UTC):%Y%m%dT%H%M%SZ}"


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class Run:
    """One run's document and the file it is kept in."""

    path: Path
    doc: dict[str, Any]

    @classmethod
    def start(cls, out: Path, stem: str, **fields: Any) -> Run:
        """A new run's file, claimed under ``stem`` or, when that is taken, the first free ``stem-<n>``."""

        out.mkdir(parents=True, exist_ok=True)
        for attempt in range(1, 100):
            path = out / (f"{stem}.json" if attempt == 1 else f"{stem}-{attempt}.json")
            try:
                with path.open("x", encoding="utf-8"):
                    pass
            except FileExistsError:  # noqa: S112 - a name another run holds is skipped for the next
                continue
            run = cls(path, {"run": path.stem, "started_at": now(), **fields})
            run.save()
            return run
        raise FileExistsError(f"every name for {stem} under {out} is taken")

    @property
    def name(self) -> str:
        return self.path.stem

    def save(self) -> None:
        """The document as it stands, replacing the file whole so a reader never meets half of it."""

        partial = self.path.with_name(self.path.name + ".partial")
        partial.write_text(json.dumps(self.doc, indent=2) + "\n", encoding="utf-8")
        partial.replace(self.path)


def side(commit: str, plan: dict[str, Any]) -> Report:
    """A report about to be measured: what was asked of it, and room for what it finds."""

    return {
        "commit": commit,
        "target": plan["target"],
        "requests": plan["requests"],
        "widths": plan["widths"],
        "plan": plan,
        "measured_at": now(),
        "finished_at": None,
        "failures": [],
        "pages": [],
    }


def load() -> float:
    """The machine's one-minute load average, the load a side's numbers are measured under."""

    return round(os.getloadavg()[0], 2)
