"""A finding's way through the playbook run started from it, declared as a
sequence (``sequences.SequenceSpec``): the run, then, where its playbook
fixes the finding's rule, the finding read again at HQ's next look at what
is open (``first_seen``), which settles whether the run cleared it. A run
pressed from a finding (``press_url``) is filed under its finding's key, so
each step is read from a record HQ already keeps: the run, and the look."""

from collections.abc import Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import cached_property
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from pydantic import TypeAdapter, ValidationError

from hq.domains.control_plane.models import ApprovalRequest, OperationRequest
from hq.domains.control_plane.observations.host import PROVIDER as HOST

from .asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Standing, waits_for_person
from .automation_runs import manifest_of, playbook_named
from .freshness import FIRST_SEEN
from .integration_specs import Offer, capability_fields
from .projection import projected
from .readings import stored
from .security import Principal, cli_principal
from .sequences import INSTANCE, PERSON, Example, Holds, Read, SequenceSpec, StepSpec, declared
lazy from .capabilities import command_spec
lazy from .command_routes import named_at, runs_at
lazy from .findings.derived import estate_findings, finding_key, rule_of
lazy from .findings.rules import COULD_NOT_RUN, rule_for
lazy from .work_runs import standing

if TYPE_CHECKING:
    from .automation_manifest import OperationManifest
    from .findings.model import Finding, LookInto
    from .workflow_contracts import ActionLink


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
        return Read(waits_for_person(way.asked))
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
    read_at = way.seen[0] if way.seen is not None else _read_at(way.key)
    if read_at is None or read_at < ended:
        return Read(Standing(RUNNING, since=ended, word=UNREAD))
    return Read(Standing(FAILED, word="Still found"))


def _read_at(key: str) -> datetime | None:
    """When what the finding ``key`` names was last read, None where it is
    not found or says no time."""

    found = estate_findings(principal=cli_principal(), rule=rule_of(key))
    return next((finding.observed_at for finding in found if finding_key(finding) == key), None)


def _asks_still(way: FindingRun, _held: ApprovalRequest) -> bool:
    """Whether a run asked from a finding is still wanted: the finding
    stands, or its check could not run and so says nothing of it."""

    rule = rule_of(way.key)
    # A finding another folds or stands for is told only where its rule is asked alone, and the reverse.
    for asked in (rule, ""):
        for finding in estate_findings(principal=cli_principal(), rule=asked):
            if finding_key(finding) == way.key or (finding.rule == COULD_NOT_RUN.name and finding.part == rule):
                return True
    return False


# How work that ended stands until what it was to settle is read again.
UNREAD = "Waiting on a reading"
# The workflow's name, which a press's link names its instances by.
NAME = "finding_run"
RUN = StepSpec("Run", _run, HOST, asked=PERSON)
# A look a day after it ran that cannot say has stalled.
SETTLED = StepSpec("Settled", _settled, HOST, stalls_after=timedelta(days=1))


@projected
def _carried() -> dict[str, tuple[SequenceSpec[Any], str]]:
    """Each finding whose newest work is a step of another workflow's too (the
    fix HQ proposed, an update from there on), by its key, with that workflow
    and the instance there, the one whose subject stands: the finding is that
    instance's row, and has no way of its own."""

    newest = {work[0].pk: key for key, work in FINDING_RUN.filed().items()}
    found: dict[str, tuple[SequenceSpec[Any], str]] = {}
    for spec in declared():
        if spec.record or spec.asks or spec.offering is not None:
            continue
        keys = [(newest[each.pk], key) for key, work in spec.filed().items() for each in work if each.pk in newest]
        for finding, key in sorted(keys, key=lambda each: (spec.subject_of(each[1]) is None, each[1])):
            found.setdefault(finding, (spec, key))
    return found


def carried_as(finding: Finding) -> str:
    """The instance of another workflow the work started from ``finding`` is a step of, by name; "" for none."""

    spec, key = _carried().get(finding_key(finding), (None, ""))
    return f"{spec.name}:{key}" if spec is not None else ""


def carries(name: str) -> bool:
    """Whether the instance ``name`` of another workflow is work started from a finding, whose row is the finding's."""

    return any(f"{spec.name}:{key}" == name for spec, key in _carried().values())


def unread(finding: Finding) -> Standing | None:
    """How work another workflow carried on for ``finding`` stands once it
    ended well there, until a reading of the finding since says whether it cleared."""

    spec, key = _carried().get(finding_key(finding), (None, ""))
    if spec is None or spec.subject_of(key) is not None:
        return None
    newest = spec.filed()[key][0]
    if (ended := newest.completed_at) is None or standing(newest).state != DONE:
        return None
    read_since = finding.observed_at is not None and finding.observed_at >= ended
    return None if read_since else Standing(RUNNING, since=ended, word=UNREAD)


def at_work(finding: Finding) -> bool:
    """Whether work started from ``finding`` moves its way now
    (``Sequence.at_work``), so its press waits as a step's does, read from the
    finding itself rather than derived again."""

    key = finding_key(finding)
    if (carried := _carried().get(key)) is not None:
        spec, name = carried
        if (subject := spec.subject_of(name)) is not None:
            return spec.of(subject[1], subject[0]).at_work
        return spec.filed()[name][0].completed_at is None or unread(finding) is not None
    way = FINDING_RUN.now().get(key)
    return way is not None and FINDING_RUN.of(replace(way, seen=(finding.observed_at,)), key).at_work


def finding_offers(capability: str, principal: Principal, key: str = "") -> dict[str, tuple[Offer, ...]]:
    """Each finding ``principal`` sees that offers a press of ``capability``
    now, or the one ``key`` names, by its key, with each such press, read from
    its own link (``_offered_at``); a playbook's run names the inputs the
    finding fills too. A press of any other command is filed only where its
    link named its finding."""

    manifest = playbook_named(capability)
    if manifest is not None:
        named = (*manifest.fixes, *manifest.investigates)
    elif key:
        named = (rule_of(key),)
    else:
        return {}
    return {
        found: offers
        for rule in dict.fromkeys(named)
        for finding in (estate_findings(principal=principal, rule=rule) if rule_for(rule) is not None else ())
        if key in ("", found := finding_key(finding))
        if (offers := tuple(_offered(finding, capability, manifest)))
    }


def _offered(finding: Finding, capability: str, manifest: OperationManifest | None) -> Iterator[Offer]:
    """Each press of ``capability`` ``finding`` offers for its instance
    (``SequenceSpec.naming``), a cause folding several findings building its
    one over every member's machine (``fold._steps``)."""

    instance = [f"{NAME}:{finding_key(finding)}"]
    for link in (*finding.offers, *finding.presses):
        if link.refusal or parse_qs(urlsplit(link.url).query).get(INSTANCE) != instance:
            continue
        if (offer := _offered_at(link)).command != capability:
            continue
        if manifest is not None and isinstance(offer.on, Mapping):
            offer = replace(offer, on={**offer.on, **_filled(manifest, finding.look_into)})
        yield offer


def _offered_at(link: ActionLink) -> Offer:
    """The press ``link`` is, as its address answers it: the command its route
    runs, where one does, on the link's record, or on the fields that
    address names."""

    command = runs_at(link.url) or link.capability
    spec = command_spec(command)
    if spec.target_kind:
        return Offer(command, link.target)
    named: dict[str, Any] = named_at(link.url)
    return Offer(command, {name: value for name, value in named.items() if name in capability_fields(spec)})


def _filled(manifest: OperationManifest, look_into: LookInto) -> dict[str, Any]:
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


def _subjects(holds: Holds) -> dict[str, FindingRun]:
    """Each finding a run was started from, by its key, with the newest run,
    or whose run is asked among ``holds``; one another workflow carries on is
    that one's (``_carried``)."""

    runs = {key: work for key, work in FINDING_RUN.filed().items() if key not in _carried()}
    return {key: FindingRun(key, runs.get(key, (None,))[0], holds.get(key)) for key in runs.keys() | holds.keys()}


def _stands(way: FindingRun) -> bool:
    """Whether the finding is open at HQ's last look, or no look followed its
    run yet, so its way may have a step left."""

    look, ended = stored(FIRST_SEEN), way.run.completed_at if way.run is not None else None
    return look is None or ended is None or look.observed_at < ended or way.key in (look.value or {})


def _row_of(finding: Finding) -> str:
    """The key of ``finding`` while anything is filed under it, an ask or a run."""

    return key if (key := finding_key(finding)) in FINDING_RUN.filed_keys() else ""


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
    stands=_stands,
    # Its instances are the findings offering a run, each pressed from its finding's row.
    offering=finding_offers,
    needs=_asks_still,
    # A finding is the row of the runs started from it.
    row_of=_row_of,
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
