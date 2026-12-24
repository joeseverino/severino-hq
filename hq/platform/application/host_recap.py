"""Ansible's recap of each host a run played, as a playbook states it
(``host.recap``), in the words a run's page and its way say it, and what the
recaps a preview stated say of the machines it covers (``would_change``)."""

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from django.utils.text import get_text_list

from .run_readings import Stated, StatedKind
from .tone import Tone
from .ui import counted
lazy from .labels import dotted

if TYPE_CHECKING:
    from .run_reads import StatedReading

RECAP = "host.recap"


def _changed(record: Mapping[str, Any]) -> int | None:
    """How many tasks changed the host, or would; None where its recap does
    not tell: a count it leaves out, or a host whose tasks stopped short."""

    counts = [record.get(name) for name in ("changed", "failed", "unreachable")]
    changed, *stopped = counts
    return changed if all(isinstance(count, int) for count in counts) and not any(stopped) else None


def _recap(record: Mapping[str, Any]) -> Stated:
    host, changed = str(record.get("host") or ""), _changed(record)
    if changed is None:
        if record.get("failed") or record.get("unreachable"):
            return Stated(host, "Failed", Tone.SERIOUS, f"{host}: Failed")
        return Stated(host, "Not stated", Tone.NEUTRAL, f"{host}: Not stated")
    if changed:
        said = counted(changed, "task changes", "tasks change")
        return Stated(host, said, Tone.ATTENTION, f"{host}: {said}")
    return Stated(host, "In sync", Tone.GOOD, "")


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


def would_change(machines: Collection[str], readings: Iterable[StatedReading]) -> InSync | Changes | NotTold:
    """What a passed preview of ``machines`` says would change, from the
    ``readings`` it stated. A recap may name a machine beyond them, which its
    playbook reached: it counts as theirs do, though one missing cannot be told."""

    recaps = [record for each in readings if each["kind"] == RECAP for record in each["records"]]
    told = {str(record.get("host") or "") for record in recaps}
    stopped = [str(record.get("host") or "") for record in recaps if _changed(record) is None]
    unknown = list(dict.fromkeys((*(host for host in machines if host not in told), *stopped)))
    changes = [RECAP_KIND.says(record).clause for record in recaps if _changed(record)]
    if unknown:
        return NotTold(str(dotted(f"Not known what would change on {get_text_list(unknown, 'and')}", *changes)))
    return Changes(str(dotted(*changes))) if changes else InSync()
