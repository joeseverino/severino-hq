"""What a run shows for itself: its tasks' outcomes as its worker reports
them, the readings its playbook stated, and how it ended in a sentence.
Every list of work (``work_runs``) and each run's page read a run through
these."""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Any, NotRequired, TypedDict

from django.utils.text import get_text_list
from pydantic import Field, with_config

from hq.platform.core.lapses import LEASE_SECONDS

from .display_words import Code
from .quoted import Quoted
from .run_outcome import LEFT_OUT, OUTCOME, Ending
from .run_readings import Reading, worded, wording
from .tone import UNDER_WAY, Tally, Tone, Toned
from .ui import counted
lazy from .labels import dotted, lower_first

if TYPE_CHECKING:
    from hq.domains.control_plane.models import OperationRequest

    from .run_reads import StatedReading


class TaskOutcome(Toned):
    """What a run's task did on one host (the bridge's ``RunEvent``), in the
    tone a run's state takes for the same news: started while it is under way."""

    STARTED = "started", UNDER_WAY
    OK = "ok", Tone.GOOD
    CHANGED = "changed", Tone.GOOD
    SKIPPED = "skipped", Tone.NEUTRAL
    FAILED = "failed", Tone.SERIOUS
    UNREACHABLE = "unreachable", Tone.SERIOUS
    # The machine answered and refused the login's key.
    REFUSED = "refused", Tone.SERIOUS


@with_config(extra="forbid")
class RunEvent(TypedDict):
    """One task on one machine: started while it is under way, else how it ended."""

    host: Annotated[str, Field(max_length=253)]
    ran_for: NotRequired[
        Annotated[
            str,
            Field(
                max_length=253,
                description="The machine the task ran for, where it was delegated to host; left out of any other, "
                "and of one under way, which Ansible starts under the machine it runs for.",
            ),
        ]
    ]
    task: Annotated[str, Field(max_length=200)]
    outcome: Annotated[
        TaskOutcome,
        Field(
            description="How the task ended on its machine, or started while it is under way: refused where the "
            "machine answered and refused the login's key, unreachable where it could not be reached at all."
        ),
    ]
    message: Annotated[str, Field(max_length=500)]
    warnings: Annotated[
        list[Annotated[str, Field(max_length=500)]],
        Field(
            max_length=10,
            description="Each warning Ansible gave of the task, each in one line; empty when it gave none.",
        ),
    ]
    data: Annotated[
        str,
        Field(
            max_length=500,
            description="The task's message as JSON when it said data rather than words, with message empty; "
            "empty when it said words or nothing.",
        ),
    ]


@with_config(extra="forbid")
class RunProgress(TypedDict, total=False):
    """What a claimant says of its work as it renews the lease: a run's tasks so far, or what an action reached."""

    events: Annotated[
        list[RunEvent],
        Field(
            max_length=200,
            description="A run's tasks so far, in start order, replacing those HQ holds; left out, HQ's stand. "
            "An operation other than a run sends none.",
        ),
    ]
    status: Annotated[
        dict[str, Any],
        Field(
            description="What the action reached so far, in the shape its report says it, replacing what HQ holds; left out, HQ's stands.",
        ),
    ]


# The word of a run's input that makes it a preview, run in Ansible's check
# mode (the bridge's ``RunInput.check``), written by ``queue_run`` alone.
CHECK = "check"
# Where an ended run's result holds its tasks, each a ``RunEvent``, as its
# lease held them when its claim ended (``OperationLease.events``).
RUN_EVENTS = "events"
# Where it holds what its playbook stated (``RunStated``), read by ``stated`` alone.
STATED = "stated"
# What a run says whose worker stopped reporting before it ended, so what it
# changed is unknown: while its lease has run out, and once HQ ends it
# (``Ending.UNKNOWN``).
STOPPED_REPORTING = "Stopped reporting"


@dataclass(frozen=True, slots=True)
class RunEvidence:
    """What a piece of work shows for itself (``partials/_run_evidence.html``):
    its machines, its asker's correlation id, the worker holding it and until
    when while it is claimed, how many tries it took, its tasks' outcomes
    (each a ``RunEvent`` with its ``tone``), each reading its playbook
    stated, and what each name served of the certificate it checked.

    ``stated`` is each reading its playbook stated, a ``{host, kind,
    records}`` per machine and kind."""

    hosts: tuple[str, ...] = ()
    # The profile whose logins it plays as, for work a profile's worker
    # claims (a run, a scan, a try of the logins); empty for any other.
    profile: str = ""
    correlation: str = ""
    worker: str = ""
    lease_until: datetime | None = None
    attempts: int = 0
    events: tuple[dict[str, Any], ...] = ()
    stated: tuple[StatedReading, ...] = ()
    # The certificate's fingerprint, and each name's answer (``matches_expected``).
    expected: str = ""
    consumers: tuple[dict[str, Any], ...] = ()
    # Where it is drawn already names its machines (a machine's page, a
    # Machines column), so it does not name them again.
    machines_said: bool = False
    # Whether it ran in check mode, so what it says would be done is not yet done.
    preview: bool = False
    # Whether it only reads, so its tasks' changes are nothing to count.
    reads: bool = False

    def __post_init__(self) -> None:
        # Every way a run's evidence is built reads its tasks through one parser.
        object.__setattr__(self, "events", tuple(run_event(event) for event in self.events))

    @property
    def under_way(self) -> tuple[dict[str, Any], ...]:
        """The tasks started and not yet ended while a worker holds the run."""

        return (
            tuple(event for event in self.events if event.get("outcome") == TaskOutcome.STARTED) if self.worker else ()
        )

    @property
    def readings(self) -> tuple[Reading, ...]:
        """Each reading in the words its kind declares (``wording``); one of a
        kind HQ declares none for is named and counted, its records left to
        its page's raw data."""

        return tuple(
            worded(
                str(each["kind"]), str(each["host"]), each["records"], wording(str(each["kind"])), preview=self.preview
            )
            for each in self.stated
        )

    @property
    def heard(self) -> datetime | None:
        """When its worker last reached HQ: each claim and renewal leases it for ``LEASE_SECONDS`` more."""

        return self.lease_until - timedelta(seconds=LEASE_SECONDS) if self.lease_until else None

    @property
    def names_each_machine(self) -> bool:
        """Whether each task and reading names its machine: not where the run's
        one machine is named above them."""

        acted_on = {event["host"] for event in self.events if event.get("host")}
        acted_on.update(str(each["host"]) for each in self.stated)
        return not (len(self.hosts) == 1 and acted_on <= set(self.hosts))

    def _toned(self, *tones: Tone) -> tuple[tuple[str, Tone], ...]:
        return tuple((said, Tone(tone)) for reading in self.readings for said, tone in reading.told if tone in tones)

    @property
    def amiss(self) -> tuple[tuple[str, Tone], ...]:
        """Each clause its readings' kinds word in a tone to act on, with that tone."""

        return self._toned(Tone.ATTENTION, Tone.SERIOUS)

    @property
    def warned(self) -> tuple[tuple[str, Tone], ...]:
        """Each task's warnings, listed in a line, in the tone to act on."""

        # The task and what Ansible warned of it are the playbook's own words.
        return tuple(
            (Quoted(str(dotted(str(event.get("task") or ""), get_text_list(event["warnings"], "and")))), Tone.ATTENTION)
            for event in self.events
            if event.get("warnings")
        )

    @property
    def told(self) -> str:
        """What its readings say it did, in a sentence: each clause to act
        on, else each its kind says in a good tone; "" where none says either.
        What each record is (a revision, a digest) is the run's detail. A
        task's warnings stand beside the task, never in what the run did."""

        said = list(dict.fromkeys(line for line, _tone in self.amiss or self._toned(Tone.GOOD)))
        return "; ".join(said[:1] + [lower_first(line) for line in said[1:]])

    @property
    def tallied(self) -> str:
        """How many of its tasks ended and what they did, in words ("8 tasks,
        2 changed", "3 tasks, no changes, 1 failed"; "will change" in a
        preview; "3 tasks, none failed" of a run that only reads); "" with
        none ended. Each task's outcome is the run's detail."""

        tally = Tally(str(event.get("outcome") or "") for event in self.events)
        ended = sum(tally[each] for each in TaskOutcome if each != TaskOutcome.STARTED)
        if not ended:
            return ""
        changed = tally[TaskOutcome.CHANGED]
        did = f"{changed} {'will change' if self.preview else 'changed'}" if changed else "no changes"
        amiss = [f"{count} {outcome}" for count, outcome in tally.drawn(TaskOutcome) if outcome.tone == Tone.SERIOUS]
        return ", ".join([counted(ended, "task"), *((amiss or ["none failed"]) if self.reads else (did, *amiss))])

    @property
    def affected(self) -> tuple[dict[str, Any], ...]:
        return tuple(item for item in self.consumers if item.get("matches_expected") is False)

    @property
    def matched(self) -> int:
        return sum(1 for item in self.consumers if item.get("matches_expected") is True)

    def __bool__(self) -> bool:
        return bool(
            (self.hosts and not self.machines_said)
            or self.correlation
            or self.worker
            or self.attempts > 1
            or self.events
            or self.stated
            or self.affected
            or self.matched
        )


# How a check of logind's locks words those that refuse a shutdown, as its
# run's result says it: "0 blocking and 1 delaying shutdown locks".
_BLOCKING = re.compile(r"\b(\d+) blocking\b")


def locks_held(message: str) -> int | None:
    """How many locks refuse a shutdown, as a check's ``message`` counts them; None where it counts none."""

    found = _BLOCKING.search(message)
    return int(found[1]) if found else None


def locks_said(message: str) -> str:
    """What ``locks_held`` of a check's ``message`` comes to, in a line; "" where it counts none."""

    if (held := locks_held(message)) is None:
        return ""
    return f"{counted(held, 'lock blocks', 'locks block')} a restart" if held else "Nothing blocks a restart"


def run_said(result: Mapping[str, Any], evidence: RunEvidence) -> str:
    """What an ended run did, in a sentence, from how it ended (``ended_as``),
    then what its report left out: one that ran to the end says what its
    readings say, else the result its playbook stated, else how its tasks
    ended; one that failed names the task and machine; one cancelled says
    why HQ called it off and how far its tasks got. "" for one HQ holds no
    ending of."""

    found = result.get(OUTCOME)
    if not found:
        return ""
    message = Quoted(found["message"])
    task, host = found["task"], found["host"]
    match Ending(found["ending"]):
        case Ending.SUCCEEDED:
            tallied = evidence.tallied
            said = evidence.told or locks_said(message) or message or (f"Ran {tallied}" if tallied else "")
        case Ending.TASK_FAILED:
            # The task's name in quotes, so the playbook's words read as the name they are beside the State.
            said = f"Failed at “{task}” on {host}" if host else f"Failed at “{task}”"
        case Ending.UNREACHABLE:
            said = f"{host} could not be reached"
        case Ending.KEY_REFUSED:
            said = f"{host} refused the key for {found['message']}"
        case Ending.ERRORED | Ending.REFUSED:
            said = message
        case Ending.TIMED_OUT:
            said = "Timed out"
        case Ending.CANCELLED:
            # Why HQ called it off, where it did (``resource_operations.CALLED_OFF``).
            tallied = evidence.tallied
            said = str(dotted(found["message"], f"Cancelled after {tallied}" if tallied else ""))
        case Ending.PAUSED:
            said = "Stopped: the agent is paused or blocked"
        case Ending.LEASE_LOST:
            said = str(dotted("Stopped when its lease could not be renewed", message))
        case Ending.UNKNOWN:
            said = message or STOPPED_REPORTING
    return str(dotted(said, result.get(LEFT_OUT) or ""))


def run_events(operation: OperationRequest) -> tuple[dict[str, Any], ...]:
    """A run's tasks so far, in the order they started: from its lease while
    a worker holds it, then from its result."""

    held = operation.lease.events if operation.lease else (operation.result or {}).get(RUN_EVENTS)
    return tuple(held or ())


def doing(events: Iterable[Mapping[str, Any]]) -> str:
    """What a run's worker does now, by the ``events`` it is in: the lines
    those say of how far they are, else each task's name, once for all its machines; "" between two."""

    started = [event for event in events if event.get("outcome") == TaskOutcome.STARTED]
    lines, names = (
        dict.fromkeys(str(said) for event in started if (said := event.get(key))) for key in ("message", "task")
    )
    return get_text_list([*(lines or names)], "and")


def stopped_at(events: Iterable[Mapping[str, Any]]) -> tuple[str, Quoted] | None:
    """The task a run stopped on, the first that ended badly, and what that
    task said, in its own words; None where none did."""

    bad = (TaskOutcome.FAILED, TaskOutcome.UNREACHABLE, TaskOutcome.REFUSED)
    failed = next((event for event in events if event.get("outcome") in bad), None)
    if failed is None:
        return None
    return str(failed.get("task") or ""), Quoted(str(failed.get("message") or ""))


def run_event(reported: Mapping[str, Any]) -> dict[str, Any]:
    """One task as a page draws it: its outcome as HQ declares it
    (``TaskOutcome``), or as the bridge named it where HQ does not, what it
    said as the playbook's own words, and what it said as data as code."""

    outcome = reported.get("outcome") or ""
    outcome = next((each for each in TaskOutcome if each == outcome), outcome)
    return {
        **reported,
        "message": Quoted(reported.get("message") or ""),
        "data": Code(reported.get("data") or ""),
        "warnings": list(reported.get("warnings") or ()),
        "outcome": outcome,
        "tone": outcome.tone if isinstance(outcome, TaskOutcome) else "",
    }


def stated(result: dict[str, Any]) -> tuple[StatedReading, ...]:
    """Each reading a run's playbook stated, as ``RunEvidence``'s ``stated``:
    by machine then kind, each A to Z, with its records."""

    readings = (result.get(STATED) or {}).get("readings") or {}
    return tuple(
        {"host": host, "kind": kind, "records": list(records)}
        for host, kinds in sorted(readings.items())
        for kind, records in sorted(kinds.items())
    )
