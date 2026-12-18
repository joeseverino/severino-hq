"""A record's workflow on the record's own page, said once: the same row
Needs you draws of its instance (``sequence_reads``' `row`), among the
record's problems as every list of them draws its rows, with its press; while
its instance has no row, the one step its way waits at is a fact of the
record. Every page of a record composes these here, so no page draws its way
a second time."""

from collections.abc import Mapping, Sequence as Run
from dataclasses import dataclass
from typing import Any

from .instances import record_way
from .sequences import Step
lazy from .dashboard import readable_queue
lazy from .problems import problems_about
lazy from .security import Principal


@dataclass(frozen=True, slots=True)
class WayHere:
    """A record's problems, its way's row among them, and the step its way
    waits at while that has no row."""

    problems: tuple[Mapping[str, Any], ...]
    # Whether its way's instance has a row on Needs you as the reader reads it.
    listed: bool = False
    waits: Step | None = None


def way_here(
    kind: str, key: str, url: str, principal: Principal, problems: Run[Mapping[str, Any]] | None = None
) -> WayHere:
    """The problems of the record ``key`` of ``kind``, at ``url``, as
    ``principal`` reads its page (``problems``, else those about ``url``),
    holding its way's row wherever that row is about."""

    found = tuple(problems_about(url, principal) if problems is None else problems)
    spec = record_way(kind)
    subject = spec.now().get(key) if spec is not None else None
    if spec is None or subject is None:
        return WayHere(found)
    instance = f"{spec.name}:{spec.instance(key, subject)}"
    row = next((item for item in readable_queue(principal) if item["instance"] == instance), None)
    if row is None:
        return WayHere(found, waits=spec.of(subject, key).at)
    # The page's problems carry a row without its instance, so it is matched by its key.
    held = any(item["key"] == row["key"] for item in found)
    return WayHere(found if held else (row, *found), listed=True)
