"""Each workflow instance a person pressed or asked in, as the one row Needs
you, the dashboard and an agent read of it: from the first press or ask HQ
filed in it (``Filing``) to its end, then how it ended for ``OUTCOME_SHOWN``.

A finding a domain raises of an instance (``SequenceSpec.row_key``) is its
row, and a held request filed in it is evidence on that row, never a row of
its own; an instance no domain speaks for is drawn from its way. A held
request filed in no workflow is an instance of ``CHANGE``: its approval, then
the work its call queued."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.db.models import Q

from hq.domains.control_plane.models import UNENDED, ApprovalRequest, Filing, OperationRequest, OperationState
from hq.domains.control_plane.observations.host import PROVIDER as HOST
from hq.platform.core.lapses import Lapse

from .asks import DONE, FAILED, IDLE, RUNNING, Standing
from .findings.model import Finding, opens
from .labels import dotted, lower_first
from .projection import projected
from .routes import reverse
from .security import AGENT_SURFACES, OPERATOR_INTERFACES, internal_principal
from .sequences import (
    PERSON,
    Example,
    Lines,
    Read,
    Sequence,
    SequenceSpec,
    Step,
    StepSpec,
    declared,
    named as named_spec,
)
from .tone import Tone
lazy from .answer_clock import reached
lazy from .approval_review import ENDS_ON, ChangePreview, asked, ends, preview
lazy from .approvals import pending
lazy from .derivations import as_of
lazy from .history import asked_by
lazy from .ui import counted, ended
lazy from .work_runs import operation_name, standing

# How long an instance's row stays once it ended, so how it ended is read
# where it was asked; dismissed sooner like any row that is not a decision.
OUTCOME_SHOWN = timedelta(minutes=15)
# The doors a person, or an agent for one, asks through: work asked there is theirs.
_ASKERS = OPERATOR_INTERFACES | AGENT_SURFACES
# What holding a request means, said by its row.
HELD = "HQ writes nothing until an operator approves or rejects it."


@dataclass(frozen=True, slots=True)
class Instance:
    """One subject's way through one workflow, by the key HQ files its work
    under; no subject once its work moved it on."""

    spec: SequenceSpec[Any]
    key: str
    subject: Any
    sequence: Sequence

    @property
    def name(self) -> str:
        return f"{self.spec.name}:{self.key}"

    @property
    def lines(self) -> Lines | None:
        """What its way says where a row speaks of it (``SequenceSpec.lines``);
        one its subject moved on from says its newest work."""

        if self.subject is None:
            return Lines(self.sequence, self.sequence.steps[-1])
        return self.spec.lines(self.sequence)


# Work stays current, on the row of the instance it moves, until it ended that long ago.
_SHOWN = Lapse(tuple((state, "completed_at", OUTCOME_SHOWN) for state in OperationState if state not in UNENDED))


def _current_work() -> Any:
    """The work under way or ended within ``OUTCOME_SHOWN``, as a query."""

    every = OperationRequest.objects.all()
    return every.exclude(_SHOWN.q(as_of(_SHOWN, every))).values("pk")


def _ended(sequence: Sequence) -> bool:
    """Whether nothing is left for anyone to move: every step done, or one
    failed that no press of the person's takes on."""

    at = sequence.at
    return at is None or (at.standing.state == FAILED and sequence.next is None)


@projected
def instances() -> tuple[Instance, ...]:
    """Each instance a person pressed or asked in whose work is open or ended
    within ``OUTCOME_SHOWN``, and each change held or approved in no workflow."""

    current = Q(approval__state=ApprovalRequest.State.PENDING) | Q(operation__in=_current_work())
    keys = set(Filing.objects.filter(current).values_list("sequence", "key"))
    asked_by_person = (
        set(
            Filing.objects.filter(sequence__in={name for name, _key in keys}, key__in={key for _name, key in keys})
            .filter(Q(approval__isnull=False) | Q(operation__requested_interface__in=_ASKERS))
            .values_list("sequence", "key")
        )
        & keys
    )
    found = [
        instance
        for spec in declared()
        if spec is not CHANGE
        for instance in _of(spec, {key for name, key in asked_by_person if name == spec.name})
    ]
    return (*found, *_of(CHANGE, set(CHANGE.now())))


def _of(spec: SequenceSpec[Any], keys: set[str]) -> Iterable[Instance]:
    if not keys:
        return
    subjects = {spec.instance(key, subject): (key, subject) for key, subject in spec.now().items()}
    for key in sorted(keys):
        own, subject = subjects.get(key, (key, None))
        sequence = spec.of(subject, own) if subject is not None else _left(spec, key)
        if sequence is None or not sequence.steps:
            continue
        if not _ended(sequence) or ((at := _end_of(spec, key, sequence)) and not reached(at + OUTCOME_SHOWN)):
            yield Instance(spec, key, subject, sequence)


def _left(spec: SequenceSpec[Any], key: str) -> Sequence | None:
    """The way of an instance whose subject its work moved on from (an
    update once its container runs the release it moved to): the newest work
    filed in it, as every list of work says it stands."""

    work = spec.filed().get(key, ())
    if not work:
        return None
    newest = work[0]
    return Sequence(f"{spec.name}:{key}", operation_name(newest), (Step("Run", standing(newest), by=HOST),))


def _end_of(spec: SequenceSpec[Any], key: str, sequence: Sequence) -> datetime | None:
    """When the instance's last work ended, else when its last step stood as it ends."""

    work = spec.filed().get(key, ()) if spec is not CHANGE else (CHANGE.now()[key].work,)
    return max((each.completed_at for each in work if each and each.completed_at), default=None) or (
        sequence.steps[-1].standing.since
    )


def way(name: str) -> Sequence | None:
    """The way of the instance ``<workflow>:<key>`` names, listed or not; None where its subject is gone."""

    workflow, _, key = name.partition(":")
    spec = named_spec(workflow)
    subjects = spec.now().items() if spec is not None else ()
    return next((spec.of(subject, own) for own, subject in subjects if spec.instance(own, subject) == key), None)


@dataclass(frozen=True, slots=True)
class Evidence:
    """What a row carries of the instance it is the row of: its name, ""
    for none; each held request waiting in it, by id (a change's own while
    it waits); and how the work moving it stands while that is under way."""

    instance: str = ""
    asked: tuple[str, ...] = ()
    under_way: Standing | None = None


def evidence(finding: Finding) -> Evidence:
    """What ``finding``'s row carries of the instance it is the row of."""

    if (spec := named_spec(finding.rule)) is not None:
        name = f"{finding.rule}:{finding.subject}"
        own = (finding.subject,) if spec is CHANGE and finding.held else ()
        return Evidence(name, own or held_in().get(name, ()), finding.under_way)
    names = names_of(finding)
    held = held_in()
    listed = {instance.name: instance for instance in instances()}
    name = next(iter(names), "")
    lines = each.lines if (each := listed.get(name)) is not None else None
    return Evidence(
        name,
        tuple(dict.fromkeys(pk for name in names for pk in held.get(name, ()))),
        finding.under_way or (lines.under_way if lines is not None else None),
    )


def names_of(finding: Finding) -> tuple[str, ...]:
    """The instance of each workflow ``finding`` is the row of, by name."""

    return tuple(f"{spec.name}:{key}" for spec in declared() if (key := spec.row_key(finding)))


@projected
def held_in() -> Mapping[str, tuple[str, ...]]:
    """The held requests still waiting for a person, by the id of each, under
    each instance they were filed in as they were asked."""

    held = pending(principal=internal_principal("action-queue"), limit=None)
    found: dict[str, list[str]] = {}
    for name, key, pk in Filing.objects.filter(approval__in=held).values_list("sequence", "key", "approval"):
        found.setdefault(f"{name}:{key}", []).append(str(pk))
    return {name: tuple(ids) for name, ids in found.items()}


def row(instance: Instance) -> Finding | None:
    if isinstance(change := instance.subject, Change) and change.work is None:
        return asked_row(change.held)
    sequence, lines = instance.sequence, instance.lines
    if lines is None:
        return None
    at = lines.step
    return Finding(
        rule=instance.spec.name,
        subject=instance.key,
        severity=Tone.SERIOUS if lines.failed else Tone.ATTENTION,
        claim=sequence.about,
        gist=str(dotted(sequence.said, lines.explanation)),
        evidence=(*lines.stopped, *lines.facts),
        primary=opens(f"Open {lower_first(at.title)}", at.standing.url) if at.standing.url else None,
        since=at.standing.since,
        under_way=lines.under_way,
        says_its_work=True,
    )


# ----- A change held in no workflow -------------------------------------------


@dataclass(frozen=True, slots=True)
class Change:
    """A held request no workflow takes, and the newest work its call queued
    once approved, which no workflow takes either."""

    held: ApprovalRequest
    work: OperationRequest | None = None


def entry(held: ApprovalRequest) -> str:
    """The page a held request is decided on."""

    return reverse("core:approval_entry", kwargs={"approval_id": held.id})


def _approval(change: Change) -> Read:
    held = change.held
    if held.state == ApprovalRequest.State.PENDING:
        return Read(Standing(IDLE, url=entry(held)))
    return Read(Standing(DONE, since=held.decided_at, word="Approved", url=entry(held)))


def _run(change: Change) -> Read | None:
    return Read(standing(change.work)) if change.work is not None else None


DECISION = StepSpec("Approval", _approval, PERSON)
RUN = StepSpec("Run", _run, HOST)


def _changes() -> dict[str, Change]:
    """Each request held in no workflow that waits for a person, and each
    approved whose work is under way or ended within ``OUTCOME_SHOWN``, by its id."""

    filed = {pk for ids in held_in().values() for pk in ids}
    held = pending(principal=internal_principal("action-queue"), limit=None)
    work = (
        OperationRequest.objects.filter(approval__state=ApprovalRequest.State.APPROVED, filings__isnull=True)
        .exclude(approval__filings__isnull=False)
        .filter(pk__in=_current_work())
        .select_related("resource", "approval")
        .order_by("created_at")
    )
    return {
        **{str(row.pk): Change(row) for row in held if str(row.pk) not in filed},
        **{str(operation.approval_id): Change(operation.approval, operation) for operation in work},
    }


def asked_row(held: ApprovalRequest) -> Finding:
    """A held request's row while it waits for a person."""

    shown = preview(held)
    sentence = asked(held, shown, asked_by(ApprovalRequest, (held,)).get(str(held.pk)))
    ending = ends(held)
    return Finding(
        rule=CHANGE.name,
        subject=str(held.id),
        severity=Tone.ATTENTION,
        claim=str(sentence),
        why="An agent asked for this change. " + HELD,
        # A claim that says the whole change leaves nothing more to say of it.
        gist="" if sentence.whole else _asked_change(shown),
        evidence=((ENDS_ON, ending),) if ending else (),
        primary=opens("", entry(held)),
        since=held.created_at,
        held=True,
    )


def _asked_by(held: ApprovalRequest) -> str:
    """What was asked, by whom, as the audit row that holds the ask names them."""

    return str(asked(held, who=asked_by(ApprovalRequest, (held,)).get(str(held.pk))))


def _asked_change(shown: ChangePreview) -> str:
    """What an asked-for change would do, as far as its first three fields."""

    moves = [
        (
            f"{lower_first(row.named)} from {row.before} to {row.after or 'empty'}"
            if row.before
            else f"{lower_first(row.named)} set to {row.after}"
        )
        for row in shown.changes[:3]
    ]
    more = len(shown.changes) - len(moves)
    rest = f", and {counted(more, 'more field', 'more fields')}" if more > 0 else ""
    return ended(f"{shown.label}: {', '.join(moves)}{rest}") if moves else ""


# The example estate's agent's package upgrade, approved (``example_estate.automation.approved_held``).
_UPGRADE = "bbd3eddd-0c8c-5bd5-8bab-aa05ef2607f6"

CHANGE = SequenceSpec(
    "change",
    (DECISION, RUN),
    about=lambda change: _asked_by(change.held),
    subjects=_changes,
    examples={
        "asked": Example("held-run-asked", _UPGRADE, DECISION, IDLE, DECISION, row="approve"),
        "running": Example("held-run-running", _UPGRADE, RUN, RUNNING, row="waiting"),
        "failed": Example("held-run-failed", _UPGRADE, RUN, FAILED, row="yours"),
        "done": Example("held-run-done", _UPGRADE, row="yours"),
    },
)


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflow a change held in no other goes through."""

    return (CHANGE,)
