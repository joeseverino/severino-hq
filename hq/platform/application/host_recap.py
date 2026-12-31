"""Ansible's recap of each host a run played, as a playbook states it
(``host.recap``), with what the run's own output says it did there: what a
preview says of the machines it covers (``would_change``), and what each page
lists as changed (``changed_on``)."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import partial
from os.path import commonpath
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Annotated, Any, Literal, NotRequired, TypedDict

from django.utils.text import get_text_list
from pydantic import Field, TypeAdapter, ValidationError

from hq_bridge.protocol import STATED_PART

from .labels import dotted, say
from .projection import read_once
from .quoted import Quoted
from .run_evidence import CHECK, RUN_EVENTS, TaskOutcome, stated
from .run_outcome import LEFT_OUT
from .run_preview import MachinePreview, Touch, Verb
from .run_readings import Stated, StatedKind
from .tone import Phrase, Tone
from .ui import counted, first_few

if TYPE_CHECKING:
    from hq.domains.control_plane.models import OperationRequest

    from .run_reads import StatedReading

RECAP = "host.recap"
# The key HQ reads a recap with what the run's output says it did there under.
_DID = "did"
# Each verb as a preview says it, then as a run that ran says it.
_VERBS: Mapping[Verb, tuple[str, str]] = {
    "adds": ("Will add", "Added"),
    "changes": ("Will change", "Changed"),
    "removes": ("Will remove", "Removed"),
    "runs": ("Will run", "Ran"),
}
_NAMED: Mapping[str, Verb] = {"added": "adds", "changed": "changes", "removed": "removes"}
# The most things a verb names before it counts the rest, as it does the files of one folder.
_ON_A_PAGE = 8
# The most parts of a playbook a title names before it counts them.
_IN_A_TITLE = 2

# A line of what changes: what leads it, then what follows in the playbook's words or Ansible's.
type Line = tuple[Phrase, str]


class NamedChange(TypedDict):
    """One change to what its playbook manages, in the playbook's own words."""

    change: Literal["added", "removed", "changed"]
    name: str
    said: str


# A part of the setup, by the name its playbook gives it.
type _Part = Annotated[str, Field(min_length=1, max_length=60)]


class _Naming(TypedDict):
    # Absent where the playbook compares nothing, empty where nothing it compares changes.
    changes: NotRequired[list[NamedChange]]
    # What ``changes`` are all of, where every task that changed the host is that's; absent where another did.
    only: NotRequired[_Part]
    # The parts of the setup the run plays, whatever they change: absent where it plays every one, empty for none.
    plays: NotRequired[list[_Part]]


_NAMING = TypeAdapter(_Naming)


def _changed(record: Mapping[str, Any]) -> int | None:
    """How many tasks changed the host, or would; None where its recap does
    not tell: a count it leaves out, or a host whose tasks stopped short."""

    counts = [record.get(name) for name in ("changed", "failed", "unreachable")]
    changed, *stopped = counts
    return changed if all(isinstance(count, int) for count in counts) and not any(stopped) else None


def _naming(record: Mapping[str, Any]) -> _Naming | None:
    try:
        return _NAMING.validate_python(record)
    except ValidationError:
        return None


def _named(record: Mapping[str, Any]) -> list[NamedChange] | None:
    """What ``record``'s playbook says changes; None where HQ refuses its
    list. Only words: whether the host changes is Ansible's count (``_changed``)."""

    naming = _naming(record)
    return naming.get("changes") or [] if naming is not None else None


def _did(record: Mapping[str, Any]) -> dict[Verb, list[str]]:
    """What the run's output says it did on ``record``'s host, by verb, less
    what its playbook names the same."""

    named = {(_NAMED[each["change"]], each["name"]) for each in _named(record) or ()}
    found: dict[Verb, list[str]] = {}
    for each in record.get(_DID) or ():
        if named.isdisjoint({(each.verb, each.what), (each.verb, PurePosixPath(each.what).name)}):
            found.setdefault(each.verb, []).append(each.what)
    return found


def _lines(record: Mapping[str, Any], *, preview: bool) -> tuple[Line, ...]:
    """What changes on ``record``'s host: a line for each change its playbook
    names, then one for each verb of the rest."""

    named, did = _named(record), _did(record)
    tense = 0 if preview else 1
    lead = [
        (say(t"{Phrase(_VERBS[_NAMED[each['change']]][tense])} {Quoted(each['name'])}"), Quoted(each["said"]))
        for each in named or ()
    ]
    if named is None:
        lead = [(Phrase("Change list not readable"), Quoted(""))]
    rest = (
        (Phrase(words[tense]), Quoted(", ".join(_listed(did[verb])))) for verb, words in _VERBS.items() if verb in did
    )
    return (*lead, *rest)


def _listed(what: list[str]) -> list[str]:
    """``what`` one verb did, each as itself, what is past a few counted: the diff holds them all."""

    held: dict[str, list[str]] = {}
    for each in what:
        # A folder is told apart by its first two names, as "/etc/systemd" is.
        folder = "/".join(each.split("/")[:-1][:3]) if each.startswith("/") else each
        held.setdefault(folder, []).append(each)
    lines = [
        line
        for files in held.values()
        for line in (files if len(files) <= _ON_A_PAGE else [f"{counted(len(files), 'file')} in {commonpath(files)}"])
    ]
    return first_few(lines, _ON_A_PAGE)


def _brief(record: Mapping[str, Any], lines: tuple[Line, ...], *, preview: bool) -> str:
    """What a line of a row says of ``lines``: the one change, or the first its
    playbook names and how many more; else how many tasks change something."""

    if not lines:
        did = "will change" if preview else "changed"
        return counted(_changed(record) or 0, f"task {did}", f"tasks {did}")
    (lead, said), *rest = lines
    if _named(record):
        more = say(t" and {counted(len(rest), 'more change', 'more changes')}") if rest else ""
        return say(t"{lead}{Phrase(more)}")
    if rest or ", " in said:
        return counted(_changed(record) or len(lines), "change", "changes")
    return say(t"{lead} {Quoted(said)}")


def _recap(record: Mapping[str, Any], *, preview: bool = False) -> Stated:
    host, changed = str(record.get("host") or ""), _changed(record)
    lines = _lines(record, preview=preview)
    if changed is None:
        if record.get("failed") or record.get("unreachable"):
            return Stated(host, "Failed", Tone.SERIOUS, f"{host}: Failed", lines)
        return Stated(host, "Not stated", Tone.NEUTRAL, f"{host}: Not stated", lines)
    if changed:
        brief = _brief(record, lines, preview=preview)
        said = ("Will change" if preview else "Changed") if lines else brief
        return Stated(host, said, Tone.ATTENTION, f"{host}: {brief}", lines)
    return Stated(host, "No changes", Tone.GOOD, "", lines)


RECAP_KIND = StatedKind("Recap", _recap, previews=partial(_recap, preview=True))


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


def _touches(wrote: Iterable[str]) -> list[Touch]:
    return [each for text in wrote for each in MachinePreview(tuple(text.splitlines())).touches]


def _by_machine(touches: Iterable[Touch]) -> dict[str, list[Touch]]:
    found: dict[str, list[Touch]] = {}
    for each in touches:
        found.setdefault(each.machine, []).append(each)
    return found


def recapped(run: OperationRequest) -> tuple[StatedReading, ...]:
    """Each reading ``run`` stated, each recap with what its output says it did on that host."""

    def build() -> tuple[StatedReading, ...]:
        readings = stated(run.result or {})
        changed = any(_changed(each) for each in _recaps(readings))
        did = _by_machine(_touches(_written(run))) if changed else {}
        return tuple(
            {
                **each,
                "records": [{**record, _DID: did.get(str(record.get("host") or ""), ())} for record in each["records"]],
            }
            if each["kind"] == RECAP
            else each
            for each in readings
        )

    return read_once(f"host_recap.recapped:{run.pk}:{run.state}", build)


def _written(run: OperationRequest) -> list[str]:
    return list(run.hosts.exclude(preview="").order_by("host").values_list("preview", flat=True))


def states_recap(run: OperationRequest) -> bool:
    """Whether ``run`` stated how it left any machine, changed or not."""

    return bool(_recaps(stated(run.result or {})))


@dataclass(frozen=True, slots=True)
class HostSaid:
    """One machine's recap as facts to decide by, never as words: the commit
    it had, how many tasks change it, each change its playbook names by its
    name and what becomes of it, and what those are of where nothing else changes."""

    revision: str
    # None where the recap does not tell, as ``named`` is where HQ refuses its list.
    changed: int | None
    named: Mapping[str, str] | None
    only: str


def hosts_said(run: OperationRequest) -> dict[str, HostSaid]:
    """What ``run`` said of each machine its recap tells of."""

    return {
        str(record.get("host") or ""): HostSaid(
            str(record.get("revision") or ""),
            _changed(record),
            {each["name"]: each["change"] for each in named} if (named := _named(record)) is not None else None,
            str(record.get("only") or "") if named is not None else "",
        )
        for record in _recaps(stated(run.result or {}))
    }


def only_moves(run: OperationRequest) -> str:
    """What alone ``run`` changes, as each machine it changes says it; "" where
    one says none or another, or names more than a title holds (``_IN_A_TITLE``)."""

    said = {each.only for each in hosts_said(run).values() if each.changed != 0}
    only = said.pop() if len(said) == 1 else ""
    # A list of three or more is the one that takes a comma.
    return "" if "," in only else only


def plays(run: OperationRequest) -> tuple[str, ...] | None:
    """The parts of its playbook ``run`` played, as each machine's recap says them; None where one does not say."""

    said = [_naming(record) for record in _recaps(stated(run.result or {}))]
    if not said or any(each is None or "plays" not in each for each in said):
        return None
    return tuple(dict.fromkeys(part for each in said if each for part in each.get("plays", ())))


def few_parts(run: OperationRequest) -> str:
    """The parts alone ``run`` plays, by name; "" where a title cannot hold them, it plays every one or does not say."""

    found = plays(run) or ()
    return get_text_list([*found], "and") if len(found) <= _IN_A_TITLE else ""


def parts(run: OperationRequest) -> str:
    """What alone ``run`` plays, in words; "" where it plays every part or does not say."""

    if (found := plays(run)) is None:
        return ""
    return few_parts(run) or (counted(len(found), "part", "parts") if found else "No part")


def states_all(run: OperationRequest) -> bool:
    """Whether ``run`` stated a recap and its report left nothing it stated
    out. A machine that recap does not name was then not played: Ansible's
    lists every host with a task that ended, however it did."""

    return states_recap(run) and STATED_PART not in str((run.result or {}).get(LEFT_OUT) or "")


def changed_on(run: OperationRequest) -> dict[str, tuple[Line, ...]]:
    """What ``run`` changes on each machine it changes, a line each
    (``_lines``): by its recaps and its output, else by the tasks its worker
    saw change something."""

    preview = (run.input or {}).get(CHECK) is True
    recaps = _recaps(recapped(run))
    if recaps:
        told = {str(each.get("host") or ""): _lines(each, preview=preview) for each in recaps}
    else:
        did = _touches(_written(run)) or [
            Touch(str(each.get("host") or ""), "runs", str(each.get("task") or ""))
            for each in (run.result or {}).get(RUN_EVENTS) or ()
            if each.get("outcome") == TaskOutcome.CHANGED
        ]
        told = {machine: _lines({_DID: each}, preview=preview) for machine, each in _by_machine(did).items()}
    return {machine: lines for machine, lines in told.items() if lines}


def would_change(preview: OperationRequest) -> InSync | Changes | NotTold:
    """What ``preview``, which passed, says would change on the machines it
    ran on, and on any other its playbook reached, which counts as theirs do.
    One of its own machines no recap names cannot be told: a run that passed
    ran a task on each of them (``worker._ended``), so its recap is short of what it did there."""

    machines = (preview.input or {}).get("hosts") or ()
    recaps = _recaps(recapped(preview))
    told = {str(record.get("host") or "") for record in recaps}
    stopped = [str(record.get("host") or "") for record in recaps if _changed(record) is None]
    unknown = list(dict.fromkeys((*(host for host in machines if host not in told), *stopped)))
    changes = [_recap(record, preview=True).clause for record in recaps if _changed(record)]
    if unknown:
        return NotTold(str(dotted(f"Not known what would change on {get_text_list(unknown, 'and')}", *changes)))
    return Changes(str(dotted(*changes))) if changes else InSync()
