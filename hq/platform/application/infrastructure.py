"""Infrastructure desired state and policy-gated operation requests."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from functools import cache
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypedDict, Union

from django.db import transaction
from pydantic import ConfigDict, Field, TypeAdapter, ValidationInfo, ValidatorFunctionWrapHandler, with_config
lazy from django.utils.text import slugify

from hq.domains.control_plane.bridge_names import ResourceKind
from hq.domains.control_plane.desired_state import advance_dependents, write_desired
from hq.domains.control_plane.models import UNENDED, Applied, ManagedResource, OperationRequest
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND
from hq.domains.control_plane.provider_adapters.declarations import (
    DELIVERY_TARGET_KIND,
    MACHINE_KIND,
)
from hq.domains.control_plane.providers import (
    PROVIDERS,
    enabled_controller_actions,
    observed_spec,
    read_spec,
    registry_label,
    resolve_provider_spec,
    shown_spec,
    unswept,
    validate_spec,
)
from hq.platform.application.json_schemas import MESSAGE, Int64
from hq.platform.core.models import free_slug
lazy from hq.domains.control_plane.provider_spec import ProviderResolutionContext

from .adoption import Live, live_read, require_writable
from .approval_subjects import DECLARATIONS, Change, Declaration
from .checks import broken, require
from .command_fields import AmongNow, Checked, Choices, Describe, stored_in
from .command_target import Target, stored
from .conditions import DEGRADED, DRIFTED, READY, holding
from .integration_specs import command_adapter
from .labels import any_of, capfirst
from .projection import projected
from .record_errors import PolicyError
from .records.saves import as_sent, held, row, written
from .security import Principal
from .tone import Tone, Toned
lazy from .absence import NOT_CHECKED
lazy from .answers.managed import HealthPart, ManagedResourceItem
lazy from .approvals import baseline_of
lazy from .asks import APPLIES_SHORTLY
lazy from .cadence import ask, swept
lazy from .capabilities import Consent, Consented, consent
lazy from .containers.running import Running
lazy from .entity_links import record_name
lazy from .facts import read_now, read_through
lazy from .freshness import NOT_READ, OUT_OF_DATE, behind, last_read, never_read, record_age
lazy from .instances import record_way
lazy from .inventory import hold_apart, observe_last_read
lazy from .locate import names_at
lazy from .machines import Machine, MachineState, machine_index, running_on
lazy from .page_reads import here
lazy from .record_needs import EDITED_HERE, acting, declaring, forgotten, writable
lazy from .resource_capabilities import kind_converges
lazy from .resource_operations import WHILE_OFF, ResourceSaved, call_off, queue_reconcile
lazy from .run_reads import OperationItem
lazy from .ui import ended

if TYPE_CHECKING:
    from pydantic import GetJsonSchemaHandler
    from pydantic_core import CoreSchema

# Each field a managed record is created and updated by, said once for both.
type ManagedResourceKey = Annotated[str, Describe(api="The key the record is stored under.")]
# The kinds a declaration may be written as here: every registered one but a
# withheld kind, which only the domain that owns it writes, since this writer
# echoes its spec back to the caller.
DECLARABLE = tuple(kind for kind, provider in PROVIDERS.items() if not provider.withheld)
# The kinds a person or agent authors here: every declarable one but a kind
# only its source writes (``ProviderSpec.sourced``), through ``save_sourced``,
# so no write here sets what that source's own command holds back, and but one
# that stands only while another action than its apply runs, which that action's
# command writes (``save_carried``).
AUTHORED_KINDS: tuple[str, ...] = tuple(
    kind
    for kind in DECLARABLE
    if PROVIDERS[kind].sourced is None and PROVIDERS[kind].ends_with in ("", OperationRequest.Action.RECONCILE)
)
# The kinds whose records are only what work under way acts on, gone once it ends.
_TARGETS = tuple(kind for kind, provider in PROVIDERS.items() if provider.ends_with)
type ManagedResourceKind = Annotated[
    str, Choices((kind, registry_label(kind)) for kind in DECLARABLE), Describe(api="What type of record it is.")
]


def _of_its_kind(spec: Any, validate: ValidatorFunctionWrapHandler, info: ValidationInfo) -> dict[str, Any]:
    """The spec as its kind's provider validates it, its refusals under ``spec``."""

    validated: dict[str, Any] = validate(spec)
    # No kind is there when its own field was refused, or the spec is read alone.
    kind = (info.data or {}).get("kind")
    if kind not in DECLARABLE:
        return validated
    return validate_spec(kind, validated, sent=info.mode == "json")


type ManagedResourceSpec = Annotated[
    dict[str, Any],
    Checked(_of_its_kind, mode="wrap"),
    Describe("Its settings, as JSON. The API reference lists each type's fields."),
]


@cache
def _declarations() -> TypeAdapter[Any]:
    """Each kind beside the spec it takes, the union the command's schema
    publishes beside its fields (``ManagedResourceCommand``): each kind
    authored here (``AUTHORED_KINDS``).

    Every branch leaves both fields optional: the command requires them, and
    an update that leaves ``kind`` out keeps its record's, so then every
    branch holds and the branches are ``anyOf``, never ``oneOf``.
    """

    branches = []
    for kind in AUTHORED_KINDS:
        spec_type = PROVIDERS[kind].spec_type
        branch: Any = TypedDict(  # type: ignore[misc]  # built per registered kind
            f"Declared{spec_type.__name__}",
            {"kind": Annotated[Literal[kind], Describe("What type of record it is.")], "spec": spec_type},
            total=False,
        )
        # The branch says only what its kind's spec is; the command says the rest.
        branches.append(with_config(ConfigDict(extra="allow"))(branch))
    declared: Any = Union[tuple(branches)]  # noqa: UP007 - built from a tuple of types
    return TypeAdapter(declared)


def _kinds_offered() -> frozenset[str]:
    """The kinds a record's form offers: those a tool of the install reads, and any HQ holds a record of."""

    return frozenset(kind for kind in PROVIDERS if here((kind,))).union(each.kind for each in declared_resources())


@stored_in(ManagedResource)
@dataclass(frozen=True, slots=True)
class ManagedResourceCommand:
    key: ManagedResourceKey
    kind: Annotated[ManagedResourceKind, AmongNow(_kinds_offered), Field(title="Type")]
    spec: Annotated[ManagedResourceSpec, Field(title="Config")]
    enabled: Annotated[bool, Field(title="Managed by HQ"), Describe("Off: HQ does not apply or check it.")] = True

    @classmethod
    def __get_pydantic_json_schema__(cls, schema: CoreSchema, handler: GetJsonSchemaHandler) -> dict[str, Any]:
        # The spec each kind takes, said beside the fields it depends on.
        declared: dict[str, Any] = handler(schema)
        handler.resolve_ref_schema(declared)["anyOf"] = handler(_declarations().core_schema)["anyOf"]
        return declared


@projected
def declared_resources() -> tuple[ManagedResource, ...]:
    """Every declaration, enabled or not, read once per projection and shared.
    A record that is only the target of work (``ProviderSpec.ends_with``) declares
    nothing, so none is among them."""

    return tuple(ManagedResource.objects.exclude(kind__in=_TARGETS))


def declaration(kind: str, key: str) -> ManagedResource | None:
    """The declaration of ``kind`` by ``key``, found in the one read of them
    all, so a page that names several sends no statement for each."""

    return next((each for each in declared_resources() if (each.kind, each.key) == (kind, key)), None)


@projected
def enabled_resources() -> tuple[ManagedResource, ...]:
    """Every enabled declaration, from the one read of them all."""

    return tuple(resource for resource in declared_resources() if resource.enabled)


def release_anchor(operation: OperationRequest) -> None:
    """Delete the record ``operation`` was done to, now that it ended, where
    its kind declares the record only so the operation had a target
    (``ends_with``) and no other waits to act on it. The operation stays,
    filed in its workflow, with its record unset."""

    resource = operation.resource
    if resource is None or operation.action != PROVIDERS[resource.kind].ends_with:
        return
    if not resource.operations.filter(state__in=UNENDED).exists():
        resource.delete()
        operation.resource = None


def _declared(*kinds: str) -> dict[str, tuple[dict[str, Any], ...]]:
    """The specs of several declaration kinds, in one read.

    Read once and passed down rather than looked up per resource: a projection
    resolving fifty declarations wants one query, not fifty, and asking for
    two kinds separately is two queries for one page's worth of context.
    """

    found: dict[str, list[dict[str, Any]]] = {kind: [] for kind in kinds}
    for resource in enabled_resources():
        if resource.kind in found:
            found[resource.kind].append(resource.spec)
    return {kind: tuple(specs) for kind, specs in found.items()}


@projected
def delivery_targets() -> tuple[dict[str, Any], ...]:
    """Every place HQ knows a certificate can be installed."""

    return _declared(DELIVERY_TARGET_KIND)[DELIVERY_TARGET_KIND]


@projected
def declared_machines() -> tuple[dict[str, Any], ...]:
    """Machines HQ has been told about, with the addresses that reach them.

    Most machines need no declaration: a Portainer names the ones it manages,
    a credential names what it points at. These are the rest, and they are what
    turns a forwarding address into somewhere with a name.
    """

    return _declared(MACHINE_KIND)[MACHINE_KIND]


def resolved_spec(resource: ManagedResource) -> dict[str, Any]:
    """The spec as a controller would see it, falling back to the authored one.

    The only implementation: a projection that resolved a spec differently from
    the one beside it would disagree about which names a certificate covers.
    """

    # A certificate names where it installs; the settings each of those places
    # needs live on the place. Where resolution cannot happen (a target that no
    # longer exists) the authored spec stands in and the certificate covers
    # nothing, which surfaces as an uncovered name: exactly true, since HQ
    # cannot demonstrate that anything covers it.
    try:
        return resolve_provider_spec(
            resource.kind,
            resource.spec,
            context=ProviderResolutionContext(
                delivery_targets=delivery_targets(),
                resource_key=resource.key,
                names_at=names_at,
            ),
        )
    except KeyError, TypeError, ValueError:
        return resource.spec


def suggest_key(kind: str, spec: dict[str, Any]) -> str:
    """A free, readable key for a declaration nobody wanted to name.

    The create form, adoption and onboarding all call this, so they suggest the
    same key even for a provider with several records per hostname.
    """

    # The provider says what to call its own records. The hostname and facet
    # are the fallback, which is what every provider that has exactly one
    # record per name would have said anyway.
    provider = PROVIDERS[kind]
    if provider.key_hint is not None:
        hint = provider.key_hint(spec)
    else:
        hostnames = provider.hostnames(spec) if provider.hostnames else ()
        hint = f"{hostnames[0]}-{provider.facet or kind}" if hostnames else kind
    # Dots become separators before slugify sees them. Left alone, slugify
    # deletes them, and "app.example.com" suggests the key "appexamplecom",
    # a permanent, unreadable name for the sake of one substitution.
    return free_slug(ManagedResource.objects, "key", hint.replace(".", "-"), slugify(kind))


def serialize_resource(resource: ManagedResource) -> ManagedResourceItem:
    provider = PROVIDERS.get(resource.kind)
    return row(
        resource,
        ManagedResourceItem,
        in_sync=resource.applied is not Applied.BEHIND,
        health=resource_health(resource),
        public_effect=provider.public_effect if provider else False,
        spec=shown_spec(resource.kind, resource.spec),
        status=serialize_public_status(resource.status),
    )


def serialize_public_status(status: dict[str, Any]) -> dict[str, Any]:
    """Return public observations without embedding downloadable artifacts."""
    public_status = {key: value for key, value in status.items() if key != "certificate_pem"}
    if status.get("certificate_pem"):
        public_status["certificate_available"] = True
    return public_status


class ResourceState(Toned):
    """A declared record's health in one word, as the API answers it, beside
    the tone every page draws it in. Its words on a page are its record's
    (``resource_health``'s label)."""

    HEALTHY = "healthy", Tone.GOOD
    # Nothing converges its kind, or nothing reads what it applied, so HQ
    # holds it as declared and checks nothing.
    DECLARED = "declared", Tone.NEUTRAL
    # Switched off, so HQ neither applies nor checks it.
    OFF = "off", Tone.NEUTRAL
    # A sweep read the others of its kind since it last found this one.
    UNSEEN = "unseen", Tone.NEUTRAL
    # Its connection has not answered since it was last found.
    UNREAD = "unread", Tone.NEUTRAL
    # A machine that is not online: its own page says how bad that is.
    AWAY = "away", Tone.NEUTRAL
    # A container that is not running: a name that leads to it makes that a fault, said there.
    STOPPED = "stopped", Tone.NEUTRAL
    # Found as declared, on a reading older than its kind's cadence allows.
    STALE = "stale", Tone.ATTENTION
    # A change HQ applies with nobody's help.
    APPLYING = "applying", Tone.NEUTRAL
    # One something holds back.
    PENDING = "pending", Tone.ATTENTION
    DRIFTED = "drifted", Tone.SERIOUS
    DEGRADED = "degraded", Tone.SERIOUS
    # On its way through a workflow it is the subject of (``sequences``), at a
    # step that has not failed: never a fault, though it may wait on someone.
    UNDER_WAY = "under_way", Tone.ATTENTION
    UNKNOWN = "unknown", Tone.NEUTRAL


class RecordState(Toned):
    """Where one record stands on its page and its row
    (``resource_context.record_status``), in the word ``data-record-status``
    says, beside the tone its label and detail are drawn in."""

    OFF = ResourceState.OFF
    DRIFTED = ResourceState.DRIFTED
    UNDER_WAY = ResourceState.UNDER_WAY
    DEGRADED = ResourceState.DEGRADED
    PENDING = ResourceState.PENDING
    APPLYING = ResourceState.APPLYING
    UNSEEN = ResourceState.UNSEEN
    STALE = ResourceState.STALE
    WORKING = "working", Tone.GOOD
    RECORDED = "recorded", Tone.NEUTRAL
    UNREAD = ResourceState.UNREAD
    AWAY = ResourceState.AWAY
    STOPPED = ResourceState.STOPPED


# What a drifted resource reads as. The finding that offers the two ways out
# keys on it, so the wording and the test for it are one value.
DRIFT_LABEL = "Changed outside HQ"


def resource_health(resource: ManagedResource) -> HealthPart:
    """What HQ last found of a record, judged by how old that reading is: a
    record switched off is checked by nothing, and one found as declared is
    working only while its kind's cadence (``freshness``) holds the reading
    current and no sweep has read its siblings without it."""

    if not resource.enabled:
        return _health(ResourceState.OFF, "Not managed", message="HQ does not apply or check it.")
    active = {condition.get("type"): condition for condition in holding(resource.conditions)}
    if (drift := active.get(DRIFTED)) is not None:
        return _health(ResourceState.DRIFTED, DRIFT_LABEL, drift.get("reason", ""), drift.get("message", ""))
    if faults := holding(resource.conditions, DEGRADED):
        # A fault its way explains reads as the step it stands at while that is under way.
        way = record_way(resource.kind)
        subject = way.explaining(resource) if way is not None else None
        going = way.of(subject, resource.key) if way is not None and subject is not None else None
        if going is not None and going.under_way and going.at is not None:
            reason = faults[0].get("reason", "")
            if going.unread:
                return _health(ResourceState.STALE, OUT_OF_DATE, reason, ended(going.at.said))
            return _health(ResourceState.UNDER_WAY, capfirst(going.at.said), reason, ended(going.at.detail))
        explained = way.explains if way is not None else frozenset()
        fault = next((each for each in faults if each.get("reason") not in explained), faults[0])
        return _health(ResourceState.DEGRADED, "Has a problem", fault.get("reason", ""), fault.get("message", ""))
    # The normal state of a resource between being declared and being applied, not a fault.
    if resource.applied is Applied.BEHIND:
        applies = kind_converges(resource.kind)
        held = broken(acting(OperationRequest.Action.RECONCILE), resource) if applies else None
        itself = applies is not None and applies.automatic and held is None
        state = ResourceState.APPLYING if itself else ResourceState.PENDING
        said = held.said if held else APPLIES_SHORTLY if itself else ""
        return _health(state, "Change waiting to apply", message=said)
    read_at = resource.last_observed_at
    if behind(read_at, read_through(resource.kind, resource.connection_ref)):
        return _health(ResourceState.UNSEEN, "Not found lately")
    if read_at is not None and not read_now(resource.kind, resource.connection_ref):
        return _health(ResourceState.UNREAD, NOT_READ, message=ended(last_read(read_at)))
    # Nothing applies the kind or reads it back, so nothing was compared.
    unchecked = kind_converges(resource.kind) is None and unswept(resource.kind)
    working = "In sync"
    if (machine := _machine(resource)) is not None:
        # A machine's record stands as the machine does.
        working = capfirst(machine.state)
        if machine.state is not MachineState.ONLINE:
            return _health(ResourceState.AWAY, working)
        if unchecked:
            return _health(ResourceState.HEALTHY, working)
    if (container := _container(resource)) is not None:
        # A container stands as Docker says it does.
        working = capfirst(container.state.label)
        if not container.state.running:
            state = ResourceState.UNREAD if container.was is not None else ResourceState.STOPPED
            return _health(state, working, message=container.status)
    if (ready := active.get(READY)) is not None and not unchecked:
        if read_at is None or record_age(resource).stale:
            return _health(ResourceState.STALE, OUT_OF_DATE, ready.get("reason", ""))
        return _health(ResourceState.HEALTHY, working, ready.get("reason", ""), ready.get("message", ""))
    # Nothing converges this kind, or nothing reads it back past the apply
    # that reported no state, so "not read yet" would never change.
    if kind_converges(resource.kind) is None or unswept(resource.kind):
        return _health(ResourceState.DECLARED, "Checked" if read_at else NOT_CHECKED.head)
    # The finding that says HQ could not check it keys on this head.
    absent = never_read(resource.kind)
    return _health(ResourceState.UNKNOWN, absent.head, message=ended(capfirst(absent.detail)))


def _machine(resource: ManagedResource) -> Machine | None:
    """The machine a record stands for, None for any other record."""

    provider = PROVIDERS.get(resource.kind)
    if provider is None or provider.stands_for is None:
        return None
    kind, name = provider.stands_for(resource.key, resource.spec)
    return machine_index().of(name) if kind == MACHINE_KIND else None


def _container(resource: ManagedResource) -> Running | None:
    """The container a record watches, as Docker last said it stands; None for
    any other record, and for one its machine no longer lists."""

    if resource.kind != CONTAINER_KIND:
        return None
    return running_on(resource.spec.get("host", ""), resource.spec.get("name", ""))


def _health(state: ResourceState, label: str, reason: str = "", message: str = "") -> HealthPart:
    return {"state": state, "label": label, "reason": reason, "message": message}


def controller_contract(resource: ManagedResource | None) -> dict[str, Any]:
    """Return the minimal desired-only contract consumed by a controller, refused for work whose record is gone."""

    if resource is None:
        raise ValueError("The record this work was for is no longer in HQ.")

    spec = resolve_provider_spec(
        resource.kind,
        resource.spec,
        context=ProviderResolutionContext(
            delivery_targets=delivery_targets(),
            resource_key=resource.key,
            names_at=names_at,
        ),
    )
    return {
        "schema_version": 1,
        "resource": {
            "key": resource.key,
            "kind": resource.kind,
            "generation": resource.generation,
            "enabled": resource.enabled,
            "spec": spec,
            # What the provider was last seen holding for this resource, its
            # own id for it among that, which finds a renamed record where the
            # new name would not.
            "observed": serialize_public_status(resource.status),
        },
    }


def managed(*kinds: str) -> Target[ManagedResource]:
    """A record HQ manages, one of ``kinds`` where a command takes only those."""

    find = stored(ManagedResource, "key", **({"kind__in": kinds} if kinds else {}))

    def shared(key: str | int) -> ManagedResource | None:
        # From the one read of them all, so a page of presses sends no statement for each.
        return next(
            (each for each in declared_resources() if each.key == str(key) and (not kinds or each.kind in kinds)), None
        )

    if not kinds:
        return Target(noun="record", find=find, shared=shared, resource=DECLARATIONS)
    return Target(
        noun=any_of(PROVIDERS[kind].label for kind in kinds),
        find=find,
        shared=shared,
        resource=DECLARATIONS,
        query=(("kind", kinds[0]),) if len(kinds) == 1 else (("kinds", ",".join(kinds)),),
    )


def saved(command: ManagedResourceCommand | None, current: ManagedResource | Mapping[str, Any] | None) -> Change | None:
    """What saving ``command`` over ``current``, or as a new record, writes; as
    a press is drawn, what its form writes with nothing on it changed but the
    connection, where a person may choose one that lets it
    (``record_needs.writable``). None for a new record of no kind yet."""

    if isinstance(current, Mapping):
        kind = current.get("kind", "")
        made = Declaration(kind=kind, spec=writable(kind, current)) if kind in PROVIDERS else None
        return Change(kind=kind, key="", declares=(made,), again=True) if made else None
    if command is None:
        if current is None:
            return None
        spec = writable(current.kind, current.spec)
        held = Declaration(kind=current.kind, key=current.key, spec=spec, enabled=current.enabled, was=current)
        return Change(kind=held.kind, key=held.key, declares=(held,), again=True)
    hold_apart(command.kind, command.spec, current)
    about = command if current is None else current
    return Change(
        kind=about.kind,
        key=about.key,
        read=baseline_of(current) if current is not None else {},
        declares=(_declaration(command, current),),
    )


def applied(_command: object, current: ManagedResource) -> Change:
    """What making the live record what HQ declares changes there."""

    live = observed_spec(current) or {}
    return Change(
        kind=current.kind,
        key=current.key,
        before=live,
        after=current.spec,
        label="Live record changes" if live else "Will be applied",
        read=baseline_of(current),
        again=True,
    )


def removed(_command: object, current: ManagedResource) -> Change:
    """What removing a record takes away, and what stops with it, as its kind says of this one."""

    provider = PROVIDERS[current.kind]
    # Forgetting a record its connection only reads leaves it live, so nothing stops.
    ends = provider.declaration_only or not forgotten(current)
    said = ends and provider.removal_note and read_spec(current.kind, current.spec, provider.removal_note)
    return Change(
        warnings=(said,) if said else (),
        kind=current.kind,
        key=current.key,
        before=current.spec,
        after={},
        worded_by=current.kind,
        label="Will be removed",
        read=baseline_of(current),
        declares=(
            Declaration(kind=current.kind, key=current.key, spec=current.spec, enabled=False, was=current, gone=True),
        ),
    )


def _declaration(command: ManagedResourceCommand, was: ManagedResource | None) -> Declaration:
    return Declaration(kind=command.kind, key=command.key, spec=command.spec, enabled=command.enabled, was=was)


@transaction.atomic
def save_managed_resource(
    command: ManagedResourceCommand,
    *,
    consented: Consented,
    current: ManagedResource | None = None,
    sent: frozenset[str] | None = None,
) -> ResourceSaved:
    """Write one declaration a run the capability runner consented to authored, and apply it.

    An update writes the fields it was ``sent`` over the record as locked, and
    the spec is validated and judged as it will be written. A field not sent
    is the locked row's, never the read made before the lock.
    """

    return _save(
        command,
        principal=consent(consented).principal,
        consented=consented,
        current=current,
        sent=sent,
    )


@transaction.atomic
def save_carried(
    command: ManagedResourceCommand, *, principal: Principal, current: ManagedResource | None = None
) -> None:
    """Write a declaration the work a principal asked carries as its next
    step, as that work's requester and approver
    (``resource_operations.acting_for``), held to the consent and the
    connection an authored write is. It applies nothing: the caller queues
    the step (``resource_operations.queue_carried``)."""

    Consent(principal).require(command.kind)
    require_writable(command.kind, command.spec)
    _save(command, principal=principal, consented=None, current=current)


@transaction.atomic
def save_adopted(
    live: Live, *, key: str, principal: Principal, enabled: bool = True, current: ManagedResource | None = None
) -> ResourceSaved:
    """Write down, under ``key``, a declaration of what HQ's last read found live.

    Asks no consent and applies nothing, since HQ's copy then equals what is
    live. It takes a ``Live``, which only a read of the last sweep makes, so
    nothing authored reaches it.
    """

    read = live_read(live)
    command = ManagedResourceCommand(key=key, kind=read.kind, spec=read.spec, enabled=enabled)
    return _save(command, principal=principal, consented=None, current=current)


def save_sourced(
    command: ManagedResourceCommand, *, principal: Principal, current: ManagedResource | None = None
) -> ResourceSaved:
    """Write down a record HQ derives from its source, new or over ``current``.

    Asks no consent: only a record its kind's ``sourced`` claims is written,
    one no person edits by hand. Nothing is applied here: a kind that
    reconciles does so on its schedule, as each new generation is due.
    """

    provider = PROVIDERS[command.kind]
    drawn = ManagedResource(key=command.key, kind=command.kind, spec=command.spec)
    if provider.sourced is None or not provider.sourced(drawn):
        raise PolicyError("HQ writes only a record its source names.")
    return _save(command, principal=principal, consented=None, current=current)


def _save(
    command: ManagedResourceCommand,
    *,
    principal: Principal,
    consented: Consented | None,
    current: ManagedResource | None = None,
    sent: frozenset[str] | None = None,
) -> ResourceSaved:
    """One declaration written, authored under ``consented`` or adopted with none."""

    created = current is None
    resource = ManagedResource() if current is None else held(current)
    # HQ's copy as the change found it, which an apply by hand may only replace.
    replaced = {} if created else dict(resource.spec)
    if not created:
        require((EDITED_HERE,), resource)
    # The declaration as it will be written, validated whole by its type: a
    # caller's fields over the record as locked, or a command built in HQ.
    command = command_adapter(ManagedResourceCommand).validate_python(
        asdict(command) if created else {**as_sent(resource, ManagedResourceCommand), **written(command, sent)}
    )
    declaration = _declaration(command, None if created else resource)
    # An adopted spec is never asked: it asserts exactly what the provider
    # holds, so nothing anybody would agree to, publish or manage has changed.
    if consented is not None:
        require(declaring(declaration, consent(consented).principal), declaration)
        # Asked of the kind to be written and of the record's kind as it is
        # locked, so a gated record is not rewritten as another kind either.
        for kind in {command.kind, resource.kind or command.kind}:
            consent(consented).require(kind)
    hold_apart(command.kind, command.spec, None if created else resource)
    provider = PROVIDERS[command.kind]
    changed = write_desired(
        resource, dict(declaration.spec), key=command.key, kind=command.kind, enabled=command.enabled
    )
    # The sweeps before this write judged the declaration it replaced, or, new
    # or switched off, none at all.
    observe_last_read(resource)
    if not created and not resource.enabled:
        _call_off_waiting(resource)
    # A target says how a place takes a certificate. Editing one changes
    # what every certificate installed there resolves to, so their desired
    # state is recomputed here rather than waiting for each to be saved.
    if changed and provider.resolution_input:
        advance_dependents()
    applying = _apply_saved(resource, replaced, consented=consented) if changed and consented is not None else None

    named = record_name(resource.kind, resource.spec, resource.key)
    return {
        "ok": True,
        "created": created,
        "resource": serialize_resource(resource),
        "applying": applying,
        "message": f"{'Added' if created else 'Updated'} “{named}”." + (f" {APPLIES_SHORTLY}" if applying else ""),
    }


def _call_off_waiting(resource: ManagedResource) -> None:
    """Cancel the work queued for a record switched off, all but its removal.

    Switching off pauses HQ's changes to the record. Every queue path checks
    the switch when it queues; this holds the work already waiting, row by
    row so each cancel is audited as the switch-off's. A removal is the one
    thing still asked of a switched-off record (``request_removal``).
    """

    waiting = resource.operations.select_for_update().filter(state=OperationRequest.State.QUEUED)
    for operation in waiting.exclude(action__in=WHILE_OFF):
        call_off(operation)


SAVED_REASON = "HQ's copy of it changed."


def _apply_saved(resource: ManagedResource, replaced: dict[str, Any], *, consented: Consented) -> OperationItem | None:
    """Queue the reconcile that applies a saved declaration, as the save's own act.

    So one consent covers the apply. A kind applied only by hand carries the
    copy it ``replaced``, and applies only over a live record read since as
    that copy (``controller.over_live``), so a drifted record is refused.
    """

    kind_action = (resource.kind, OperationRequest.Action.RECONCILE)
    if not resource.enabled or kind_action not in enabled_controller_actions():
        return None
    if kind_action in enabled_controller_actions(automatic_only=True):
        return queue_reconcile(resource, consented=consented, reason=SAVED_REASON)["operation"]
    if not swept(resource.kind):
        # Nothing reads it live, so nothing could show the apply stays within the change.
        return None
    ask(reads=(resource.kind,))
    return queue_reconcile(resource, consented=consented, reason=SAVED_REASON, replaces=replaced)["operation"]


@MESSAGE
class Resource(TypedDict):
    key: str
    kind: ResourceKind
    generation: Int64
    enabled: bool
    spec: dict[str, Any]
    """Desired state, resolved for the kind. Each provider decodes it into its own type."""
    observed: dict[str, Any]
    """What the provider was last seen holding for this resource."""


@MESSAGE
class Contract(TypedDict):
    """The desired-only contract for one resource (export)."""

    schema_version: int
    resource: Resource
