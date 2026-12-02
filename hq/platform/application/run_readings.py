"""The readings a run stated, in the words their kind declares: a swept
reading's declaration, or one only a playbook states (``StatedKind``)."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from .tone import Tone


class Declared(Protocol):
    """What a reading's kind declares of its records, as a swept reading's
    ``ObservationSpec`` and a ``StatedKind`` both do."""

    @property
    def label(self) -> str:
        """What the reading is called."""

    @property
    def title(self) -> Callable[[Mapping[str, Any]], str]:
        """Each record's name."""

    @property
    def describe(self) -> Callable[[Mapping[str, Any]], str]:
        """What each record says."""


@dataclass(frozen=True, slots=True)
class StatedKind:
    """What the records of a reading only a playbook states mean, in the
    shape a swept reading's ``ObservationSpec`` declares it: what the reading
    is called, each record's name, what it says and the tone of what it
    says."""

    label: str
    title: Callable[[Mapping[str, Any]], str]
    describe: Callable[[Mapping[str, Any]], str]
    tone: Callable[[Mapping[str, Any]], Tone]


@dataclass(frozen=True, slots=True)
class Reading:
    """One reading a run stated, in words: its kind and what it is called
    ("" where HQ declares nothing of it), its machine, each record's name,
    what it says and its tone ("" where its kind declares none), and how many
    records it holds."""

    kind: str
    label: str
    host: str
    records: tuple[tuple[str, str, str], ...]
    count: int


def worded(kind: str, host: str, records: Sequence[Mapping[str, Any]], declared: Declared | None) -> Reading:
    """One reading a run stated, in the words ``declared`` for its kind
    (``work_runs.wording``)."""

    if declared is None:
        return Reading(kind, "", host, (), len(records))
    toned = declared.tone if isinstance(declared, StatedKind) else lambda _record: ""
    worded = tuple((declared.title(record), declared.describe(record), toned(record)) for record in records)
    return Reading(kind, declared.label, host, worded, len(records))
