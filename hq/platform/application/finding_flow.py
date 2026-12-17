"""A finding's way through the playbook run started from it, declared as a
sequence (``sequences.SequenceSpec``): the run, then, where its playbook
fixes the finding's rule, the finding read again at HQ's next look at what
is open (``first_seen``), which settles whether the run cleared it. A run
pressed from a finding (``press_url``) is filed under its finding's key, so
each step is read from a record HQ already keeps: the run, and the look."""

from contextlib import suppress
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from pydantic import TypeAdapter, ValidationError

from hq.domains.control_plane.models import ApprovalRequest, Filing, OperationRequest
from hq.domains.control_plane.observations.host import PROVIDER as HOST

from .asks import DONE, FAILED, IDLE, RUNNING, Standing
from .automation_runs import capability_name, operation_registry, runs_procedure
from .freshness import FIRST_SEEN
from .projection import projected
from .readings import stored
from .record_errors import PolicyError, RecordNotFound
from .routes import reverse
from .security import Principal
from .sequences import INSTANCE, Example, Read, SequenceSpec, StepSpec
lazy from .findings.derived import estate_findings, finding_key, rule_of
lazy from .findings.rules import rule_for
lazy from .findings.steps import Press
lazy from .work_runs import standing

if TYPE_CHECKING:
    from .automation_manifest import OperationManifest
    from .findings.model import Finding, LookInto


@dataclass(frozen=True)
class FindingRun:
    """A finding, by its key, the newest run started from it, and the run
    asked from it that waits for a person, while one does."""

    key: str
    run: OperationRequest | None
    asked: ApprovalRequest | None = None

    @cached_property
    def fixes(self) -> bool:
        """Whether the run's playbook fixes the finding's rule, so its way ends at the finding read again."""

        operation = str((self.run.input or {}).get("operation", "")) if self.run else ""
        manifest = operation_registry().get(operation)
        return manifest is not None and rule_of(self.key) in manifest.fixes


def _run(way: FindingRun) -> Read | None:
    if way.asked is not None:
        entry = reverse("core:approval_entry", kwargs={"approval_id": way.asked.id})
        return Read(Standing(IDLE, since=way.asked.created_at, word="Asked", url=entry))
    return Read(standing(way.run)) if way.run is not None else None


def _settled(way: FindingRun) -> Read | None:
    if way.run is None or not way.fixes:
        return None
    ended = way.run.completed_at
    if standing(way.run).state != DONE or ended is None:
        return Read(Standing(IDLE))
    look = stored(FIRST_SEEN)
    if look is None or look.observed_at < ended:
        return Read(Standing(RUNNING, since=ended, word="Reading again"))
    if way.key in (look.value or {}):
        return Read(Standing(FAILED, word="Still found"))
    return Read(Standing(DONE, word="Cleared"))


# The workflow's name, which a press's link names its instances by.
NAME = "finding_run"
RUN = StepSpec("Run", _run, HOST)
SETTLED = StepSpec("Settled", _settled, HOST)


def finding_run(capability: str, key: str, principal: Principal) -> dict[str, Any]:
    """The values a finding's fix or investigation fills its playbook's form
    with, only while this reader's finding offers that command: a key that
    names no finding the reader sees is a missing record, and a finding that
    does not offer the run refuses it as it stands."""

    rule = rule_of(key)
    raised = estate_findings(principal=principal, rule=rule) if rule_for(rule) is not None else ()
    finding = next((each for each in raised if finding_key(each) == key), None)
    if finding is None:
        raise RecordNotFound("No finding you can see has that key.")
    if (hosts := _offered_on(finding, capability)) is not None:
        return _investigation_fields(capability, list(hosts), finding.look_into)
    raise PolicyError("That finding does not offer this run now, so nothing ran.")


def finding_offers(capability: str, principal: Principal) -> dict[str, dict[str, tuple[str, ...]]]:
    """Each finding ``principal`` sees that offers a run of ``capability`` now,
    by its key, with the machines its press names: a finding of a rule the
    playbook fixes or investigates."""

    manifest = _playbook(capability)
    rules = (*manifest.fixes, *manifest.investigates) if manifest is not None else ()
    return {
        finding_key(finding): {"hosts": hosts}
        for rule in dict.fromkeys(rules)
        if rule_for(rule) is not None
        for finding in estate_findings(principal=principal, rule=rule)
        if (hosts := _offered_on(finding, capability)) is not None
    }


def _offered_on(finding: Finding, capability: str) -> tuple[str, ...] | None:
    """The machines ``finding``'s press of a run of ``capability`` names,
    where it offers one built for it (``SequenceSpec.press_url``); None where it offers none."""

    instance = f"{NAME}:{finding_key(finding)}"
    for link in (*finding.offers, *(step.link for step in finding.steps if isinstance(step, Press))):
        query = parse_qs(urlsplit(link.url).query)
        if link.capability == capability and not link.refusal and query.get(INSTANCE) == [instance]:
            return tuple(query.get("hosts", ()))
    return None


def _playbook(capability: str) -> OperationManifest | None:
    """The adopted playbook a run of ``capability`` runs, None for none."""

    return next((each for each in operation_registry().values() if capability_name(each.id) == capability), None)


def _investigation_fields(capability: str, hosts: list[str], look_into: LookInto) -> dict[str, Any]:
    initial: dict[str, Any] = {"hosts": hosts}
    manifest = _playbook(capability)
    declared = manifest.input_type.model_fields if manifest else {}
    for name, value in look_into.inputs.items():
        if field := declared.get(name):
            with suppress(ValidationError):
                initial[f"parameters.{name}"] = TypeAdapter(field.rebuild_annotation()).validate_python(
                    value, strict=True
                )
    return initial


def _subjects() -> dict[str, FindingRun]:
    """Each finding a run was started from, by its key, with the newest run."""

    held = ApprovalRequest.objects.filter(state=ApprovalRequest.State.PENDING, filings__sequence=NAME)
    asked = {key: row for row in held for key in row.filings.filter(sequence=NAME).values_list("key", flat=True)}
    runs = FINDING_RUN.filed()
    return {key: FindingRun(key, runs.get(key, (None,))[0], asked.get(key)) for key in runs.keys() | asked.keys()}


def _row_of(finding: Finding) -> str:
    """The key of ``finding`` from the first offer of a run started from it
    (``press_url``), for as long as anything is filed under it."""

    key = finding_key(finding)
    instance = f"{NAME}:{key}"
    links = (*finding.offers, *(step.link for step in finding.steps if isinstance(step, Press)))
    offered = any(parse_qs(urlsplit(link.url).query).get(INSTANCE) == [instance] for link in links)
    return key if offered or key in _filed_keys() else ""


@projected
def _filed_keys() -> frozenset[str]:
    """Each finding something was filed under, an ask or a run."""

    return frozenset(Filing.objects.filter(sequence=NAME).values_list("key", flat=True))


def _about(way: FindingRun) -> str:
    found = rule_for(rule_of(way.key))
    return found.title if found else "Finding"


FINDING_RUN = SequenceSpec(
    NAME,
    (RUN, SETTLED),
    about=_about,
    subjects=_subjects,
    filed_as=lambda way: way.key,
    # Its instances are the findings offering a run, each pressed from its finding's row.
    offering=finding_offers,
    pressed_by=runs_procedure,
    opens=finding_run,
    # A finding is the row of the runs started from it.
    row_of=_row_of,
    examples={
        "still-found": Example(
            "fix-from-finding", "finding:filesystem-nearly-full:machine:docker-host-01", SETTLED, FAILED, row="run"
        ),
        # The agent's run asked from the finding, held: the finding's one row carries its decisions.
        "asked": Example("finding-asked", "finding:reboot-pending:machine:docker-host-01", RUN, IDLE, row="approve"),
    },
)


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflows HQ's playbook runs declare."""

    return (FINDING_RUN,)
