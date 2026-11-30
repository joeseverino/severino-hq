"""A finding's way through the playbook run started from it, declared as a
sequence (``sequences.SequenceSpec``): the run, then, where its playbook
fixes the finding's rule, the finding read again at HQ's next look at what
is open (``first_seen``), which settles whether the run cleared it. A run
started from a finding keeps its finding's key as its correlation (the
command page's ``?finding=``), so each step is read from a record HQ
already keeps: the run, and the look."""

from dataclasses import dataclass
from functools import cached_property

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.observations.host import PROVIDER as HOST

from .asks import DONE, FAILED, IDLE, RUNNING, Standing
from .automation_runs import operation_registry
from .freshness import FIRST_SEEN
from .readings import stored
from .sequences import Example, Read, Sequence, SequenceSpec, StepSpec
lazy from .findings.derived import rule_of
lazy from .findings.rules import rule_for
lazy from .work_runs import run_row, standing_of

# What a finding's key begins with (``findings.model.matter_key``).
_FINDING = "finding:"


@dataclass(frozen=True)
class FindingRun:
    """A finding, by its key, and the newest run started from it."""

    key: str
    run: OperationRequest | None

    @cached_property
    def fixes(self) -> bool:
        """Whether the run's playbook fixes the finding's rule, so its way ends at the finding read again."""

        operation = str((self.run.input or {}).get("operation", "")) if self.run else ""
        manifest = operation_registry().get(operation)
        return manifest is not None and rule_of(self.key) in manifest.fixes


def _run(way: FindingRun) -> Read | None:
    return Read(standing_of(run_row(way.run))) if way.run is not None else None


def _settled(way: FindingRun) -> Read | None:
    if way.run is None or not way.fixes:
        return None
    ended = way.run.completed_at
    if way.run.state != OperationRequest.State.SUCCEEDED or ended is None:
        return Read(Standing(IDLE))
    look = stored(FIRST_SEEN)
    if look is None or look.observed_at < ended:
        return Read(Standing(RUNNING, since=ended, word="Reading again"))
    if way.key in (look.value or {}):
        return Read(Standing(FAILED, word="Still found"))
    return Read(Standing(DONE, word="Cleared"))


RUN = StepSpec("Run", _run, HOST)
SETTLED = StepSpec("Settled", _settled, HOST, waiting="After the run")


def _started_from(key: str):
    return OperationRequest.objects.filter(action=OperationRequest.Action.RUN, input__correlation=key)


def _subject(key: str) -> FindingRun:
    return FindingRun(key, _started_from(key).order_by("-created_at").first())


def _subjects() -> tuple[str, ...]:
    started = OperationRequest.objects.filter(
        action=OperationRequest.Action.RUN, input__correlation__startswith=_FINDING
    )
    return tuple(dict.fromkeys(str(key) for key in started.values_list("input__correlation", flat=True)))


def _about(way: FindingRun) -> str:
    found = rule_for(rule_of(way.key))
    return found.title if found else "Finding"


FINDING_RUN = SequenceSpec(
    "finding_run",
    (RUN, SETTLED),
    about=_about,
    subject=_subject,
    subjects=_subjects,
    examples={
        "still-found": Example(
            "fix-from-finding", "finding:filesystem-nearly-full:machine:docker-host-01", SETTLED, FAILED
        )
    },
)


def way_of(correlation: str, operation_id: str) -> Sequence | None:
    """The way of the finding a run was started from, which its correlation
    names, while that run is the way's newest; None for any other run."""

    if not correlation.startswith(_FINDING):
        return None
    way = _subject(correlation)
    return FINDING_RUN.of(way) if way.run is not None and str(way.run.pk) == str(operation_id) else None


def sequences() -> tuple[SequenceSpec, ...]:
    """The workflows HQ's playbook runs declare."""

    return (FINDING_RUN,)
