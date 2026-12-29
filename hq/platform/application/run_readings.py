"""The readings a run stated, in the words their kind declares: a swept
reading's declaration, or one only a playbook states (``StatedKind``)."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NamedTuple, Protocol

from django.utils.text import get_text_list

from .tone import Phrase, Tone


class Declared(Protocol):
    """What a swept reading's kind declares of its records (``ObservationSpec``)."""

    @property
    def record(self) -> Any:
        """The class its schema reads each record as."""

    @property
    def label(self) -> str:
        """What the reading is called."""

    @property
    def title(self) -> Callable[[Any], str]:
        """Each record's name."""

    @property
    def describe(self) -> Callable[[Any], str]:
        """What each record says."""

    @property
    def verdict(self) -> Callable[[Any], Phrase] | None:
        """What a record a check stated comes to: that its machine is well, or what is wrong there."""


class Stated(NamedTuple):
    """One record a playbook stated, in its kind's words: its name, what it
    says and the tone of that, and what it says as a clause of its run's
    one-line result, "" for one only the run's detail shows; then each line
    under it, what leads it and what follows in its author's words."""

    title: str
    said: str
    tone: Tone
    clause: str = ""
    lines: tuple[tuple[Phrase, str], ...] = ()


@dataclass(frozen=True, slots=True)
class StatedKind:
    """What the records of a reading only a playbook states mean: what the
    reading is called, and each record in its words, read once (``Stated``)."""

    label: str
    says: Callable[[Mapping[str, Any]], Stated]
    # ``says`` for a preview's record, where what it tells is not yet done.
    previews: Callable[[Mapping[str, Any]], Stated] | None = None
    # What one machine's records come to together, as one clause of the run's
    # result and its tone, for a kind with a record of each thing it did.
    sums: Callable[[Sequence[Mapping[str, Any]]], tuple[str, Tone]] | None = None


@dataclass(frozen=True, slots=True)
class Reading:
    """One reading a run stated, in words: its kind and what it is called
    ("" where HQ declares nothing of it), its machine, each record's name,
    what it says, its tone ("" where its kind declares none) and the lines
    under it, how many records it holds, and each clause of the run's result its kind words for
    a record, with that record's tone."""

    kind: str
    label: str
    host: str
    records: tuple[tuple[str, str, str, tuple[tuple[Phrase, str], ...]], ...]
    count: int
    told: tuple[tuple[str, str], ...] = ()


def on_machines(said: str, *hosts: str) -> str:
    """What was done and where: "Released forgejo 9.0.1 on docker-host-01"."""

    return f"{said} on {get_text_list(list(hosts), 'and')}"


def worded(
    kind: str,
    host: str,
    records: Sequence[Mapping[str, Any]],
    declared: Declared | StatedKind | None,
    *,
    preview: bool = False,
) -> Reading:
    """One reading a run stated, in the words ``declared`` for its kind
    (``run_evidence.wording``)."""

    if declared is None:
        return Reading(kind, "", host, (), len(records))
    if not isinstance(declared, StatedKind):
        # A run states its machine's records under that machine's name, never in them (``inventory.keep_stated``).
        named = {"machine": host} if "machine" in declared.record.model_fields else {}
        typed, _refused = declared.record.admit({**record, **named} for record in records)
        described = tuple((declared.title(record), declared.describe(record), "", ()) for record in typed)
        verdicts = tuple(map(declared.verdict, typed)) if declared.verdict else ()
        told = tuple((said if said.tone == Tone.GOOD else on_machines(said, host), said.tone) for said in verdicts)
        return Reading(kind, declared.label, host, described, len(records), told)
    says = declared.previews if preview and declared.previews else declared.says
    stated = [says(record) for record in records]
    worded = tuple((each.title, each.said, each.tone, each.lines) for each in stated)
    told = tuple((each.clause, each.tone) for each in stated if each.clause)
    if declared.sums and (summed := declared.sums(records))[0]:
        told = (on_machines(summed[0], host), summed[1]), *told
    return Reading(kind, declared.label, host, worded, len(records), told)


# Where the kinds a run's readings may be are declared: the swept readings'
# specs, then those only a playbook states. Their owners sit above every list
# of work, so each is declared as the app starts (``declare``), read when
# first asked.
_DECLARED: list[Callable[[], Mapping[str, Declared | StatedKind]]] = []


def declare(kinds: Callable[[], Mapping[str, Declared | StatedKind]]) -> None:
    """Add the kinds ``kinds`` returns to those a reading is worded by, after any declared before."""

    _DECLARED.append(kinds)


def wording(kind: str) -> Declared | StatedKind | None:
    """What HQ declares a reading of ``kind`` means, from the first declaration that has it."""

    return next((found for kinds in _DECLARED if (found := kinds().get(kind)) is not None), None)
