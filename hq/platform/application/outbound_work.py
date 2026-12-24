"""Work that reaches outside the process, declared once.

A request never waits on a network, a process or a timer
(``hq.platform.core.outbound``), so a domain declares such work as an
``OutboundWork``: a function called on a job's own thread with a ``Progress``,
the subject and the principal that asked. Its job, capability, route, control
and audit entries derive from that one declaration (docs/Plugins.md#outbound-work).
"""

import inspect
import logging
from annotationlib import Format
from collections.abc import Callable, Iterable
from dataclasses import KW_ONLY, dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from typing import Annotated, Any, NotRequired, TypedDict

from django.core.exceptions import ImproperlyConfigured
from django.db.models import F, Window
from django.db.models.fields.json import KT
from django.db.models.functions import RowNumber
lazy from django.utils import timezone

from hq.domains.control_plane.bridge_names import JobState as StateName
from hq.platform.application.json_schemas import MESSAGE
lazy from hq.domains.jobs.models import LAPSE, Job, JobState, live as live_job
lazy from hq.domains.jobs.runner import ALREADY_RUNNING, SCHEDULER, Progress, due_times, run, start, wait

from .asks import FAILED, Ask, Asked, AskedAnswer, Standing
from .checks import Need, broken, require
from .command_target import Target
from .contracts import DOTTED_NAME, Effect
from .describe import Describe
from .freshness import READ_AGAIN
from .integration_specs import CapabilitySpec, declared, requested
from .process_caches import kept
from .projection import projected
from .record_errors import RecordConflict
from .refusal_codes import Code
from .refusal_status import refuse
from .security import Principal, internal_principal
from .ui import ended
lazy from .domains import host_specs
lazy from .plugins import Composition, composition, plugin_outbound_work
lazy from .routes import reverse
lazy from .work_runs import job_run, standing_of

# ``jobs.Job.kind`` holds the name.
NAME_LIMIT = 64
# The job's label, and the button's words.
LABEL_LIMIT = 60
# The field a control posts its subject in.
SUBJECT_FIELD = "subject"
ANOTHER_RUNNING = "Busy with another one. Try again when it ends."

logger = logging.getLogger("severino.outbound_work")


# What a run is handed beside its progress, each only where it names it: the
# record it is about, and the principal it runs for.
RUN_KEYWORDS = ("subject", "principal")


@dataclass(frozen=True, slots=True)
class OutboundWork:
    """One piece of work a domain does outside the process.

    Every control and answer for the work reads its words from here. Work about
    one record names its ``target``; work about none may declare
    ``every`` so HQ keeps its data current (``start_due``).
    """

    # The job's kind, the capability's name and the last segment of the route.
    name: str
    # What the job, the audit entry and the command are called.
    label: str
    summary: str
    required_capability: str
    # Called as run(progress), with each of RUN_KEYWORDS it names; returns what the job stores
    # as its result, or raises jobs.Failed with a sentence saying why it failed.
    run: Callable[..., dict[str, Any] | None]
    _: KW_ONLY
    # The kind of record it is about, for work about one; its run is handed the name.
    target: Target[Any] | None = None
    # The resource it writes to, where that is not its target's.
    subject_resource: str | None = None
    # What HQ must hold for it to be asked, each of its record's name, None for
    # work about none (``CapabilitySpec.needs``).
    needs: tuple[Need, ...] = ()
    # A change somewhere else, never a read of HQ; given as its value's string too.
    effect: Effect = Effect.REMOTE_WRITE
    execution_notes: tuple[str, ...] = ()
    # For work about no one record: once this long has passed since it last
    # succeeded, HQ starts it. Such work keeps a reading current, so its
    # button says what every read again says (``freshness.READ_AGAIN``).
    every: timedelta | None = None
    # When what it reads is next due, for work whose readings each hold that
    # moment (``reading_due``), in place of ``every`` since it last succeeded.
    owed: Callable[[], datetime | None] | None = None
    # What its button says where that is shorter than the label.
    verb: str = ""
    # False for work only a timer or HQ itself asks for: no capability, control
    # or route offers it, so it needs no effect or required capability. The
    # host's own (``host_work``) is also what its units ask for by name.
    offered: bool = True
    # The kinds of reading the host's own work reads, so an ask for one
    # (``cadence.ask``) starts it: what an event makes due, read in HQ.
    reads: tuple[str, ...] = ()
    # Whether reading them now about a subject ("" any) would find anything
    # to read, so an ask that would not starts no job and an event that asks
    # only that is not stored (``inbound``); None: it always might.
    reads_due: Callable[[str], bool] | None = None
    # For the host's own work HQ starts once it serves, where this says it is
    # due then: what a boot leaves to derive or to read, which no boot waits
    # on. It says so until the work is done, not until it is started.
    due_at_start: Callable[[], bool] | None = None
    # The tools it is about, where its target names none (``CapabilitySpec.tools``).
    tools: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "effect", Effect(self.effect))

    @property
    def takes_subject(self) -> bool:
        return self.target is not None

    @property
    def words(self) -> str:
        """What its button says."""

        return READ_AGAIN if self.every else self.verb or self.label


@dataclass(frozen=True, slots=True)
class _NoArguments:
    """What is acted on is the target; there is nothing else to say."""


def validate(work: object) -> OutboundWork:
    """Refuse a declaration HQ could not run, when the composition loads."""

    if not isinstance(work, OutboundWork):
        raise ImproperlyConfigured("Outbound work is declared as OutboundWork.")
    if not DOTTED_NAME.fullmatch(work.name) or len(work.name) > NAME_LIMIT:
        raise ImproperlyConfigured(f"Invalid outbound work name {work.name!r}.")
    if not work.label or any(text != text.strip() or len(text) > LABEL_LIMIT for text in (work.label, work.verb)):
        raise ImproperlyConfigured(f"Outbound work {work.name!r} needs a short label.")
    if work.offered and not work.effect.changes:
        raise ImproperlyConfigured(f"Outbound work {work.name!r} reads only, so it is no outbound work.")
    if work.reads and work.offered:
        raise ImproperlyConfigured(f"Outbound work {work.name!r} is offered, so no ask of a reading starts it.")
    # Checked as what was given: a declaration does not have to respect the annotation.
    every: object = work.every
    if every is not None:
        if not isinstance(every, timedelta) or every <= timedelta(0):
            raise ImproperlyConfigured(
                f"Outbound work {work.name!r} declares an every that is not a positive timedelta."
            )
        if work.takes_subject:
            raise ImproperlyConfigured(
                f"Outbound work {work.name!r} is about one record, so nothing can be due on a cadence."
            )
        if work.verb:
            raise ImproperlyConfigured(f"Outbound work {work.name!r} is kept current, so its button says {READ_AGAIN}.")
    try:
        inspect.signature(work.run, annotation_format=Format.STRING).bind(
            None, **dict.fromkeys(declared(work.run, RUN_KEYWORDS))
        )
    except TypeError as exc:
        raise ImproperlyConfigured(
            f"Outbound work {work.name!r} must be run(progress), naming subject or principal where it takes them."
        ) from exc
    return work


@kept
def _declared(_composition: Composition) -> dict[str, OutboundWork]:
    declared: dict[str, OutboundWork] = {}
    # The host's domains declare theirs as an extension does, so neither can
    # take a name the other holds.
    extensions = plugin_outbound_work()
    for work in (*host_specs("outbound"), *extensions):
        validate(work)
        if work.reads and work in extensions:
            raise ImproperlyConfigured(
                f"Outbound work {work.name!r} reads a kind, which only the host's own work does."
            )
        if work.name in declared:
            raise ImproperlyConfigured(f"Duplicate outbound work {work.name!r}.")
        declared[work.name] = work
    return declared


@kept
def _host() -> frozenset[str]:
    return frozenset(work.name for work in host_specs("outbound") if not work.offered)


@kept
def readers() -> dict[str, str]:
    """Each kind the host's own work reads, and the name of the work that reads it."""

    return {kind: work.name for work in host_specs("outbound") for kind in work.reads}


def reader_of(kind: str) -> str:
    """The host's own work that reads ``kind``, by name, or ""."""

    return readers().get(kind, "")


def _finds(name: str, subject: str) -> bool:
    """Whether the host's own work ``name`` would find anything about ``subject`` (its ``reads_due``)."""

    check = _host_named(name).reads_due if name else None
    return check is None or check(subject)


def wanted(kinds: Iterable[str], subject: str) -> tuple[str, ...]:
    """Of ``kinds``, those a read about ``subject`` would find anything of: a
    kind HQ reads itself where its work's ``reads_due`` says so, any other always."""

    return tuple(kind for kind in kinds if _finds(reader_of(kind), subject))


def declared_work() -> dict[str, OutboundWork]:
    """Every piece of outbound work the composition declares, by name."""

    return _declared(composition())


def host_work() -> tuple[OutboundWork, ...]:
    """The host's own work, which nobody is offered: what its units ask for
    by name, and HQ starts itself."""

    return tuple(work for name, work in declared_work().items() if name in _host())


def job_names() -> dict[str, str]:
    """Each declared job's name in words, by its kind."""

    return {name: work.label for name, work in declared_work().items()}


def capability_specs() -> tuple[CapabilitySpec, ...]:
    """The capability each piece of offered work is asked for through."""

    return tuple(capability_for(work) for work in declared_work().values() if work.offered)


def capability_for(work: OutboundWork) -> CapabilitySpec:
    """The capability an adapter asks for the work through."""

    validate(work)
    if not work.offered:
        raise ImproperlyConfigured(f"Outbound work {work.name!r} is offered to nobody, so no capability asks for it.")

    return CapabilitySpec(
        work.name,
        work.summary,
        work.effect,
        work.required_capability,
        _NoArguments,
        partial(request_work, work),
        # A job holds the name of what it is about, never the record.
        work.target
        and replace(
            work.target,
            find=partial(_name_held, work.target.find),
            shared=partial(_name_held, work.target.drawn),
        ),
        subject_resource=work.subject_resource,
        needs=work.needs,
        execution_notes=(
            *work.execution_notes,
            "Runs in the background, one at a time.",
        ),
        label=work.label,
        verb=work.words,
        tools=work.tools,
    )


def _name_held(find: Callable[[Any], Any], name: str | int) -> str | None:
    return None if find(name) is None else str(name)


class WorkRequested(AskedAnswer):
    """Work asked of HQ, and the job doing it."""

    started: Annotated[bool, Describe("Whether this call started the work; false when it was already running.")]
    job: NotRequired[Annotated[str, Describe("The id of the job doing it; absent when another job holds the work.")]]


def _job_asked(job: Job, message: str) -> AskedAnswer:
    """How the job doing asked-for work stands."""

    return Asked(standing_of(job_run(job)), message).answer()


def request_work(work: OutboundWork, _command: Any, *, principal: Principal, current: str = "") -> WorkRequested:
    """Ask for the work, about ``current`` where it is about one record, and
    answer at once, as a capability answers.

    Reached only as a capability, which has authorized the caller and asked
    what it needs.
    """

    try:
        job = start(
            work.name,
            work.label,
            _job_work(work, current, principal),
            principal=principal,
            request={SUBJECT_FIELD: current},
        )
    except RecordConflict:
        live = live_job(work.name)
        if live is not None and live.request.get(SUBJECT_FIELD, "") == current:
            return {**_job_asked(live, ALREADY_RUNNING), "started": False, "job": str(live.pk)}
        # Another subject's run of the same work holds the one live slot.
        return {**Asked(Standing(FAILED, ANOTHER_RUNNING), message=ANOTHER_RUNNING).answer(), "started": False}
    return {**_job_asked(job, requested(work.words, current)), "started": True, "job": str(job.pk)}


def waited(answer: dict[str, Any]) -> dict[str, Any]:
    """``answer`` once the work it started has ended, saying how: what a shell
    prints, since no thread outlives it. Waited for after the call, whose
    transaction holds the write lock and whose time is bounded."""

    wait()
    job = Job.objects.filter(pk=answer["job"]).first() if answer.get("job") else None
    if job is None or job.is_live:
        return answer
    standing = standing_of(job_run(job))
    if standing.state == FAILED:
        return refuse(Code.WORK_FAILED, standing.note or ended(standing.label))
    return {**answer, **_job_asked(job, standing.note), "result": job.result}


def run_now(name: str, subject: str = "", *, principal: Principal) -> Job:
    """Do declared work to its end on the calling thread, and return its job.

    For a command a timer runs: the same job row, one-at-a-time rule and audit
    entry as a pressed button. Refused inside a request.
    """

    work = _named(name)
    if work.offered:
        principal.require(work.required_capability)
    require(work.needs, subject or None)
    return run(
        work.name,
        work.label,
        _job_work(work, subject, principal),
        actor=principal.actor,
        request={SUBJECT_FIELD: subject},
    )


def _job_work(work: OutboundWork, subject: str, principal: Principal) -> Callable[[Progress], dict[str, Any]]:
    given = {"subject": subject, "principal": principal}
    takes = declared(work.run, RUN_KEYWORDS)

    def job_work(progress: Progress) -> dict[str, Any]:
        return work.run(progress, **{keyword: given[keyword] for keyword in takes}) or {}

    return job_work


def _named(name: str) -> OutboundWork:
    work = declared_work().get(name)
    if work is None:
        raise LookupError(f"No outbound work named {name!r} is declared.")
    return work


def _host_named(name: str) -> OutboundWork:
    """The host's own work by name. Nothing else is done for a unit or for HQ's
    own start, so a caller naming work cannot reach an extension's or an
    offered capability's."""

    if name not in _host():
        raise ValueError(f"No host work named {name!r} is declared.")
    return _named(name)


def _scheduler() -> Principal:
    return internal_principal(SCHEDULER)


def run_for_host(name: str) -> dict[str, Any]:
    """Do the host's own work asked for over the bridge (the release
    rehearsal's) to its end, and say how it ended.

    A live job of the same kind is the answer, not a failure: the work is
    being done.
    """

    work = _host_named(name)
    try:
        job = run_now(work.name, principal=_scheduler())
    except RecordConflict:
        return {"name": name, "state": JobState.RUNNING, "note": ALREADY_RUNNING}
    return {"name": name, "state": job.state, "note": job_run(job).note, "job": str(job.pk)}


def start_reading(name: str) -> bool:
    """Start the host's own work ``name`` for an ask of a kind it reads, where
    it would find anything to read (``reads_due``); False where it would not
    or it is already running."""

    return _finds(name, "") and start_for_host(name)


def start_for_host(name: str) -> bool:
    """Start the host's own work on a thread of its own, for HQ that learned it
    is due; False when it is already running."""

    return _start(_host_named(name))


def _start(work: OutboundWork) -> bool:
    """Start ``work`` on a job of its own as HQ's scheduler; False when it is
    refused or already running."""

    principal = _scheduler()
    if work.offered:
        principal.require(work.required_capability)
    if broken(work.needs, None) is not None:
        return False
    try:
        start(
            work.name,
            work.label,
            _job_work(work, "", principal),
            principal=principal,
            request={SUBJECT_FIELD: ""},
        )
    except RecordConflict:
        return False
    return True


def start_due_at_start() -> datetime | None:
    """Start the host's own work due as HQ starts, each on a job of its own,
    and say when to try again: None unless a job the last process left live
    still holds its kind, which is until that job lapses."""

    held = []
    for work in host_work():
        try:
            if work.due_at_start is not None and work.due_at_start() and not start_for_host(work.name):
                held.append(work.name)
        except Exception:  # one piece that cannot start leaves the rest to start
            logger.exception("outbound_work.not_started name=%s", work.name)
    return LAPSE.next(Job.objects.filter(kind__in=held), timezone.now())


def on_a_cadence() -> tuple[tuple[OutboundWork, timedelta, datetime | None], ...]:
    """Each piece of declared work done on a cadence, with its interval and
    when it is next due (``runner.due_times``)."""

    declared = tuple((work, work.every) for work in declared_work().values() if work.every is not None)
    due = due_times((work.name, every, work.owed) for work, every in declared)
    return tuple((work, every, due[work.name]) for work, every in declared)


def start_due() -> datetime | None:
    """Start each piece of declared work whose cadence has come round, the
    host's and the extensions', on a job of its own, and say when the next
    comes due with time alone: None when none can, as when each is being done
    and its end is the write that asks again (``runner.due_times``)."""

    waiting = []
    for work, _every, at in on_a_cadence():
        if at is None:
            continue
        if at > timezone.now():
            waiting.append(at)
        else:
            try:
                _start(work)
            except Exception:  # one piece that cannot start leaves the rest to start
                logger.exception("outbound_work.not_started name=%s", work.name)
    return min(waiting, default=None)


def last_job(name: str, subject: str = "") -> Job | None:
    """The job that last did this work for this subject, or None."""

    offered = tuple(name for name, work in declared_work().items() if work.offered)
    return _last_jobs(offered if name in offered else (name,)).get((name, subject))


@projected
def _last_jobs(kinds: tuple[str, ...]) -> dict[tuple[str, str], Job]:
    """The job that last did each of ``kinds`` for each subject: one read for
    every control a page draws, whichever offered work and row each asks for."""

    subject = KT(f"request__{SUBJECT_FIELD}")
    newest = Window(RowNumber(), partition_by=[F("kind"), subject], order_by=F("created_at").desc())
    found = Job.objects.filter(kind__in=kinds).annotate(newest=newest).filter(newest=1)
    return {(job.kind, job.request.get(SUBJECT_FIELD)): job for job in found}


def ask(
    name: str,
    subject: str = "",
    *,
    title: str = "",
    refresh: str = "",
    primary: bool = False,
    compact: bool = False,
) -> Ask:
    """The control that asks for declared work, standing as its last job does.

    Live work is followed. Work that failed says why until it is asked for
    again. Work that ended well stands idle: the page shows what it stored.
    It says the work's declared words, which no caller overrides.
    """

    work = _named(name)
    if not work.offered:
        raise LookupError(f"Outbound work {name!r} is offered to nobody.")
    job = last_job(name, subject)
    standing = standing_of(job_run(job)) if job is not None else Standing()
    if job is not None and not standing.live and standing.state != FAILED:
        standing = Standing()
    unmet = None if standing.live else broken(work.needs, subject or None)
    return Ask(
        work.words,
        reverse("jobs:ask", args=[name]),
        standing=standing,
        follows="run",
        refresh=refresh,
        name=SUBJECT_FIELD,
        value=subject,
        title=title,
        primary=primary,
        compact=compact,
        refusal=unmet.said if unmet is not None else "",
    )


@MESSAGE
class JobOutcome(TypedDict):
    """How one piece of scheduled work ended. Running means a job of this kind was already live."""

    name: str
    state: StateName
    note: str
    job: NotRequired[str]
