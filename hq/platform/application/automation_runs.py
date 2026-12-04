"""Running an automation procedure: the command each procedure of the adopted
catalog is asked through, and the operation it queues for the automation worker.

A run passes HQ's one capability checkpoint like any command, and nothing runs
here. What it binds to, and what its approval is measured against:
docs/Architecture.md, "Running a playbook".
"""

from collections.abc import Callable, Collection, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, make_dataclass, replace
from datetime import timedelta
from functools import partial
from typing import TYPE_CHECKING, Annotated, Any, NamedTuple, NotRequired, TypedDict

from django.core.exceptions import ImproperlyConfigured, ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.text import get_text_list
from pydantic import Field, StrictBool, StrictStr, StringConstraints

from hq.domains.control_plane.names import HOSTNAME_LENGTH, HOSTNAME_PATTERN, normalized_hostname
from hq.platform.application.json_schemas import MESSAGE, Int64
from hq.platform.core.digests import digest
lazy from hq.domains.control_plane.connection_shapes import READ_PROFILE
lazy from hq.domains.control_plane.models import (
    UNENDED,
    ApprovalRequest,
    ManagedResource,
    OperationHost,
    OperationRequest,
)
lazy from hq.domains.control_plane.provider_adapters.automation import OPERATION_KIND
lazy from hq.domains.control_plane.provider_adapters.declarations import MACHINE_KIND
lazy from hq.domains.control_plane.providers import validate_spec
lazy from hq.domains.jobs.models import JobState
lazy from hq.platform.core.attribution import own_operation

from .automation_manifest import OperationManifest, OperationRegistry, sorted_unique
from .command_fields import PREVIEWS, Among, AmongNow, Checked, Describe, ForAgents, Names, NonEmpty, Previews
from .contracts import Effect, pascal
from .integration_specs import CapabilitySpec, command_adapter
from .process_caches import kept
from .quoted import Quoted
from .record_errors import PolicyError, RecordNotFound
from .run_outcome import OUTCOME, Ending, ended_as
from .security import Capability, PolicyDenied, Principal
lazy from . import approvals, automation_adoption, pages
lazy from .absence import Unreadable
lazy from .action_links import command_url
lazy from .approval_subjects import ApprovalSubject, every_call, measured_by, waits_for_a_person
lazy from .automation_sources import ADOPTING, PLAYBOOKS, waiting_changes
lazy from .cadence import ask, automation_standing
lazy from .capabilities import Consented, command_spec, consent
lazy from .capability_policy import Rule, decide
lazy from .controller import release_lapsed
lazy from .finding_flow import FINDING_RUN
lazy from .findings.runs import finding_run
lazy from .json_schemas import json_schema
lazy from .labels import lower_first
lazy from .moments import Span, moment, since_when
lazy from .playbook_about import about, reading_words, run_preview, run_said
lazy from .playbook_reach import reachable, reached, resolved_hosts
lazy from .projection import read_once
lazy from .resource_operations import (
    Prepared,
    RunAsked,
    acting_for,
    asked_fields,
    enqueue,
    operation_asked,
    serialize_operation,
)
lazy from .run_reads import RUNS
lazy from .sequences import Flow
lazy from .ui import agreed, ended
lazy from .work_runs import RUN, WorkRun, run_rows, run_url, seen_as_runs

if TYPE_CHECKING:
    from .pages import PageAction


# One catalog at a time: a process builds its commands from the catalog
# adopted now, and builds them anew once another is.
@kept
def _registry(generation: str) -> OperationRegistry:
    return OperationRegistry(automation_adoption.manifests(generation))


def operation_registry(generation: str | None = None) -> OperationRegistry:
    """Every procedure of the adopted catalog, by id, built once per adoption.

    ``generation`` is the catalog's digest (``automation_adoption.generation``),
    read now when not given.
    """

    return _registry(automation_adoption.generation() if generation is None else generation)


# The variant of a playbook's run command that runs it again as it ran.
AGAIN = "again"
# The word of a run's input that makes it a preview, run in Ansible's check
# mode (the bridge's ``RunInput.check``), written by ``queue_run`` alone.
CHECK = "check"
HERE = "here"
RUN_HERE = "Run playbook"


def capability_name(operation_id: str) -> str:
    """The command a procedure is run through, which a grant or a rule names it by."""

    return f"automation.{operation_id}.run"


def runs_procedure(name: str) -> bool:
    """Whether the command named ``name`` is in the namespace ``capability_name``
    gives the adopted catalog's procedures, the only commands an adoption moves."""

    return name.startswith("automation.") and name.endswith(".run")


def run_title(operation_id: str, titles: Mapping[str, str], *, check: bool = False) -> str:
    """A procedure's run in words, as its command's heading and button and a
    list of work say it: its playbook's title among ``titles``
    (``automation_adoption.playbook_titles``), else Run and its id; a run in
    check mode as a preview of it."""

    title = titles.get(operation_id) or f"{OperationRequest.Action.RUN.label} {operation_id}"
    return f"{PREVIEW.title}: {title}" if check else title


def resource_key(operation_id: str) -> str:
    """The key of a procedure's record: its id in a key's spelling. A dotted
    name's segments hold no hyphen, so no two ids share a key."""

    return f"automation-{operation_id.replace('.', '-')}"


type Hosts = Annotated[
    tuple[
        Annotated[
            StrictStr,
            StringConstraints(strip_whitespace=True, max_length=HOSTNAME_LENGTH, pattern=HOSTNAME_PATTERN),
            Checked(normalized_hostname),
        ],
        ...,
    ],
    NonEmpty(),
    Field(max_length=64),
    Checked(sorted_unique),
    Names("machines"),
    # The label says it on the form, so the sentence is the agent's alone.
    Describe("", api="The machines to run it on, each by its name in HQ."),
]
# What a run's hosts are titled wherever a person reads them, as every page
# names them: on the field's own use, since an alias's title names the alias.
MACHINES = Field(title="Machines")
PREVIEW = Field(title="Preview")
# The longest correlation id a run keeps, and a character of one: printable,
# no spaces, and no comma, which separates the ids Runs is filtered by.
CORRELATION_LONGEST = 200
CORRELATION_CHARACTER = r"[!-+\--~]"
CORRELATION_PATTERN = rf"^{CORRELATION_CHARACTER}*$"
type Correlation = Annotated[
    StrictStr,
    Field(max_length=CORRELATION_LONGEST, pattern=CORRELATION_PATTERN),
    Describe("", api="Your own id to find this run by later, kept with the run."),
    ForAgents(),
]
type StartedFrom = Annotated[
    StrictStr,
    Field(max_length=CORRELATION_LONGEST, pattern=CORRELATION_PATTERN),
    Describe(
        "",
        api="The key of the finding this run is started from, which must offer it; HQ keeps the run as a step "
        "of that finding's way.",
    ),
    ForAgents(),
]
type Reason = Annotated[
    StrictStr, Field(max_length=300), Describe("", api="Why it is run, kept with the operation it queues.")
]

type Preview = Annotated[
    StrictBool,
    Previews(),
    # The label says it on the form, so the sentence is the agent's alone.
    Describe(
        "",
        api="True to run it in Ansible's check mode, which reports what it would change. Only a task its "
        "playbook marks `check_mode: false` acts, with the access a run has.",
    ),
]


@dataclass(frozen=True, kw_only=True)
class RunCommand:
    """What every run takes beside its playbook's own parameters.

    Closed like every command, so a playbook path, an inventory, extra-vars or
    another path sent beside the parameters is refused, and the playbook's
    input type refuses one sent inside them (``automation_manifest._closed``).
    """

    hosts: Annotated[Hosts, MACHINES]
    # Each procedure's own input type, which ``command_type`` declares.
    parameters: Any
    correlation: Correlation = ""
    finding: StartedFrom = ""
    reason: Reason = ""
    # A preview is the run itself in check mode, as AWX's job type and
    # ansible-playbook's ``--check`` are, so it is granted, approved and logged
    # in as the run is (docs/Architecture.md, "Previewing a run").
    check: Annotated[Preview, PREVIEW] = False


def command_type(manifest: OperationManifest) -> type[RunCommand]:
    """The command one procedure is run with: the run's own fields, its
    parameters as its manifest's input type, and the retry key of a change."""

    parameters = manifest.input_type
    takes_none = asks_nothing(manifest)
    # Offered as a person's choices, the machines a run can reach now
    # (``reachable``); ``reached`` refuses any other however it is asked.
    now = AmongNow(partial(reachable, manifest))
    hosts: Any = Annotated[Hosts, now, MACHINES]
    if manifest.hosts or MACHINE_KIND not in manifest.target_kinds:
        # What ``resolved_hosts`` admits, published as the only choices.
        admitted = manifest.hosts if MACHINE_KIND in manifest.target_kinds else ()
        hosts = Annotated[Hosts, Among(admitted), now, MACHINES]
    fields: list[tuple[str, Any, Any]] = [
        ("hosts", hosts, field()),
        (
            "parameters",
            Annotated[parameters, Describe("The playbook's own inputs, as its manifest lists them.")],
            field(default_factory=parameters) if takes_none else field(),
        ),
    ]
    return make_dataclass(
        f"Run{pascal(manifest.id)}",
        fields,
        bases=(RunCommand,),
        frozen=True,
        kw_only=True,
        module=__name__,
    )


def pinned(manifest: OperationManifest) -> dict[str, Any]:
    """The manifest as its record's spec holds it: what a run binds to.

    Every field but the input type, which its schema's digest stands for, so a
    new revision or a changed input moves the spec and with it what a held run
    is measured against, and but its finding rules and readings, which say
    where it is offered and what to read back, and nothing of what a run does.
    """

    return validate_spec(
        OPERATION_KIND,
        {
            **manifest.model_dump(
                mode="json",
                exclude={"id", "input_type", "privilege", "fixes", "investigates", "readings", "previews_head"},
            ),
            "operation": manifest.id,
            "privilege": manifest.privilege or "",
            "input_schema_sha256": digest(json_schema(manifest.input_type)),
        },
    )


def other_profiles(profile: str) -> Q:
    """Every playbook run of another profile than ``profile``: what a worker
    lent ``profile``'s logins alone is never offered, since it holds no
    identity to run it with."""

    return Q(resource__kind=OPERATION_KIND) & ~Q(resource__spec__privilege="" if profile == READ_PROFILE else profile)


def claimant(privilege: str | None) -> str:
    """The profile of the worker that claims a scan or a run of a record
    whose privilege is ``privilege``: the read profile's takes the source's
    scans, which name none, and each profile's worker the runs of its
    playbooks and the tries of the logins they play as."""

    return privilege or READ_PROFILE


def run_profile(operation: OperationRequest) -> str:
    """The profile of the worker that claims ``operation``, a scan or a run."""

    return claimant((operation.resource.spec or {}).get("privilege"))


def _playbook_profile(resource: ManagedResource) -> str:
    """The profile of the logins a playbook's runs go through."""

    return claimant((resource.spec or {}).get("privilege"))


def _bound(manifest: OperationManifest, command: RunCommand) -> dict[str, Any]:
    """What a run of ``command`` binds to: the procedure, its parameters as
    validated, and its hosts as resolved, each one the worker can reach."""

    hosts = resolved_hosts(manifest, command.hosts)
    reached(manifest, hosts)
    return {
        "operation": manifest.id,
        "revision": manifest.revision,
        "parameters": command_adapter(type(command)).dump_python(command, mode="json")["parameters"],
        "hosts": list(hosts),
        "correlation": command.correlation,
    }


def run_subject(manifest: OperationManifest, command: RunCommand, _target: object = None) -> ApprovalSubject:
    """What a held run is about and measured against: the procedure as the
    catalog adopted now pins it, the parameters as validated and the hosts as
    they resolve now. Read from the catalog rather than the procedure's record,
    which a run writes only when it is asked for, so an approval of one
    revision never applies another and a new adoption stales it. A preview's
    approval never runs one that acts, since ``check`` is measured too."""

    bound = _bound(manifest, command)
    return ApprovalSubject(
        OPERATION_KIND,
        resource_key(manifest.id),
        {"spec": pinned(manifest), "parameters": bound["parameters"], "hosts": bound["hosts"], CHECK: command.check},
    )


def run_ends(manifest: OperationManifest, _held: object = None) -> str:
    """What ends a held run of ``manifest`` before a person decides it:
    adopting the scan that waits, where it changes the playbook, which
    stales the run (``run_subject``)."""

    return ADOPTING if manifest.id in waiting_changes() else ""


def adopted_record(manifest: OperationManifest) -> ManagedResource:
    """The procedure's record, locked, as the adopted catalog pins ``manifest``;
    refused where it does not, as after an adoption that moved it. Read, never
    written: adoption writes it (``automation_adoption.derive_records``)."""

    resource = ManagedResource.objects.select_for_update().filter(key=resource_key(manifest.id)).first()
    if resource is None or resource.kind != OPERATION_KIND or resource.spec != pinned(manifest):
        raise PolicyError("The playbook adopted now is not the one approved, so nothing ran.")
    return resource


def _holding(key: str, hosts: list[str], apart: Collection[OperationRequest] = ()) -> OperationRequest | None:
    """A run waiting or working on the procedure ``key`` names, else the oldest
    on any of these hosts, ``apart`` from those given.

    One run per procedure is also the database's rule
    (``one_active_operation_per_resource_action``); one writer per host is
    this, read where no other writer commits before the run it queues.
    """

    active = [run for run in _active() if run not in apart]
    same = next((run for run in active if run.resource is not None and run.resource.key == key), None)
    return same or next((run for run in active if _machines(run) & set(hosts)), None)


def _active() -> tuple[OperationRequest, ...]:
    """Every run waiting or working, oldest first, read once for every press a page weighs."""

    return read_once(
        "automation_runs.active",
        lambda: tuple(
            seen_as_runs(OperationRequest.objects.select_related("resource").prefetch_related("hosts"))
            .filter(
                action=OperationRequest.Action.RUN,
                state__in=UNENDED,
            )
            .order_by("created_at", "pk")
        ),
    )


def _active_rows() -> dict[str, WorkRun]:
    return {row.id: row for row in run_rows(_active())}


def _machines(run: OperationRequest) -> set[str]:
    return {each.host for each in run.hosts.all()}


def _held_by(holder: OperationRequest, key: str, hosts: list[str]) -> dict[str, Any]:
    """What a refusal says of the run in the way: the run, the machines it is
    on, and the asked machines it holds, none when it is this playbook's own
    run, so a page can say which of the two is held (``held_words``)."""

    machines = sorted(_machines(holder))
    own = holder.resource is not None and holder.resource.key == key
    shared = [] if own else sorted(set(machines) & set(hosts))
    return {
        # Every run in the way is read as a row of work at once, however many presses a page weighs.
        "holding": serialize_operation(holder, read_once("automation_runs.rows", _active_rows).get(str(holder.pk))),
        "playbook": str((holder.input or {}).get("operation", "")),
        "machines": machines,
        "shared": shared,
    }


def run_in_way(
    manifest: OperationManifest, hosts: Iterable[str], own: Collection[OperationRequest] = ()
) -> HeldWords | None:
    """Why a run of ``manifest`` on ``hosts`` asked now would be refused for
    another run waiting or working (``_holding``), as a page says it; None when
    none is in its way, so a page offers no press it refuses. A run of the
    work it would carry on (``own``) is never in its own way: that work's
    standing says it."""

    asked, key = list(hosts), resource_key(manifest.id)
    holder = _holding(key, asked, own)
    return held_words(_held_by(holder, key, asked)) if holder is not None else None


@dataclass(frozen=True, slots=True)
class HeldWords:
    """A refused run's reason in a page's words, where the run in its way is
    shown, and the few words a control line links to it by (``waits``)."""

    sentence: str
    href: str
    waits: str = ""
    link: str = "See that run"
    # The button that cancels that run, for a reader who may cancel it now.
    cancel: PageAction | None = None


def held_words(details: object, principal: Principal | None = None) -> HeldWords | None:
    """What a page says of the run a refusal names in ``details`` (``_held_by``):
    which playbook it runs, on which machines, in what state and since when,
    and whether this playbook or a machine is what it holds, with the button
    that cancels it where ``principal`` may. None for a refusal that names no
    run in the way."""

    if not isinstance(details, dict) or not isinstance(details.get("holding"), dict):
        return None
    holding = details["holding"]
    playbook = str(details.get("playbook") or "")
    title = run_title(playbook, automation_adoption.playbook_titles())
    stands = lower_first(str(holding["state_label"]))
    asked_at = moment(holding.get("created_at"))
    since = f"{stands} {since_when(asked_at)}" if asked_at else stands
    machines = [str(host) for host in details.get("machines") or ()]
    shared = [str(host) for host in details.get("shared") or ()]
    if shared:
        busy = f"{get_text_list(shared, 'and')} {agreed(len(shared), 'is', 'are')} busy with a run of “{title}”"
        sentence = f"{ended(f'{busy}, {since}')} A machine takes one run at a time, so ask again once that run ends."
    else:
        held = f"“{title}” already has a run on {get_text_list(machines, 'and')}, {since}"
        sentence = f"{ended(held)} A playbook runs once at a time, so ask again once that run ends."
    return HeldWords(
        sentence, run_url(str(holding["id"])), f"Waits on “{title}”", cancel=_holder_cancel(holding, principal)
    )


def _holder_cancel(holding: dict[str, Any], principal: Principal | None) -> PageAction | None:
    """The button that cancels the run in the way, read as it stands now, for a ``principal`` who may."""

    if principal is None:
        return None
    holder = OperationRequest.objects.select_related("resource").filter(pk=holding.get("id")).first()
    if holder is None or not _offers_cancel(holder.state, str(holder.resource.spec.get("effect", "")), principal):
        return None
    return _cancel_button(str(holder.pk))


def request_run(manifest: OperationManifest, command: RunCommand, *, consented: Consented) -> RunAsked:
    """Queue one run of ``manifest`` for the automation worker.

    A read takes no retry key, so asking twice queues twice, and the
    procedure's one active run refuses the second.
    """

    flow = None
    if command.finding:
        finding_run(capability_name(manifest.id), command.finding, consent(consented).principal)
        flow = FINDING_RUN.flow(command.finding)
    bound = _bound(manifest, command)
    return queue_run(manifest, bound, reason=command.reason, consented=consented, check=command.check, flow=flow)


@transaction.atomic
def queue_run(
    manifest: OperationManifest,
    bound: dict[str, Any],
    *,
    reason: str,
    consented: Consented,
    check: bool = False,
    flow: Flow | None = None,
    once: str = "",
) -> RunAsked:
    """Queue a bound request through the same machine locks and audit trail,
    as a preview where ``check`` says so, a step of ``flow`` where one is
    given and once for ``once`` where that is: the one place a run's input is
    made one, so a run asked any way previews only through this."""

    asked = {**bound, CHECK: True} if check else bound
    operation, queued = _enqueue_run(
        partial(adopted_record, manifest), asked, consent(consented).principal, reason=reason, once=once, flow=flow
    )
    return operation_asked(operation, queued=queued)


def queue_preview(
    manifest: OperationManifest, bound: dict[str, Any], *, principal: Principal, once: str, flow: Flow
) -> None:
    """Queue a preview HQ asks for itself, as ``principal``, once for
    ``once``; none while another run holds its playbook or machines, or no
    worker would take it, which the next ask tries again."""

    try:
        with transaction.atomic():
            _enqueue_run(
                partial(adopted_record, manifest), {**bound, CHECK: True}, principal, reason="", once=once, flow=flow
            )
    except PolicyError:
        return


@transaction.atomic
def queue_follow_up(
    manifest: OperationManifest, bound: dict[str, Any], *, asked: OperationRequest, once: str, flow: Flow
) -> OperationRequest:
    """Queue the run another operation carries as its own next step, as that
    operation's requester and its approver, once for ``once``.

    A record that no longer pins ``manifest`` refuses it, as an adoption
    since the step was approved does.
    """

    acting = acting_for(asked)
    # Its rows are its requester's, under the operation that carried it.
    with own_operation(asked, operation=capability_name(manifest.id), principal=acting):
        operation, _ = _enqueue_run(
            partial(adopted_record, manifest), bound, acting, reason=asked.reason, once=once, flow=flow
        )
    return operation


def _enqueue_run(
    record: Callable[[], ManagedResource],
    bound: dict[str, Any],
    principal: Principal,
    *,
    reason: str,
    once: str = "",
    flow: Flow | None = None,
) -> tuple[OperationRequest, bool]:
    def prepare() -> Prepared:
        resource = record()
        # A run no worker will take would wait for nothing: the finding that
        # says so (``automation_findings``) carries how to set one up.
        untaken = automation_standing(_playbook_profile(resource)).cannot("run")
        if untaken:
            raise PolicyError(untaken)
        if not resource.enabled:
            raise PolicyError("This playbook is switched off in HQ.")
        # A claim whose lease ran out is ended or put back first, by the rule
        # a claim applies too, so a worker that went quiet holds nothing.
        release_lapsed(timezone.now())
        holder = _holding(resource.key, bound["hosts"])
        if holder is not None:
            raise PolicyError(
                "Another run holds this playbook or one of these machines; details.holding is that run. "
                "Ask again once it ends.",
                details=_held_by(holder, resource.key, bound["hosts"]),
            )
        return resource, asked_fields(principal, reason=reason, generation=resource.generation, **bound)

    operation, queued = enqueue(OperationRequest.Action.RUN, prepare, once=once, flow=flow)
    if queued:
        OperationHost.objects.bulk_create(OperationHost(operation=operation, host=host) for host in bound["hosts"])
        # The worker pulls the run over the bridge; the ring only says one
        # waits, and only once it is stored for the claim to find.
        ask(doorbell="automation")
    return operation, queued


CANCEL = "automation.run.cancel"


def run_authority(effect: str) -> Capability:
    """What asking for a run of a procedure of ``effect`` takes, and so what cancelling one does."""

    return Capability.READ if effect == Effect.READ else Capability.MANAGE_INFRASTRUCTURE


@dataclass(frozen=True, slots=True)
class CancelRunCommand:
    """The run to cancel, by its operation id."""

    operation_id: Annotated[
        str,
        Describe(
            "The run to cancel.",
            api="Its `operation.id`, from the answer that queued it, or its held request's `operation` once approved.",
        ),
    ]


def _cancellable(operation_id: str, principal: Principal) -> OperationRequest:
    """The run ``principal`` may cancel, locked, else a refusal.

    A person cancels any run they have the authority to ask for. An agent
    cancels only a run it asked for, and another's reads as no run at all.
    """

    try:
        found = (
            OperationRequest.objects.select_for_update()
            .select_related("resource")
            .filter(pk=operation_id, action=OperationRequest.Action.RUN)
            .first()
        )
    except ValueError, DjangoValidationError:
        found = None
    if found is not None and not approvals.reads_every_hold(principal) and not _asked_it(found, principal):
        found = None
    if found is None:
        raise RecordNotFound("No run you may cancel has that id.")
    principal.require(run_authority(str(found.resource.spec.get("effect", ""))))
    return found


def _asked_it(operation: OperationRequest, principal: Principal) -> bool:
    return (operation.requested_actor, operation.requested_interface, operation.requested_person_key) == (
        principal.actor,
        principal.interface,
        principal.person_key,
    )


@transaction.atomic
def cancel_run(command: CancelRunCommand, *, principal: Principal) -> RunAsked:
    """Cancel a run nothing has claimed, so it holds its playbook and machines no more.

    A claimed run is left to its runner, which ends it or lets its lease run
    out, and a lapsed lease holds nothing (``release_lapsed``).
    """

    # A claim whose lease ran out is put back or ended first, by the rule a claim applies.
    release_lapsed(timezone.now())
    operation = _cancellable(command.operation_id, principal)
    if operation.state == OperationRequest.State.CLAIMED:
        raise PolicyError(
            "HQ's runner started this run, so it runs until it ends or the runner stops reporting.",
            details={"operation": serialize_operation(operation)},
        )
    if operation.state != OperationRequest.State.QUEUED:
        raise PolicyError(
            f"This run already ended: {operation.get_state_display().lower()}.",
            details={"operation": serialize_operation(operation)},
        )
    operation.state = OperationRequest.State.CANCELLED
    operation.completed_at = timezone.now()
    operation.result = {OUTCOME: ended_as(Ending.CANCELLED)}
    operation.save(update_fields=("state", "completed_at", "result", "updated_at"))
    return operation_asked(operation, queued=False)


def may_run(manifest: OperationManifest, principal: Principal) -> None:
    """Refuse a principal the playbook's own run command would refuse: its
    authority, and an agent's rule that keeps it off that command."""

    spec = command_spec(capability_name(manifest.id))
    spec.authorize(principal)
    if decide(spec, principal, None, None).rule == Rule.DENY:
        raise PolicyDenied(f"{spec.name} is refused for {principal.actor}, so this is too.")


APPLY = "automation.run.apply"


@dataclass(frozen=True, slots=True)
class ApplyPreviewCommand:
    """The preview to apply, by its run's id."""

    operation_id: Annotated[
        str, Describe("The preview to apply.", api="Its `operation.id`; only one that passed is applied.")
    ]


def _passed_preview(operation_id: str) -> OperationRequest:
    with suppress(ValueError, DjangoValidationError):
        found = OperationRequest.objects.filter(pk=operation_id, action=OperationRequest.Action.RUN).first()
        if found is not None and (found.input or {}).get(CHECK) is True:
            if found.state != OperationRequest.State.SUCCEEDED:
                raise PolicyError("Only a preview that passed is applied.")
            return found
    raise RecordNotFound("No preview has that id.")


@transaction.atomic
def apply_preview(command: ApplyPreviewCommand, *, consented: Consented) -> RunAsked:
    """Queue the run a passed preview showed: its playbook as adopted then,
    on the same machines with the same inputs, acting, filed where the
    preview was, once for the preview, as AWX runs a check job's template."""

    preview = _passed_preview(command.operation_id)
    asked = preview.input or {}
    manifest = operation_registry().get(str(asked.get("operation", "")))
    if manifest is None or manifest.revision != asked.get("revision"):
        raise PolicyError("The playbook adopted now is not the one previewed, so nothing ran. Preview it again.")
    may_run(manifest, consent(consented).principal)
    reached(manifest, tuple(asked["hosts"]))
    bound = {
        name: asked[name] for name in ("operation", "revision", "parameters", "hosts", "correlation") if name in asked
    }
    filed = list(preview.flows.values_list("sequence", "key"))
    flow = Flow(filed[0][0], tuple(key for name, key in filed if name == filed[0][0])) if filed else None
    return queue_run(manifest, bound, reason=preview.reason, consented=consented, flow=flow, once=f"apply:{preview.pk}")


def apply_action(run: Mapping[str, Any]) -> PageAction | None:
    """The press on a run's page that applies it, a passed preview of a
    playbook that changes; None for any other run."""

    if not (run["check"] and run["state"] == JobState.SUCCEEDED and Effect(run["effect"]).changes):
        return None
    return pages.PageAction.post(APPLY, sends={"operation_id": str(run["id"])}, primary=True)


def _apply_spec() -> CapabilitySpec:
    return CapabilitySpec(
        APPLY,
        "Apply what a preview showed: run its playbook again, acting, on the same machines with the same inputs.",
        Effect.INFRASTRUCTURE_CHANGE,
        Capability.MANAGE_INFRASTRUCTURE,
        ApplyPreviewCommand,
        waits_for_a_person(every_call)(apply_preview),
        execution_notes=(
            "Refuse a run that is no preview, or one that did not pass.",
            "Refuse once the playbook adopted is not the one previewed, or you may not run it.",
            "Queue one run of it as you, once for the preview, a step of whatever the preview was a step of.",
            WAITS_FOR_APPROVAL,
        ),
        label="Apply preview",
        verb="Apply",
        wants="apply a playbook's preview",
        reached_from="jobs:list",
        home=PLAYBOOKS,
    )


def _offers_cancel(state: str, effect: str, principal: Principal) -> bool:
    """Whether a page offers ``principal`` the button that cancels a run in
    ``state`` of a playbook of ``effect``: one nothing has claimed, for a
    person who may ask for it themselves."""

    return (
        state == OperationRequest.State.QUEUED
        and approvals.reads_every_hold(principal)
        and principal.permits(Capability.READ, run_authority(effect))
    )


def _cancel_button(operation_id: str) -> PageAction | None:
    """The press that posts the run's id to its cancel command's own form."""

    return pages.PageAction.post(CANCEL, sends={"operation_id": operation_id})


def cancel_action(operation_id: str, playbook: str, state: str, effect: str, principal: Principal) -> PageAction | None:
    """The button that cancels the run of ``playbook`` ``operation_id`` names,
    posting its id, or None; a scan runs no playbook, and is never cancelled."""

    if not playbook or not _offers_cancel(state, effect, principal):
        return None
    return _cancel_button(operation_id)


def run_here_url(operation_id: str, hosts: tuple[str, ...], *, finding: str = "") -> str:
    """The Run page of the playbook ``operation_id`` with ``hosts`` chosen."""

    return command_url(capability_name(operation_id), hosts=hosts, finding=finding)


class PlaybookHere(NamedTuple):
    """A playbook that may run on one machine: its title, its command, its
    Run page with the machine chosen, and the run in the way of one asked now."""

    title: str
    capability: str
    url: str
    in_way: HeldWords | None


def playbooks_on(machine: str, principal: Principal) -> tuple[PlaybookHere, ...]:
    """Each adopted playbook that can run on the machine ``machine`` now and
    that ``principal`` may run, A to Z."""

    titles = automation_adoption.playbook_titles()
    found = (
        PlaybookHere(
            run_title(manifest.id, titles),
            capability_name(manifest.id),
            run_here_url(manifest.id, (machine,)),
            run_in_way(manifest, (machine,)),
        )
        for manifest in operation_registry().values()
        if machine in reachable(manifest) and principal.permits(run_authority(manifest.effect))
    )
    return tuple(sorted(found, key=lambda each: each.title.casefold()))


def asks_nothing(manifest: OperationManifest) -> bool:
    """Whether a run of ``manifest`` can be asked with no input of its own."""

    return not any(each.is_required() for each in manifest.input_type.model_fields.values())


def reads_what_is_named(manifest: OperationManifest, named: Iterable[str]) -> bool:
    """Whether a run of ``manifest`` given the inputs ``named`` reads what
    they name: an input left to its default has the playbook read what it
    picks (the newest pull, not the one asked about), while one it requires
    is the reader's to fill."""

    given = set(named)
    return all(name in given for name, each in manifest.input_type.model_fields.items() if not each.is_required())


def playbooks_for(rule: str, machine: str) -> Iterable[OperationManifest]:
    """Adopted playbooks for the finding's rule that can run on the machine now."""

    return (
        manifest
        for manifest in operation_registry().values()
        if (rule in manifest.fixes or rule in manifest.investigates) and machine in reachable(manifest)
    )


def listed_with_actions(runs: Iterable[WorkRun], principal: Principal) -> list[WorkRun]:
    """``runs`` each with what ``principal`` may do to it where it is listed."""

    return [
        replace(run, actions=(action,))
        if run.source == RUN and (action := cancel_action(run.id, run.procedure, run.state, run.effect, principal))
        else run
        for run in runs
    ]


# What a manifest's ``retry`` lets a run that stopped without a known
# outcome do, in every page's words.
RETRY_WORDS = {
    "never": "Never",
    "observe_first": "Only once the machines are looked at",
    "safe": "Safe to run again",
}


def stated_words(statements: tuple[str, ...]) -> Quoted:
    """An author's statements as one text, each a sentence: still theirs."""

    return Quoted(" ".join(ended(statement) for statement in statements))


def timeout_words(timeout_seconds: object) -> str:
    """How long a run of a playbook has, in every page's words: "10 minutes"."""

    try:
        return Span(timedelta(seconds=float(str(timeout_seconds))))
    except ValueError:
        return Unreadable("not a length of time").words


def access_words(privilege: str | None) -> str:
    """What a run may do on a machine beyond its login, in every page's words:
    sudo as the profile ``privilege`` names, or none."""

    return f"sudo ({privilege})" if privilege else "No sudo"


def _reviewed_notes(manifest: OperationManifest) -> tuple[str, ...]:
    """What the adopted catalog says of a run: what it may do on a machine,
    how long it has, what it checks before it works, how it shows it worked,
    how a failed one is recovered and whether it is run again, for an agent
    to read before it asks, as a person reads them on the command's page."""

    said = (
        ("Before it works, the playbook checks:", manifest.preconditions),
        ("It shows it worked when:", manifest.verification),
        ("If it fails:", manifest.recovery),
    )
    return (
        ended(f"Access: {access_words(manifest.privilege)}"),
        ended(f"Timeout: {timeout_words(manifest.timeout_seconds)}"),
        *(f"{lead} {stated_words(statements)}" for lead, statements in said if statements),
        ended(f"Retry: {RETRY_WORDS[manifest.retry]}"),
    )


WAITS_FOR_APPROVAL = "When an agent asks, the run waits for an operator's approval."
PREVIEW_NOTE = (
    "With `check` true it is a preview, Ansible's check mode: granted, approved and logged in as a run that acts, "
    "where only a task its playbook marks `check_mode: false` acts."
)


def _reading_notes(manifest: OperationManifest) -> tuple[str, ...]:
    """Which reading a run of ``manifest`` states, for an agent to read back once it ends."""

    return tuple(
        f"It states the reading `{kind}` ({reading_words(kind)}), in its run's `stated` on `{RUNS}`."
        for kind in manifest.readings
    )


def _capability(manifest: OperationManifest, titles: Mapping[str, str]) -> CapabilitySpec:
    name = capability_name(manifest.id)
    longest = ApprovalRequest._meta.get_field("capability").max_length
    if longest is not None and len(name) > longest:
        raise ImproperlyConfigured(
            f"Operation {manifest.id!r} has an id too long to be run: {name!r} is over {longest} characters."
        )

    run = measured_by(
        partial(run_subject, manifest),
        shown=partial(run_preview, manifest),
        said=partial(run_said, manifest),
        ends=partial(run_ends, manifest),
    )(partial(request_run, manifest))
    # A read is keyed afresh at each ask (``request_run``), so asking again finds the first run in the way.
    asked_again = (
        "A read takes no `idempotency_key`. Asked again after `call_timed_out`, it is refused while the first "
        "run waits or works, and `details.holding` is that run."
    )
    if manifest.effect.changes:
        # A procedure that changes a machine is a person's to approve each time
        # an agent asks; a person's own click is their consent.
        run = waits_for_a_person(every_call)(run)
    return CapabilitySpec(
        name,
        # Its label and execution notes say what it does.
        "",
        manifest.effect,
        run_authority(manifest.effect),
        command_type(manifest),
        run,
        execution_notes=(
            "Find each machine named, and refuse one the playbook is not written for.",
            "Refuse while another run waits or works on this playbook or on one of those machines.",
            "Queue it once, and HQ runs it with Ansible outside this request.",
            # What ``waits_for_a_person`` above holds, for an agent to read before it asks.
            *((WAITS_FOR_APPROVAL,) if manifest.effect.changes else (asked_again,)),
            f"Read how it went from `{RUNS}`, by the `operation.id` this answers.",
            *_reading_notes(manifest),
            PREVIEW_NOTE,
            *_reviewed_notes(manifest),
        ),
        label=run_title(manifest.id, titles),
        verb=OperationRequest.Action.RUN.label,
        variants=(
            # On a run's page once it has ended: the same playbook on the same machines.
            (AGAIN, f"{OperationRequest.Action.RUN.label} again"),
            # A machine's page, which offers each playbook that runs there by this one name.
            (HERE, RUN_HERE),
            # The form's button while its Preview is ticked.
            (PREVIEWS, str(PREVIEW.title)),
        ),
        # A run belongs to Playbooks, where its playbook is listed.
        home=PLAYBOOKS,
        about=partial(about, manifest),
    )


def _cancel_spec() -> CapabilitySpec:
    return CapabilitySpec(
        CANCEL,
        "Cancel a playbook's run that has not started, so it holds its playbook and machines no more. "
        "Send the run's `operation.id`. An agent may cancel only a run it asked for.",
        Effect.REMOTE_WRITE,
        # Held to the run's own authority by the handler, which reads the run.
        Capability.READ,
        CancelRunCommand,
        cancel_run,
        execution_notes=(
            "Find the run, and refuse one you may not ask for, or another agent's.",
            "Refuse a run HQ's runner has started: it runs until it ends or the runner stops reporting.",
            "Mark it cancelled, so nothing runs, and the next run of its playbook or machines can be asked.",
        ),
        label="Cancel run",
        # Read on a held cancel's card, after "example-agent wants to".
        wants="call off playbook work before HQ's runner starts it",
        reached_from="jobs:list",
        home=PLAYBOOKS,
    )


def capability_specs(generation: str | None = None) -> tuple[CapabilitySpec, ...]:
    """Cancelling a run, applying a preview, and the command each procedure of the adopted catalog is run through."""

    digest = automation_adoption.generation() if generation is None else generation
    titles = automation_adoption.playbook_titles(digest)
    return (
        _cancel_spec(),
        _apply_spec(),
        *(_capability(manifest, titles) for manifest in operation_registry(digest).values()),
    )


@MESSAGE
class RunInput(TypedDict):
    """What a claimed run binds to, as it was asked for and approved."""

    generation: Int64
    """The procedure record's generation the run was asked of, which its report names."""
    operation: str
    """The manifest's id."""
    revision: Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
    """The reviewed commit the run was asked of."""
    parameters: dict[str, Any]
    """The run's parameters, as the manifest's input type validated them."""
    hosts: list[str]
    """The machines it runs on, as HQ resolved them."""
    correlation: str
    """The asker's own id for finding it later; empty for none."""
    approved_by: NotRequired[str]
    """The person who approved a held run; absent for one nobody held."""
    check: NotRequired[bool]
    """Whether the run is a preview, run in Ansible's check mode; absent for a run that acts."""
