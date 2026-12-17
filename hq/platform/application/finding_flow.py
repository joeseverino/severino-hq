"""A finding's way through the playbook run started from it, declared as a
sequence (``sequences.SequenceSpec``): the run, then, where its playbook
fixes the finding's rule, the finding read again at HQ's next look at what
is open (``first_seen``), which settles whether the run cleared it. A run
pressed from a finding (``press_url``) is filed under its finding's key, so
each step is read from a record HQ already keeps: the run, and the look."""

from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cached_property
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from pydantic import TypeAdapter, ValidationError

from hq.domains.control_plane.models import ApprovalRequest, Filing, OperationRequest
from hq.domains.control_plane.observations.host import PROVIDER as HOST

from .asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Standing
from .automation_runs import capability_name, operation_registry
from .freshness import FIRST_SEEN
from .projection import projected
from .readings import stored
from .routes import reverse
from .security import Principal, cli_principal
from .sequences import INSTANCE, PERSON, Example, Read, SequenceSpec, StepSpec
lazy from .findings.derived import estate_findings, finding_key, rule_of
lazy from .findings.rules import rule_for
lazy from .work_runs import standing

if TYPE_CHECKING:
    from .automation_manifest import OperationManifest
    from .findings.model import Finding, LookInto
    from .integration_specs import Named


@dataclass(frozen=True)
class FindingRun:
    """A finding, by its key, the newest run started from it, and the run
    asked from it that waits for a person, while one does."""

    key: str
    run: OperationRequest | None
    asked: ApprovalRequest | None = None

    @cached_property
    def fixes(self) -> bool:
        """Whether its work fixes the finding, so its way ends at the finding
        read again: the finding's own press, or a playbook that fixes its rule."""

        if self.run is None:
            return False
        manifest = operation_registry().get(str((self.run.input or {}).get("operation", "")))
        return manifest is None or rule_of(self.key) in manifest.fixes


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
    if way.key not in (look.value or {}):
        return Read(Standing(DONE, word="Cleared"))
    # Only a reading taken since the work ended says it did not clear: the
    # controller's next pass, or the machine's next report, may yet.
    read_at = _read_at(way.key)
    if read_at is None or read_at < ended:
        return Read(Standing(RUNNING, since=ended, word="Waiting on a reading"))
    return Read(Standing(FAILED, word="Still found"))


def _read_at(key: str) -> datetime | None:
    """When what the finding ``key`` names was last read, None where it is
    not found or says no time."""

    found = (
        finding
        for finding in estate_findings(principal=cli_principal(), rule=rule_of(key))
        if finding_key(finding) == key
    )
    return next((finding.observed_at for finding in found), None)


# The workflow's name, which a press's link names its instances by.
NAME = "finding_run"
RUN = StepSpec("Run", _run, HOST, asked=PERSON)
# A look a day after it ran that cannot say has stalled.
SETTLED = StepSpec("Settled", _settled, HOST, stalls_after=timedelta(days=1))


def finding_offers(capability: str, principal: Principal, key: str = "") -> dict[str, Named]:
    """Each finding ``principal`` sees that offers a press of ``capability``
    now, or the one ``key`` names, by its key, with what its press names: for
    a playbook's run, what its form opens holding (the machines it names, and
    the inputs a finding of a rule the playbook investigates names). A press
    of any other command is filed only where its link named its finding, and
    names nothing more: its own route says what it runs on."""

    manifest = _playbook(capability)
    if manifest is not None:
        named = (*manifest.fixes, *manifest.investigates)
    elif key:
        named = (rule_of(key),)
    else:
        return {}
    found: dict[str, Named] = {}
    for rule in dict.fromkeys(named):
        for finding in estate_findings(principal=principal, rule=rule) if rule_for(rule) is not None else ():
            # A route may run another command than the one its press names (adopting creates).
            pressed = capability if manifest is not None else ""
            if (query := _offered_on(finding, pressed)) is None or key not in ("", finding_key(finding)):
                continue
            found[finding_key(finding)] = (
                _investigation_fields(manifest, list(query.get("hosts", ())), finding.look_into)
                if manifest is not None
                else {}
            )
    return found


def _offered_on(finding: Finding, capability: str) -> dict[str, list[str]] | None:
    """The address of ``finding``'s press of ``capability`` (of any, for ""), as its query,
    read from the one press it offers for its instance (``SequenceSpec.press_url``),
    which a cause folding several findings builds over every member's
    machine (``fold._steps``); None where it offers none."""

    instance = f"{NAME}:{finding_key(finding)}"
    for link in (*finding.offers, *finding.presses):
        query = parse_qs(urlsplit(link.url).query)
        if capability in ("", link.capability) and not link.refusal and query.get(INSTANCE) == [instance]:
            return query
    return None


def _playbook(capability: str) -> OperationManifest | None:
    """The adopted playbook a run of ``capability`` runs, None for none."""

    return next((each for each in operation_registry().values() if capability_name(each.id) == capability), None)


def _investigation_fields(manifest: OperationManifest, hosts: list[str], look_into: LookInto) -> dict[str, Any]:
    initial: dict[str, Any] = {"hosts": hosts}
    declared = manifest.input_type.model_fields
    for name, value in look_into.inputs.items():
        if field := declared.get(name):
            with suppress(ValidationError):
                initial[f"parameters.{name}"] = TypeAdapter(field.rebuild_annotation()).validate_python(
                    value, strict=True
                )
    return initial


def _subjects() -> dict[str, FindingRun]:
    """Each finding a run was started from, by its key, with the newest run."""

    held = Filing.objects.filter(sequence=NAME, approval__state=ApprovalRequest.State.PENDING)
    asked = {filed.key: filed.approval for filed in held.select_related("approval")}
    runs = FINDING_RUN.filed()
    return {key: FindingRun(key, runs.get(key, (None,))[0], asked.get(key)) for key in runs.keys() | asked.keys()}


def _row_of(finding: Finding) -> str:
    """The key of ``finding`` while anything is filed under it, an ask or a run."""

    return key if (key := finding_key(finding)) in _filed_keys() else ""


@projected
def _filed_keys() -> frozenset[str]:
    """Each finding something was filed under, an ask or a run."""

    return frozenset(Filing.objects.filter(sequence=NAME).values_list("key", flat=True))


def _about(way: FindingRun) -> str:
    found = rule_for(rule_of(way.key))
    return found.title if found else "Finding"


# The example estate's stopped container a route reaches (``example_estate.infra.started``).
_STOPPED = "finding:route-to-stopped-container:service:logs.example.com"

FINDING_RUN = SequenceSpec(
    NAME,
    (RUN, SETTLED),
    about=_about,
    subjects=_subjects,
    filed_as=lambda way: way.key,
    # Its instances are the findings offering a run, each pressed from its finding's row.
    offering=finding_offers,
    # A finding is the row of the runs started from it.
    row_of=_row_of,
    examples={
        "still-found": Example(
            "fix-from-finding", "finding:filesystem-nearly-full:machine:docker-host-01", SETTLED, FAILED, row="run"
        ),
        # The agent's run asked from the finding, held: the finding's one row carries its decisions.
        "asked": Example("finding-asked", "finding:reboot-pending:machine:docker-host-01", RUN, IDLE, row="approve"),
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
