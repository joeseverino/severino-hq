"""Running an automation procedure: the command each procedure of the adopted
catalog is asked through, and the operation it queues for the automation worker.

A run passes HQ's one capability checkpoint like any command, and nothing runs
here. What it binds to, and what its approval is measured against:
docs/Architecture.md, "Running a playbook".
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, make_dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Annotated, Any, Final, NamedTuple, NotRequired, TypedDict

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.db.models import Q
from pydantic import Field, StrictBool, StrictStr, StringConstraints

from hq.domains.control_plane.names import HOSTNAME_LENGTH, HOSTNAME_PATTERN, normalized_hostname
from hq.platform.application.json_schemas import MESSAGE, Int64
from hq.platform.core.digests import digest
lazy from hq.domains.control_plane.connection_shapes import READ_PROFILE
lazy from hq.domains.control_plane.models import (
    ApprovalRequest,
    OperationHost,
    OperationRequest,
)
lazy from hq.domains.control_plane.provider_adapters.automation import OPERATION_KIND
lazy from hq.domains.control_plane.provider_adapters.declarations import MACHINE_KIND
lazy from hq.domains.control_plane.providers import validate_spec
lazy from hq.domains.jobs.models import JobState
lazy from hq.platform.core.attribution import own_operation

from .automation_manifest import sorted_unique
from .command_fields import (
    PREVIEWS,
    Among,
    AmongNow,
    Checked,
    Describe,
    ForAgents,
    Names,
    NonEmpty,
    Previews,
    RequiredText,
)
from .command_target import Addressed
from .contracts import Effect, pascal
from .integration_specs import CapabilitySpec, command_adapter
from .record_errors import HostRefusal, RecordConflict, Refused
from .security import Capability, Principal
lazy from . import automation_adoption, head_moves, pages
lazy from .action_links import Press
lazy from .app_release_runs import carries, release_of, releases_apps
lazy from .approval_subjects import Change, every_call
lazy from .approvals import turn_down
lazy from .automation_adoption import Adoption, adopting, may_adopt, operation_registry
lazy from .automation_heads import commits_applied, head_flow, previewing
lazy from .automation_manifest import REVISION_INPUT as REVISION
lazy from .automation_procedures import AdoptedProcedure
lazy from .automation_sources import ADOPTING, PLAYBOOKS, waiting_changes
lazy from .automation_verdict import (
    APPLICABLE,
    REJECTABLE,
    adopted_record,
    asked_on,
    changes_its_machines,
    preview_of,
    runnable,
    startable,
    told,
)
lazy from .cadence import ask
lazy from .capabilities import Consented, command_spec, consent
lazy from .capability_policy import permit
lazy from .command_routes import command_url
lazy from .connections.reach import read_through
lazy from .head_rejection import rejection
lazy from .host_recap import InSync, parts
lazy from .instances import flow_of, one_flow
lazy from .json_schemas import json_schema
lazy from .labels import say
lazy from .playbook_about import about, in_line, reading_words, run_preview, run_said, terms
lazy from .playbook_reach import delegated_hosts, reachable, resolved_hosts
lazy from .resource_operations import (
    Prepared,
    RunAsked,
    acting_for,
    asked_fields,
    enqueue,
    operation_asked,
)
lazy from .run_evidence import CHECK
lazy from .run_reads import RUNS
lazy from .security import consenter, held_now
lazy from .sequence_steps import Flow
lazy from .sequences import with_setup
lazy from .tone import Phrase
lazy from .ui import ended

if TYPE_CHECKING:
    from .pages import PageAction


# The variant of a playbook's run command that runs it again as it ran.
AGAIN = "again"
# The preview an apply was asked from, by its run's id, in what the apply is measured against.
PREVIEWED = "preview"
HERE = "here"
RUN_HERE = "Run playbook"
RUN_START, RUN_END = "automation.", ".run"


def manifest_of(named: Mapping[str, Any] | None) -> AdoptedProcedure | None:
    """The adopted playbook a run's input or a record's spec names by its
    ``operation``; None where none adopted is named."""

    return operation_registry().get(str((named or {}).get("operation", "")))


def playbook_named(capability: str) -> AdoptedProcedure | None:
    """The adopted playbook a run of ``capability`` runs, None for none."""

    return next((each for each in operation_registry().values() if capability_name(each.id) == capability), None)


def capability_name(operation_id: str) -> str:
    """The command a procedure is run through, which a grant or a rule names it by."""

    return f"{RUN_START}{operation_id}{RUN_END}"


def runs_procedure(name: str) -> bool:
    """Whether the command named ``name`` runs a procedure (``capability_name``), the only names an adoption moves."""

    return name.startswith(RUN_START) and name.endswith(RUN_END)


# What the title of a preview ends with, so a list of runs tells it from a run.
PREVIEWED_MARK = " (preview)"


def playing(title: str, run: OperationRequest) -> str:
    """``title``, ``run``'s, with what alone it played, once it says that
    (``host_recap.parts``), so a run of one part never reads as one of the whole setup."""

    found = parts(run)
    said = title.removesuffix(PREVIEWED_MARK)
    if not found or said.endswith(f": {found}"):
        return title
    return f"{said}: {found}{title.removeprefix(said)}"


def run_title(operation_id: str, titles: Mapping[str, str], *, check: bool = False) -> str:
    """A procedure's run in words, as its command's heading and button and a
    list of work say it: its playbook's title among ``titles``
    (``automation_adoption.playbook_titles``), else Run and its id; a run in
    check mode as a preview of it."""

    title = titles.get(operation_id) or f"{OperationRequest.Action.RUN.label} {operation_id}"
    return f"{title}{PREVIEWED_MARK}" if check else title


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
    Describe(api="The machines to run it on, each by its name in HQ."),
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
    Describe(api="Your own id to find this run by later, kept with the run."),
    ForAgents(),
]
type Reason = Annotated[
    StrictStr, Field(max_length=300), Describe(api="Why it is run, kept with the operation it queues.")
]

type Preview = Annotated[
    StrictBool,
    Previews(),
    # The label says it on the form, so the sentence is the agent's alone.
    Describe(
        api="True to run it in Ansible's check mode, which reports what it would change. Only a task its "
        "playbook marks `check_mode: false` acts, with the access a run has.",
    ),
]


@dataclass(frozen=True, kw_only=True)
class RunCommand:
    """What every run takes beside its playbook's own parameters.

    Closed like every command, so a playbook path, an inventory, extra-vars or
    another path sent beside the parameters is refused, and the playbook's
    input type refuses one sent inside them (``automation_inputs``).
    """

    hosts: Annotated[Hosts, MACHINES]
    # Each procedure's own input type, which ``command_type`` declares.
    parameters: Any
    correlation: Correlation = ""
    reason: Reason = ""
    # A preview is the run itself in check mode, as AWX's job type and
    # ansible-playbook's ``--check`` are, so it is granted, approved and logged
    # in as the run is (docs/Architecture.md, "Previewing a run").
    check: Annotated[Preview, PREVIEW] = False


def command_type(manifest: AdoptedProcedure) -> type[RunCommand]:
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


def pinned(manifest: AdoptedProcedure) -> dict[str, Any]:
    """The playbook as its record's spec holds it: what a run binds to.

    Its inputs' schema stands as its digest, so a new revision or a changed
    input moves the spec and with it what a held run is measured against.
    Left out are its title and files, which its revision pins, and its finding
    rules and readings, which say where it is offered and what to read back.
    """

    return validate_spec(
        OPERATION_KIND,
        {
            **manifest.model_dump(
                mode="json",
                exclude={
                    "id",
                    "title",
                    "inputs",
                    "files",
                    "shared",
                    "privilege",
                    "fixes",
                    "investigates",
                    "readings",
                    "previews_head",
                    "paths",
                },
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

    spec = operation.resource.spec if operation.resource is not None else {}
    return claimant((spec or {}).get("privilege"))


# What a run binds to (``_bound``).
_BOUND: Final = ("operation", "revision", "parameters", "hosts", "correlation")


def _bound(manifest: AdoptedProcedure, command: RunCommand, hosts: tuple[str, ...]) -> dict[str, Any]:
    """What a run of ``command`` binds to: the procedure, its parameters as
    validated, and its ``hosts`` as resolved."""

    kind: type = type(command)
    return {
        "operation": manifest.id,
        "revision": manifest.revision,
        "parameters": command_adapter(kind).dump_python(command, mode="json")["parameters"],
        "hosts": list(hosts),
        "correlation": command.correlation,
    }


def running(
    manifest: AdoptedProcedure,
    command: RunCommand | None,
    hosts: tuple[str, ...],
    adoption: Adoption | None = None,
) -> Change | None:
    """What a run is about and measured against: the procedure as the catalog
    adopted now pins it, the parameters as validated and the hosts as they
    resolve now, refused where it could not run (``runnable``). Read
    from the catalog, so an approval of one revision never applies another
    and a new adoption stales it. A preview's approval never runs one that
    acts, since ``check`` is measured too. ``adoption`` is what approving it adopts beside."""

    if hosts:
        runnable(manifest, hosts)
    else:
        startable(manifest)
    if command is None:
        return None
    read = {
        "spec": pinned(manifest),
        **_bound(manifest, command, resolved_hosts(manifest, command.hosts)),
        CHECK: command.check,
    }
    # A preview applies nothing.
    if releases_apps(manifest) and not command.check:
        read["commits"] = carries(read["hosts"], read["parameters"][REVISION])
    elif manifest.previews_head and not command.check:
        read["commits"] = commits_applied(manifest, read["parameters"][REVISION], read["hosts"])
        read["release"] = release_of(manifest, read["parameters"][REVISION], adoption)
        if adoption is not None:
            read["adopts"] = adoption.bound
    flow = None if command.check else head_flow(manifest, read)
    return Change(kind=OPERATION_KIND, key=resource_key(manifest.id), read=read, again=True, flow=flow)


def _applied(command: ApplyPreviewCommand | None, preview: OperationRequest) -> Change | Refused | None:
    """The run that applies ``preview``, as asked by its own command
    (``running``), the preview its card shows, and what of HQ's own playbooks
    its head changes, which approving it adopts, and the Caddy files it lets
    through; why not, once it was rejected."""

    if (found := rejection(preview)) is not None:
        return Refused(ended(f"This preview was rejected: {found.why}"))

    asked = preview.input or {}
    manifest, hosts = operation_registry()[str(asked["operation"])], tuple(asked["hosts"])
    if command is None:
        return running(manifest, None, hosts)
    parameters = manifest.input_type.model_validate(asked["parameters"])
    run = command_type(manifest)(hosts=hosts, parameters=parameters, correlation=asked.get("correlation", ""))
    change = running(manifest, run, hosts, adopting(str(asked["parameters"].get(REVISION, ""))))
    if change is None:
        return None
    waits = with_setup().waits(preview)
    if command.caddyfiles != (named := _blobs(waits)):
        raise RecordConflict(
            "Changed Caddy files wait to be approved with this. Read them, then send their names in `caddyfiles`."
            if named
            else "No Caddy files wait for this now. Read the preview again.",
            details={"caddyfiles": waits},
        )
    read = {**change.read, PREVIEWED: str(preview.pk), **({"caddyfiles": waits} if waits else {})}
    return replace(change, read=read, flow=head_flow(manifest, read))


def _blobs(waits: Iterable[str]) -> str:
    return " ".join(sorted({each.partition(" ")[2] for each in waits}))


def applies_all(preview: OperationRequest) -> Press:
    """The press that applies ``preview``, naming the Caddy files its pages show."""

    named, waits = {"operation_id": str(preview.pk)}, _blobs(with_setup().waits(preview))
    return Press(APPLY, named, sends={**named, **({"caddyfiles": waits} if waits else {})})


def run_ends(held: ApprovalRequest) -> str:
    """What ends a held run before a person decides it: adopting the scan
    that waits, where it changes its playbook or the one that releases apps
    after it, which stales the run (``running``). One that adopts that scan
    itself ends nothing it does not do."""

    if held.baseline.get("adopts"):
        return ""
    runs = (held.baseline.get("operation"), (held.baseline.get("release") or {}).get("operation"))
    return ADOPTING if any(each in waiting_changes() for each in runs) else ""


def request_run(manifest: AdoptedProcedure, command: RunCommand, *, consented: Consented, change: Change) -> RunAsked:
    """Queue one run of ``manifest`` for the automation worker. A read takes
    no retry key: asked again while it waits, it is answered with that run."""

    bound = {name: change.read[name] for name in _BOUND}
    return queue_run(manifest, bound, reason=command.reason, consented=consented, check=command.check, flow=change.flow)


@transaction.atomic
def queue_run(
    manifest: AdoptedProcedure,
    bound: dict[str, Any],
    *,
    reason: str,
    consented: Consented,
    check: bool = False,
    flow: Flow | None = None,
    once: str = "",
) -> RunAsked:
    """Queue a bound request through the same machine locks and audit trail,
    as a preview where ``check`` says so, a step of ``flow`` and
    once for ``once`` where that is: the one place a run's input is made
    one, so a run asked any way previews only through this. A ``flow`` that
    hands a release or an adoption on is asked only by one who may do that too."""

    asked = {**bound, CHECK: True} if check else bound
    given, filed = consent(consented), one_flow(flow, consent(consented).filed)
    hands = filed.hands if filed is not None else {}
    # One the adoption beside it brings is first adopted there, and asks then (``still_approved``).
    if (releases := operation_registry().get(str(hands.get("operation")))) is not None:
        may_run(releases, given.principal)
    if "digest" in hands:
        may_adopt(given.principal)
    if "caddyfiles" in hands:
        permit(command_spec(with_setup().approved_by), given.principal)
    operation, queued = _enqueue_run(manifest, asked, given.principal, reason=reason, once=once, flow=filed)
    return operation_asked(operation, queued=queued)


def queue_own(
    manifest: AdoptedProcedure, bound: dict[str, Any], *, principal: Principal, once: str, flow: Flow | None = None
) -> str:
    """Queue a run HQ asks for itself, as ``principal``, once for ``once``, a
    step of ``flow``. Why none was, as a page says it, such as that no worker
    would take it; "" once it is queued."""

    try:
        with transaction.atomic():
            _enqueue_run(manifest, bound, principal, reason="", once=once, flow=flow)
    except HostRefusal as refused:
        return str(refused)
    return ""


def queue_read(
    manifest: AdoptedProcedure,
    *,
    principal: Principal,
    once: str,
    hosts: tuple[str, ...] = (),
    flow: Flow | None = None,
) -> str:
    """``queue_own`` of a run of the read ``manifest``, which takes no input
    of its own, on ``hosts``, else every machine it reaches now; why none was, else ""."""

    hosts = hosts or reachable(manifest)
    if not hosts:
        title = Phrase(run_title(manifest.id, automation_adoption.playbook_titles()))
        return say(t"No machine available for “{title}”.")
    bound = _bound(manifest, command_type(manifest)(hosts=hosts, parameters=manifest.input_type()), hosts)
    return queue_own(manifest, bound, principal=principal, once=once, flow=flow)


# HQ's own work that runs each playbook stating a reading only a run takes
# (``ObservationSpec.read_by`` "run"), on that reading's clock.
READS = "automation.reads"


def readers(kind: str) -> tuple[AdoptedProcedure, ...]:
    """The adopted playbooks HQ runs itself to take ``kind``, by id (``reads``)."""

    return tuple(manifest for _id, manifest in sorted(operation_registry().items()) if reads(manifest, kind))


def reads(manifest: AdoptedProcedure, kind: str) -> bool:
    """Whether HQ runs ``manifest`` itself to take ``kind``: a read whose
    sidecar names the reading among those it states and that asks for no
    input, so HQ's run is the one anybody could ask for."""

    return kind in manifest.readings and manifest.effect == Effect.READ and asks_nothing(manifest)


@transaction.atomic
def queue_follow_up(
    manifest: AdoptedProcedure,
    bound: dict[str, Any],
    *,
    asked: OperationRequest,
    once: str,
    flow: Flow | None = None,
) -> OperationRequest:
    """Queue the run another operation carries as its own next step, as that
    operation's requester and its approver, once for ``once``, a step of the
    workflow that operation is (``flow_of``), or of ``flow``, where it goes on in another's.

    A record that no longer pins ``manifest`` refuses it, as an adoption
    since the step was approved does.
    """

    acting = acting_for(asked)
    # Its rows are its requester's, under the operation that carried it.
    with own_operation(asked, operation=capability_name(manifest.id), principal=acting):
        operation, _ = _enqueue_run(
            manifest, bound, acting, reason=asked.reason, once=once, flow=flow or flow_of(asked)
        )
    return operation


def _enqueue_run(
    manifest: AdoptedProcedure,
    bound: dict[str, Any],
    principal: Principal,
    *,
    reason: str,
    once: str = "",
    flow: Flow | None = None,
) -> tuple[OperationRequest, bool]:
    def prepare() -> Prepared:
        resource = adopted_record(manifest)
        runnable(manifest, bound["hosts"])
        if manifest.previews_head:
            head_moves.vouch(manifest, str(bound["parameters"][REVISION]), principal)
        return resource, asked_fields(principal, reason=reason, generation=resource.generation, **bound)

    filed = one_flow(flow, head_flow(manifest, bound))
    leaves = previewing(filed) if CHECK in bound else None
    operation, queued = enqueue(OperationRequest.Action.RUN, prepare, once=once, flow=filed)
    if queued:
        delegated = delegated_hosts(manifest, bound["hosts"])
        OperationHost.objects.bulk_create(
            OperationHost(operation=operation, host=host, delegated=host in delegated)
            for host in (*bound["hosts"], *delegated)
        )
        # The worker pulls the run over the bridge; the ring only says one
        # waits, and only once it is stored for the claim to find.
        ask(doorbell="automation")
        if leaves is not None:
            leaves()
    return operation, queued


def read_moved(run: OperationRequest) -> None:
    """Ask once, as ``run`` ends however it ended, for all HQ reads through
    the machines it ran on, those it delegated to included, where its
    playbook changes something and it was no preview. A read starts no such
    run, so an ask made here never leads to another."""

    changed = OperationRequest.objects.filter(changes_its_machines(), action=OperationRequest.Action.RUN, pk=run.pk)
    if hosts := list(OperationHost.objects.filter(operation__in=changed).values_list("host", flat=True)):
        refs, kinds = read_through(hosts)
        if refs or kinds:
            ask(reads=kinds, connections=refs)


def run_authority(effect: str) -> Capability:
    """What asking for a run of a procedure of ``effect`` takes, and so what cancelling one does."""

    return Capability.READ if effect == Effect.READ else Capability.MANAGE_INFRASTRUCTURE


def may_run(manifest: AdoptedProcedure, principal: Principal) -> None:
    """Refuse a principal the playbook's own run command would refuse: its
    authority, and an agent's rule that keeps it off that command."""

    permit(command_spec(capability_name(manifest.id)), principal)


APPLY = "automation.run.apply"


@dataclass(frozen=True, slots=True)
class ApplyPreviewCommand:
    """The preview to apply, by its run's id."""

    operation_id: Annotated[
        str, Describe(api="The preview to apply. Its `operation.id`; only one that passed is applied.")
    ]
    caddyfiles: Annotated[
        str,
        Field(pattern=r"^([0-9a-f]{40}( [0-9a-f]{40})*)?$", title="Caddy files"),
        Describe(
            api="Each server's changed Caddy files you read that wait for this, by the name in its publish's "
            "`status.waits_for`, sorted, with a space between two. Leave it out where none waits. Any other is refused, naming those that wait."
        ),
    ] = ""


@transaction.atomic
def apply_preview(_command: ApplyPreviewCommand, *, consented: Consented, change: Change) -> RunAsked:
    """Queue the run a passed preview showed: its playbook as adopted then,
    on the same machines with the same inputs, acting, filed where the
    preview was, once for the preview, as AWX runs a check job's template,
    and once more each time that ended without applying it (``spent``)."""

    preview = OperationRequest.objects.get(pk=change.read[PREVIEWED])
    manifest = operation_registry()[str(change.read["operation"])]
    may_run(manifest, consent(consented).principal)
    bound, once = {name: change.read[name] for name in _BOUND}, applying(preview)
    # A repeat of a press is answered with its run; one made after that run was spent queues another.
    for run in OperationRequest.objects.select_for_update().filter(idempotency_key=once):
        if spent(run):
            run.idempotency_key = f"{once}:{run.pk}"
            run.save(update_fields=("idempotency_key",))
    return queue_run(manifest, bound, reason=preview.reason, consented=consented, flow=change.flow, once=once)


def may_follow(manifest: AdoptedProcedure, asked: OperationRequest) -> None:
    """Refuse a run of ``manifest`` as the step after ``asked`` where whoever
    pressed or approved that may no longer run the playbook."""

    may_run(manifest, held_now(consenter(acting_for(asked))))


def apply_for(preview: OperationRequest, asked: OperationRequest) -> OperationRequest:
    """Queue the apply of ``preview``, which waits for no one, as the
    step after ``asked``, where the preview was filed and once for it (``may_follow``)."""

    manifest = operation_registry()[str((preview.input or {})["operation"])]
    may_follow(manifest, asked)
    bound = {name: value for name, value in (preview.input or {}).items() if name in _BOUND}
    return queue_follow_up(manifest, bound, asked=asked, once=applying(preview), flow=flow_of(preview))


# The runs that ended while they waited: cancelled, or refused as their turn came.
NEVER_STARTED = Q(completed_at__isnull=False, claimed_at=None)


def spent(run: OperationRequest) -> bool:
    """Whether ``run`` ended without doing what it was asked, so what it was to apply waits to be applied again."""

    return run.completed_at is not None and run.state != OperationRequest.State.SUCCEEDED


def applying(preview: OperationRequest) -> str:
    """What the apply of ``preview`` is queued once for, which ties it to that preview."""

    return f"apply:{preview.pk}"


REJECT = "automation.run.reject"


@dataclass(frozen=True, slots=True)
class RejectPreviewCommand:
    """The preview to reject, by its run's id, and why."""

    operation_id: Annotated[
        str, Describe(api="The preview to reject. Its `operation.id`; only one that waits to be applied is rejected.")
    ]
    reason: Annotated[RequiredText, Field(max_length=300), Describe(api="Why it is not applied.")]


def reject_preview(command: RejectPreviewCommand, *, principal: Principal, current: OperationRequest) -> RunAsked:
    """Reject a waiting preview, as the request to apply it
    (``approvals.turn_down``), so nothing applies what it showed."""

    asked = {name: (current.input or {}).get(name, "") for name in _BOUND}
    subject = Change(
        kind=OPERATION_KIND, key=resource_key(str(asked["operation"])), read={**asked, PREVIEWED: str(current.pk)}
    )
    turn_down(current, APPLY, subject, command.reason, principal=principal)
    return operation_asked(current, queued=False, message="Rejected.")


def rejecting(preview: str) -> Press:
    """The press that rejects the preview ``preview``, which asks why."""

    return Press(REJECT, given={"operation_id": preview}, form=True)


def preview_actions(run: Mapping[str, Any], work: OperationRequest) -> tuple[PageAction | None, ...]:
    """The presses on the page of the run ``work``, read as ``run``, that
    apply it and reject it: a passed preview of a playbook that changes,
    unless it found nothing to change or was rejected; none for any other run."""

    if not (run["check"] and run["state"] == JobState.SUCCEEDED and Effect(run["effect"]).changes):
        return ()
    if isinstance(told(work), InSync) or rejection(work) is not None:
        return ()
    applies = pages.PageAction.of(applies_all(work), primary=True)
    return applies, pages.PageAction.of(rejecting(str(run["id"])))


def _apply_spec() -> CapabilitySpec:
    return CapabilitySpec(
        APPLY,
        "Apply a preview: run its playbook again for real, on the same machines with the same inputs.",
        Effect.INFRASTRUCTURE_CHANGE,
        Capability.MANAGE_INFRASTRUCTURE,
        ApplyPreviewCommand,
        apply_preview,
        addressed=Addressed(find=preview_of, missing="No preview has that id.", by=("operation_id",)),
        needs=APPLICABLE,
        change=_applied,
        waits=every_call,
        approves=True,
        shown=run_preview,
        said=run_said,
        ends=run_ends,
        execution_notes=(
            "Refuse one whose playbook you may not run.",
            "Queue one run as you, once per preview unless that run failed, in the preview's workflow.",
            "Refuse one that changes HQ's own playbooks where you may not adopt them.",
            "Once it succeeds, adopt what its commit changes of HQ's own playbooks, as you.",
            "Then queue the release of the apps its commit changes, as you.",
            "Then have each server load the Caddy files you named, as you.",
        ),
        label="Apply preview",
        verb="Apply",
        wants="apply a playbook's preview",
        reached_from="jobs:list",
        home=PLAYBOOKS,
    )


def _reject_spec() -> CapabilitySpec:
    return CapabilitySpec(
        REJECT,
        "Reject a preview that waits to be applied, so nothing applies it. Any one that waits, whoever asked for it.",
        Effect.REMOTE_WRITE,
        Capability.MANAGE_INFRASTRUCTURE,
        RejectPreviewCommand,
        reject_preview,
        addressed=Addressed(find=preview_of, missing="No preview has that id.", by=("operation_id",)),
        needs=REJECTABLE,
        execution_notes=(
            "Record who rejected it and why, and apply nothing.",
            "Reject every held request to apply the same commit.",
            "Refuse to apply that commit's preview from then on, until a newer commit's is taken.",
        ),
        label="Reject preview",
        verb="Reject",
        wants="reject a playbook preview",
        reached_from="jobs:list",
        home=PLAYBOOKS,
    )


class PlaybookHere(NamedTuple):
    """A playbook that may run on one machine: its title, its command, and
    its Run page with the machine chosen."""

    title: str
    capability: str
    url: str


def playbooks_on(machine: str, principal: Principal) -> tuple[PlaybookHere, ...]:
    """Each adopted playbook that can run on the machine ``machine`` now and
    that ``principal`` may run, A to Z."""

    titles = automation_adoption.playbook_titles()
    found = (
        PlaybookHere(
            run_title(manifest.id, titles),
            capability_name(manifest.id),
            command_url(capability_name(manifest.id), hosts=(machine,)),
        )
        for manifest in operation_registry().values()
        if machine in reachable(manifest) and principal.permits(run_authority(manifest.effect))
    )
    return tuple(sorted(found, key=lambda each: each.title.casefold()))


def asks_nothing(manifest: AdoptedProcedure) -> bool:
    """Whether a run of ``manifest`` can be asked with no input of its own."""

    return not any(each.required for each in manifest.inputs.values())


def reads_what_is_named(manifest: AdoptedProcedure, named: Iterable[str]) -> bool:
    """Whether a run of ``manifest`` given the inputs ``named`` reads what
    they name: an input left to its default has the playbook read what it
    picks (the newest pull, not the one asked about), while one it requires
    is the reader's to fill."""

    given = set(named)
    return all(name in given for name, each in manifest.inputs.items() if not each.required)


def playbooks_for(rule: str, machine: str) -> Iterable[AdoptedProcedure]:
    """Adopted playbooks for the finding's rule that can run on the machine now."""

    return (
        manifest
        for manifest in operation_registry().values()
        if (rule in manifest.fixes or rule in manifest.investigates) and machine in reachable(manifest)
    )


def _reviewed_notes(manifest: AdoptedProcedure) -> tuple[str, ...]:
    """What the adopted catalog says of a run: what it may do on a machine,
    how long it has, what it checks before it works, how it shows it worked,
    how a failed one is recovered and whether it is run again, for an agent
    to read before it asks, as a person reads them on the command's page."""

    said = terms(manifest)
    leads = (
        ("Before:", said["preconditions"]),
        ("After:", said["verification"]),
        ("If it fails:", said["recovery"]),
    )
    return (
        ended(f"Access: {said['access']}"),
        ended(f"Timeout: {said['timeout']}"),
        *(f"{lead} {in_line(statements)}" for lead, statements in leads if statements),
        ended(f"Retry: {said['retry']}"),
    )


PREVIEW_NOTE = (
    "With `check` true it is a preview, Ansible's check mode: granted, approved and logged in as a run that acts, "
    "where only a task its playbook marks `check_mode: false` acts."
)


def _reading_notes(manifest: AdoptedProcedure) -> tuple[str, ...]:
    """Which reading a run of ``manifest`` states, for an agent to read back once it ends."""

    return tuple(
        f"It states the reading `{kind}` ({reading_words(kind)}), in its run's `stated` on `{RUNS}`."
        for kind in manifest.readings
    )


def _capability(manifest: AdoptedProcedure, titles: Mapping[str, str]) -> CapabilitySpec:
    name = capability_name(manifest.id)
    longest = ApprovalRequest._meta.get_field("capability").max_length
    if longest is not None and len(name) > longest:
        raise ImproperlyConfigured(
            f"Operation {manifest.id!r} has an id too long to be run: {name!r} is over {longest} characters."
        )

    asked_again = (
        "A read takes no `idempotency_key`. Asked again while it waits, it is answered with that run and "
        "`queued: false`."
    )
    return CapabilitySpec(
        name,
        # Its label and execution notes say what it does.
        "",
        manifest.effect,
        run_authority(manifest.effect),
        command_type(manifest),
        partial(request_run, manifest),
        addressed=Addressed(find=partial(asked_on, manifest)),
        change=partial(running, manifest),
        # A procedure that changes a machine is a person's to approve each time
        # an agent asks; a person's own click is their consent.
        waits=every_call if manifest.effect.changes else None,
        shown=run_preview,
        said=run_said,
        ends=run_ends,
        execution_notes=(
            "Find each machine named.",
            "Queue it once, and HQ runs it with Ansible outside this request.",
            *(() if manifest.effect.changes else (asked_again,)),
            f"Read how it went from `{RUNS}`, by the `operation.id` this answers.",
            *_reading_notes(manifest),
            PREVIEW_NOTE,
            *_reviewed_notes(manifest),
        ),
        # Its playbook's title is what a press says, so no button says Run
        # without saying what runs.
        label=run_title(manifest.id, titles),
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


def capability_specs(generation: str | None = None) -> tuple[CapabilitySpec, ...]:
    """Applying a preview, turning one down, previewing a head that waits for it, and the command each procedure of the adopted catalog is run through."""

    digest = automation_adoption.generation() if generation is None else generation
    titles = automation_adoption.playbook_titles(digest)
    return (
        _apply_spec(),
        _reject_spec(),
        head_moves.spec(),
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
    check: NotRequired[bool]
    """Whether the run is a preview, run in Ansible's check mode; absent for a run that acts."""
