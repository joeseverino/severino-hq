"""A finding's way through the playbook run started from it, declared as a
sequence (``sequences.SequenceSpec``): the run, then, where its playbook
fixes the finding's rule, the finding read again at HQ's next look at what
is open (``first_seen``), which settles whether the run cleared it. A run
pressed from a finding (``press_url``) is filed under its finding's key, so
each step is read from a record HQ already keeps: the run, and the look."""

from collections.abc import Iterable, Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import cached_property
from typing import TYPE_CHECKING, Any

from pydantic import TypeAdapter, ValidationError

from hq.domains.control_plane.models import ApprovalRequest, OperationRequest, WorkflowInstance
from hq.domains.control_plane.observations.host import PROVIDER as HOST

from .asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Standing
from .automation_runs import manifest_of, playbook_named
from .freshness import FIRST_SEEN
from .instance_rows import recent_rows, steps_said
from .integration_specs import Offer, capability_fields
from .projection import projected, read_once
from .readings import stored
from .security import Principal, cli_principal
from .sequence_steps import INSTANCE, PERSON
from .sequences import Example, Filed, Read, SequenceSpec, StepSpec, Then, named
lazy from . import cadence
lazy from .action_links import Press
lazy from .capabilities import command_spec
lazy from .facts import kinds_read, readings
lazy from .findings.derived import finding_key, raised_findings
lazy from .findings.fold import one_per_cause
lazy from .findings.model import machine_of, matters_of, rule_of
lazy from .findings.rules import COULD_NOT_RUN, rule_for
lazy from .machines import machine_index
lazy from .work_runs import standing

if TYPE_CHECKING:
    from .automation_procedures import AdoptedProcedure
    from .findings.model import Finding, LookInto
    from .machines import Machine


@dataclass(frozen=True)
class FindingRun:
    """A finding, by its key, the newest run started from it, and the run
    asked from it that waits for a person, while one does."""

    key: str
    run: OperationRequest | None
    asked: ApprovalRequest | None = None
    # When what the finding names was read, where its reader holds the finding
    # already: as a tuple, since None is a reading that says no time.
    seen: tuple[datetime | None] | None = None

    @cached_property
    def fixes(self) -> bool:
        """Whether its work fixes the finding, so its way ends at the finding
        read again: the finding's own press, or a playbook that fixes its rule."""

        if self.run is None:
            return False
        manifest = manifest_of(self.run.input)
        return manifest is None or rule_of(self.key) in manifest.fixes


def _run(way: FindingRun) -> Read | None:
    if way.asked is not None:
        return Read.asked_of(way.asked)
    return Read(standing(way.run)) if way.run is not None else None


def _settled(way: FindingRun) -> Read | None:
    if way.run is None or not way.fixes:
        return None
    ended = way.run.completed_at
    if standing(way.run).state != DONE or ended is None:
        return Read(Standing(IDLE))
    look = read_once("finding_flow.look", lambda: stored(FIRST_SEEN))
    if look is None or look.observed_at < ended:
        return Read(Standing(RUNNING, since=ended, word="Checking…"))
    if (look.value or {}).keys().isdisjoint(matters_of(way.key)):
        # Gone because its reading failed is no answer: only one taken since says it cleared.
        rule = rule_for(rule_of(way.key))
        read = _last_read(rule.reads, way.key) if rule is not None and rule.reads else None
        waits = _waits_on_a_reading(ended, read) if read is not None else None
        return Read(waits or Standing(DONE, word="Resolved", ended=look.observed_at))
    # Only a reading taken since the work ended says it did not clear: the
    # controller's next pass, or the machine's next report, may yet.
    read_at = way.seen[0] if way.seen is not None else _read_at(way.key)
    return Read(_waits_on_a_reading(ended, read_at) or Standing(FAILED, word="Not resolved", ended=read_at))


def _waits_on_a_reading(ended: datetime, read_at: datetime | None) -> Standing | None:
    """How work that ended at ``ended`` stands until what it was to settle,
    last read at ``read_at``, is read since; None once it was."""

    read_since = read_at is not None and read_at >= ended
    return None if read_since else Standing(RUNNING, since=ended, word=UNREAD)


def _last_read(kind: str, key: str) -> datetime | None:
    """When ``kind`` was last read of every machine the finding ``key`` is on, by
    what HQ holds of each there; else when the kind was, for one that names no
    machine, as a controller's reading of its own."""

    def of(machine: Machine | None) -> datetime | None:
        held = readings().about(machine.subject, kinds=(kind,)) if machine else ()
        return max((each.observed_at for each in held if each.observed_at), default=kinds_read().get(kind))

    return _since_all(of(machine_index().of(machine_of(matter))) for matter in matters_of(key))


def _read_at(key: str) -> datetime | None:
    """When everything the finding ``key`` names that still stands was last
    read, None where none does or one says no time."""

    return _since_all(finding.observed_at for finding in _among(_raised(key), key))


def _since_all(read: Iterable[datetime | None]) -> datetime | None:
    """The moment every one of ``read`` was read since, None where one never was."""

    every = tuple(read)
    known = [at for at in every if at is not None]
    return min(known) if known and len(known) == len(every) else None


def said_of(key: str) -> str:
    """The finding ``key`` as every row says it, which work started from it
    is titled by; "" where it stands no more, and for no key."""

    return found.said if key and (found := _said_whole(_raised(key), key)) is not None else ""


def _raised(key: str) -> tuple[Finding, ...]:
    return raised_findings(principal=cli_principal(), rule=rule_of(key))


def _among(every: Iterable[Finding], key: str) -> tuple[Finding, ...]:
    """Those of ``every`` the finding ``key`` names (``matters_of``)."""

    named = matters_of(key)
    return tuple(finding for finding in every if finding_key(finding) in named)


def _said_whole(every: Iterable[Finding], key: str) -> Finding | None:
    """The finding ``key`` as a row says it, where all it names stand and are still one (``one_per_cause``)."""

    return next((finding for finding in one_per_cause(_among(every, key)) if finding_key(finding) == key), None)


def _asks_still(way: FindingRun, _capability: str) -> bool:
    """Whether a run asked from a finding is still wanted: the finding
    stands, or its check could not run and so says nothing of it."""

    rule, names = rule_of(way.key), matters_of(way.key)
    # A finding another folds or stands for is told only where its rule is asked alone, and the reverse.
    for asked in (rule, ""):
        for finding in raised_findings(principal=cli_principal(), rule=asked):
            if finding_key(finding) in names or (finding.rule == COULD_NOT_RUN.name and finding.part == rule):
                return True
    return False


def _read_again(run: OperationRequest) -> dict[str, Any]:
    """Ask, once a run that may have cleared its finding ended, for what the
    finding rests on, which no event may tell and the settling waits on."""

    key = run.instance.key if run.instance is not None else ""
    if run.completed_at is None or not FindingRun(key, run).fixes:
        return {}
    for read in dict.fromkeys(finding.read_now for finding in _among(_raised(key), key)):
        if read is not None:
            cadence.ask(reads=read.kinds, connections=read.connection_refs, every=read.every_connection)
    return {}


# How work that ended stands until what it was to settle is read again.
UNREAD = "Checking…"
# The workflow's name, which a press's link names its instances by.
NAME = "finding_run"
RUN = StepSpec("Run", _run, HOST, asked=PERSON, then=Then(OperationRequest.Action.RUN, _read_again))
# A look a day after it ran that cannot say has stalled.
SETTLED = StepSpec("Check", _settled, HOST, stalls_after=timedelta(days=1))


@projected
def _carried() -> dict[str, WorkflowInstance]:
    """The newest instance of another workflow opened from each finding (the
    update a fix HQ proposed is), by the finding's key, while it is open and
    until a reading should have said since whether it cleared."""

    return _by_matter((row.finding, row) for row in recent_rows() if row.finding)


def _by_matter(rows: Iterable[tuple[str, WorkflowInstance]]) -> dict[str, WorkflowInstance]:
    """The last of ``rows``, each by the finding it was started from, for each
    finding that names: work started from several at once is each one's."""

    return {matter: row for key, row in rows for matter in matters_of(key)}


def _started_for(finding: Finding, rows: Mapping[str, WorkflowInstance]) -> tuple[WorkflowInstance, ...]:
    return tuple(dict.fromkeys(rows[each] for each in matters_of(finding_key(finding)) if each in rows))


def opened_from(finding: Finding) -> tuple[WorkflowInstance, ...]:
    """The instance of each workflow work was started in from ``finding``: its own run's, then the other's."""

    return (*_started_for(finding, _started()), *_started_for(finding, _carried()))


def unread(finding: Finding) -> Standing | None:
    """How work another workflow carried on for ``finding`` stands once it
    ended well there, until a reading of the finding since says whether it cleared."""

    row = next(iter(_started_for(finding, _carried())), None)
    if row is None or row.ended_at is None or any(step.state != DONE for step in steps_said(row)):
        return None
    return _waits_on_a_reading(row.ended_at, finding.observed_at)


def at_work(finding: Finding) -> WorkflowInstance | None:
    """The instance whose work, started from ``finding``, moves its way now
    (``Sequence.at_work``), so its press waits as a step's does, read from the
    finding itself rather than derived again; None while none does."""

    row = next(iter(_started_for(finding, _carried())), None)
    if row is not None and (spec := named(row.workflow)) is not None:
        moves = spec.live(row).at_work if row.ended_at is None else unread(finding) is not None
        return row if moves else None
    row = next((each for each in _started_for(finding, _started()) if each.ended_at is None), None)
    if row is None or (way := FINDING_RUN.being(row)) is None:
        return None
    return row if FINDING_RUN.of(replace(way, seen=(finding.observed_at,)), row.key).at_work else None


def finding_offers(capability: str, principal: Principal, key: str = "") -> dict[str, tuple[Offer, ...]]:
    """Each finding ``principal`` sees that offers a press of ``capability``
    now, or the one ``key`` names, by its key, with each such press; a
    playbook's run names the inputs the finding fills too. A press of any
    other command is filed only where its link named its finding."""

    if not command_spec(capability).permitted_to(principal):
        return {}
    manifest = playbook_named(capability)
    every = (*manifest.fixes, *manifest.investigates) if manifest is not None else ()
    return {
        found: offers
        for rule in dict.fromkeys((rule_of(key),) if key else every)
        for finding in (_rows(raised_findings(principal=principal, rule=rule), key) if rule_for(rule) else ())
        if key in ("", found := finding_key(finding))
        if (offers := tuple(_offered(finding, capability, manifest)))
    }


def _rows(every: tuple[Finding, ...], key: str) -> tuple[Finding, ...]:
    """``every`` finding a row may be of: each alone and those one row says
    at once, or the one ``key`` names, whichever of those its reader's row says."""

    if key:
        return (whole,) if (whole := _said_whole(every, key)) is not None else ()
    return (*every, *(finding for finding in one_per_cause(every) if finding.grouped))


def _offered(finding: Finding, capability: str, manifest: AdoptedProcedure | None) -> Iterator[Offer]:
    """Each press of ``capability`` ``finding`` offers for its instance
    (``SequenceSpec.naming``), a cause folding several findings building its
    one over every member's machine (``fold._steps``)."""

    instance = f"{NAME}:{finding_key(finding)}"
    for press in (*finding.offers, *finding.presses):
        if not isinstance(press, Press) or press.capability != capability or press.given.get(INSTANCE) != instance:
            continue
        if press.refused is None:
            yield _offered_as(press, manifest, finding.look_into)


def _offered_as(press: Press, manifest: AdoptedProcedure | None, look_into: LookInto) -> Offer:
    """``press`` as its instance offers it: on its record, or on the fields
    of its command it is given and those the finding fills."""

    if press.spec.target:
        return Offer(press.capability, press.subject)
    named = {**(press.target if isinstance(press.target, Mapping) else {}), **press.given}
    known = capability_fields(press.spec)
    filled = _filled(manifest, look_into) if manifest is not None else {}
    return Offer(press.capability, {name: value for name, value in named.items() if name in known} | filled)


def _filled(manifest: AdoptedProcedure, look_into: LookInto) -> dict[str, Any]:
    """The inputs ``manifest`` declares that a finding fills, by their dotted names."""

    filled: dict[str, Any] = {}
    declared = manifest.input_type.model_fields
    for name, value in look_into.inputs.items():
        if field := declared.get(name):
            with suppress(ValidationError):
                filled[f"parameters.{name}"] = TypeAdapter(field.rebuild_annotation()).validate_python(
                    value, strict=True
                )
    return filled


@projected
def _started() -> dict[str, WorkflowInstance]:
    """The newest instance work was started in from each finding, by its key, as
    ``recent_rows`` keeps them: one that is open before any that ended."""

    rows = sorted(recent_rows(), key=lambda row: row.ended_at is None)
    return _by_matter((row.key, row) for row in rows if row.workflow == NAME)


def _subject(filed: Filed) -> FindingRun | None:
    """The finding work was started from, with the newest run or the one asked; None for neither."""

    run = next(iter(filed.runs), None)
    return FindingRun(filed.key, run, filed.held) if run is not None or filed.held is not None else None


def _about(way: FindingRun) -> str:
    found = rule_for(rule_of(way.key))
    return found.title if found else "Finding"


# The example estate's stopped container a route reaches (``example_estate.infra.started``).
_STOPPED = "finding:route-to-stopped-container:service:logs.example.com"

FINDING_RUN = SequenceSpec(
    NAME,
    (RUN, SETTLED),
    about=_about,
    subject=_subject,
    # A finding is raised from no stale reading, and its work settles by when the finding was read.
    stands_on=None,
    # Its instances are the findings offering a run, each pressed from its finding's row.
    offering=finding_offers,
    needs=_asks_still,
    examples={
        "still-found": Example(
            "fix-from-finding", "finding:filesystem-nearly-full:machine:docker-host-01", SETTLED, FAILED, row="run"
        ),
        # A container a route reaches, asked to start from its finding: the work, then its next reading.
        "start-queued": Example("start-queued", _STOPPED, RUN, QUEUED, row="waiting"),
        "start-running": Example("start-running", _STOPPED, RUN, RUNNING, row="waiting"),
        "start-done": Example("start-done", _STOPPED, SETTLED, RUNNING, row="waiting"),
        "start-failed": Example("start-failed", _STOPPED, RUN, FAILED, row="run"),
    },
)


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflows HQ's playbook runs declare."""

    return (FINDING_RUN,)
