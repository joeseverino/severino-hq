"""Ansible's recap of each host a run played, as a playbook states it
(``host.recap``), in the words a run's page and its way say it, and what the
recaps a preview stated say of the machines it covers (``would_change``) and
name as what changes there (``named_changes``)."""

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict

from django.utils.text import get_text_list
from pydantic import TypeAdapter, ValidationError

from .labels import capfirst, dotted, say
from .quoted import Quoted
from .run_readings import Stated, StatedKind
from .tone import Phrase, Tone
from .ui import counted

if TYPE_CHECKING:
    from .run_reads import StatedReading

RECAP = "host.recap"


class NamedChange(TypedDict):
    """One change to what its playbook manages, in the playbook's own words."""

    change: Literal["added", "removed", "changed"]
    name: str
    said: str


class _Naming(TypedDict):
    # Absent where the playbook compares nothing, empty where nothing it compares changes.
    changes: NotRequired[list[NamedChange]]


_NAMING = TypeAdapter(_Naming)


def _changed(record: Mapping[str, Any]) -> int | None:
    """How many tasks changed the host, or would; None where its recap does
    not tell: a count it leaves out, or a host whose tasks stopped short."""

    counts = [record.get(name) for name in ("changed", "failed", "unreachable")]
    changed, *stopped = counts
    return changed if all(isinstance(count, int) for count in counts) and not any(stopped) else None


def _named(record: Mapping[str, Any]) -> tuple[tuple[Phrase, str], ...]:
    """What ``record``'s playbook says changes, a line each, or that nothing
    it compares does beside the tasks that change; that it could not be read
    where HQ refuses its list, and () where it states none. Only words:
    whether the host changes is Ansible's count (``_changed``)."""

    try:
        changes = _NAMING.validate_python(record).get("changes")
    except ValidationError:
        return ((Phrase("What it names as changed could not be read"), ""),)
    if changes:
        return tuple(
            (say(t"{Phrase(capfirst(each['change']))} {Quoted(each['name'])}"), Quoted(each["said"]))
            for each in changes
        )
    if changes is None or not _changed(record):
        return ()
    return ((Phrase("By its own comparison, nothing is added, removed or changed"), ""),)


def _recap(record: Mapping[str, Any]) -> Stated:
    host, changed, named = str(record.get("host") or ""), _changed(record), _named(record)
    if changed is None:
        if record.get("failed") or record.get("unreachable"):
            return Stated(host, "Failed", Tone.SERIOUS, f"{host}: Failed", named)
        return Stated(host, "Not stated", Tone.NEUTRAL, f"{host}: Not stated", named)
    if changed:
        said = counted(changed, "task changes", "tasks change")
        return Stated(host, said, Tone.ATTENTION, f"{host}: {said}", named)
    return Stated(host, "In sync", Tone.GOOD, "", named)


RECAP_KIND = StatedKind("Recap", _recap)


@dataclass(frozen=True, slots=True)
class InSync:
    """Every machine's recap says nothing would change."""


@dataclass(frozen=True, slots=True)
class Changes:
    """Every machine's recap tells, and ``said`` is what would change on each that would."""

    said: str


@dataclass(frozen=True, slots=True)
class NotTold:
    """No recap tells of some machine: ``said`` names each, then what is known to change."""

    said: str


def _recaps(readings: Iterable[StatedReading]) -> list[Mapping[str, Any]]:
    return [record for each in readings if each["kind"] == RECAP for record in each["records"]]


def named_changes(readings: Iterable[StatedReading]) -> tuple[tuple[Phrase, str], ...]:
    """Each line the recaps in ``readings`` name a change in (``_named``),
    led by its machine where they tell of several."""

    recaps = [RECAP_KIND.says(record) for record in _recaps(readings)]
    several = len(recaps) > 1
    return tuple(
        (say(t"{Quoted(recap.title)}: {lead}") if several else lead, said)
        for recap in recaps
        for lead, said in recap.lines
    )


def names_every_change(readings: Iterable[StatedReading]) -> bool:
    """Whether each machine the recaps in ``readings`` tell of is in sync, or
    ran to its end with what changes there named (``named_changes``)."""

    return all(
        (changed := _changed(record)) == 0 or (changed is not None and any(said for _lead, said in _named(record)))
        for record in _recaps(readings)
    )


def would_change(machines: Collection[str], readings: Iterable[StatedReading]) -> InSync | Changes | NotTold:
    """What a passed preview of ``machines`` says would change, from the
    ``readings`` it stated. A recap may name a machine beyond them, which its
    playbook reached: it counts as theirs do, though one missing cannot be told."""

    recaps = _recaps(readings)
    told = {str(record.get("host") or "") for record in recaps}
    stopped = [str(record.get("host") or "") for record in recaps if _changed(record) is None]
    unknown = list(dict.fromkeys((*(host for host in machines if host not in told), *stopped)))
    changes = [RECAP_KIND.says(record).clause for record in recaps if _changed(record)]
    if unknown:
        return NotTold(str(dotted(f"Not known what would change on {get_text_list(unknown, 'and')}", *changes)))
    return Changes(str(dotted(*changes))) if changes else InSync()
