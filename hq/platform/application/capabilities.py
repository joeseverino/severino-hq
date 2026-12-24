"""Deterministic JSON capability registry for every HQ adapter."""

from collections.abc import Callable, Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass, fields as dataclass_fields, is_dataclass, replace
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal, NamedTuple, TypedDict, final

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from pydantic import BaseModel, ConfigDict, with_config
from pydantic_core import to_json

from hq.platform.core import bindings
from hq.platform.core.audit import Outcome, audit_connection, tallied, work_ended
from hq.platform.core.demo_mode import current_demo, demo_scope, showing_demo, stored_values
from hq.platform.core.tracing import note, span
lazy from hq.domains.control_plane.providers import PROVIDERS

from . import compiled_graph, idempotency
from .answer_fields import Permitted, RequiredPermissions, SchemaVersion
from .approval_subjects import WAITS_FOR_APPROVAL, no_rule_allows
from .approvals import Approved, approval, hold_for_approval, overtake
from .call_envelope import read_call
from .capability_policy import Rule, decide, permit
from .checks import broken
from .command_target import CURRENT, TARGET_KINDS
from .contracts import DOTTED_NAME, Effect
from .default_hold import kind_waits
from .describe import Describe, listed
from .held_answer import HeldCall
from .integration_specs import (
    ASKED_KEYWORD,
    CHANGE_KEYWORD,
    CONSENT_KEYWORD,
    IDEMPOTENCY_FIELD,
    IDEMPOTENCY_HEADER,
    SENT_KEYWORD,
    CapabilitySpec,
    Named,
    Refused,
    capability_schema,
    command_adapter,
)
from .integrations import held_graph
from .labels import human_label
from .projection import QueryRefusal, projection_scope, read_once, serialized_reads, shared_until_written
from .record_errors import HostRefusal, PolicyError, RecordNotFound, StaleRecord
from .refusal_codes import Code
from .refusal_status import Refusal, RefusalEnvelope, next_call, refusal_of, refuse, refused
from .sealing import Sealed, sealer
from .security import (
    CLI_INTERFACE,
    Capability,
    Principal,
    agent_subject,
    cli_principal,
    could_ever_hold,
    is_interactive,
)
lazy from . import agent_registry, automation_runs, history
lazy from .cadence import ringing
lazy from .instances import filed_for, taken_by, unoffered
lazy from .private_fields import NAME, Kind, private_in
lazy from .record_needs import declaring
lazy from .records.saves import read_at
lazy from .resources import resource_registry

if TYPE_CHECKING:
    from .sequence_steps import Flow


def capability_title(name: str) -> str:
    """What a person calls the command named ``name``, registered or not."""

    spec = capability_spec(name)
    return spec.title if spec else human_label(name)


def capability_words(name: str, variant: str = "") -> str:
    """What a button for the command named ``name`` says (``CapabilitySpec.words``)."""

    return command_spec(name).words(variant)


def capability_spec(name: str) -> CapabilitySpec | None:
    """The command named ``name``, or None for a name nothing registers. Only
    an adopted procedure's reads the adopted catalog; every other command is
    the same at every adoption, so a page that names one asks nothing."""

    graph = compiled_graph.integration_graph() if automation_runs.runs_procedure(name) else held_graph()
    return graph.capabilities.get(name)


def command_spec(name: str) -> CapabilitySpec:
    """The registered command named ``name`` (``capability_spec``), which a
    caller names knowing it is registered."""

    spec = capability_spec(name)
    if spec is None:
        raise KeyError(name)
    return spec


def refusal(
    name: str, target: str | int | Mapping[str, str] = "", query: Mapping[str, Any] | None = None
) -> Refused | None:
    """Why a press of the command ``name`` on ``target``, its address
    carrying ``query``, would be refused now, in the words a person reads;
    None where it would run or the command declares nothing (``needs``).
    What every press asks before it is drawn, once per request however many
    rows draw it."""

    spec = capability_spec(name)
    hides = spec is not None and spec.keeps is not None and showing_demo()
    if spec is None or not (hides or spec.addressed or spec.needs or spec.change or taken_by(name)):
        return None
    # A command about one record is named by it; any other by the fields its
    # address carries, as its form reads them.
    named: Named = (
        str(target)
        if spec.target and not isinstance(target, Mapping)
        else dict(_spelled({**(target if isinstance(target, Mapping) else {}), **(query or {})}))
    )
    key = sorted(named.items()) if isinstance(named, Mapping) else named

    return read_once(
        f"capabilities.refusal:{name}:{key}", lambda: refused_now(spec, named, cli_principal(), drawn=True)
    )


class UndeclaredRefusal(ImproperlyConfigured):
    """A handler refused its record for what its command never declared, so no
    press, hold or Approve could say so first. Raised only where
    ``SEVERINO_STRICT_READS`` is on."""


def refused_now(
    spec: CapabilitySpec, named: Named, asker: Principal, command: Any = None, *, drawn: bool = False
) -> Refused | None:
    """Why the call ``command`` that ``asker`` makes of ``spec``, naming
    ``named``, would be refused now: what keeps it (``unmet``), else its
    workflow's own, where a step takes it and no instance offers it
    (``instances.unoffered``). None where it would run."""

    return (
        _would_store_stand_ins(spec, named)
        or unmet(spec, named, None if drawn else asker, command, drawn=drawn)
        or unoffered(spec.name, named, asker)
    )


def _would_store_stand_ins(spec: CapabilitySpec, named: Named) -> Refused | None:
    """Why a demo does not edit a record that holds a private value: its form
    opens on what the record holds, which would show the real value or send
    its stand-in back to be saved."""

    if spec.keeps is None or current_demo() is None:
        return None
    if spec.target is not None and (not isinstance(named, str) or spec.target.find(named) is None):
        return None
    with demo_scope(showing=True) as demo:
        spec.keeps.read(*(() if spec.target is None else (spec.target.record(str(named)),)))
    if demo is None or not demo.told:
        return None
    return Refused("Demo data is on, which hides what this record holds. Turn it off to edit it.", settles=False)


def unmet(
    spec: CapabilitySpec, named: Named, asker: Principal | None = None, command: Any = None, *, drawn: bool = False
) -> Refused | None:
    """What keeps a call of ``spec`` on what ``named`` names from running: that
    HQ holds nothing its fields name, then the first of its ``needs`` the
    record does not meet, then of what each declaration it would write must,
    then that it would change nothing. None where nothing does, or HQ holds no
    such record by a target, which the target answers. A press ``drawn`` is
    judged on the record its answer already read (``Target.drawn``)."""

    if not (spec.addressed or spec.needs or spec.change):
        return None
    current = None
    if spec.target is not None:
        find = spec.target.drawn if drawn else spec.target.find
        if not isinstance(named, str) or (current := find(named)) is None:
            return None
    elif spec.addressed is not None:
        if not isinstance(named, Mapping) or (command is None and not all(map(named.get, spec.addressed.by))):
            return None
        if (current := spec.addressed.record(named, asker)) is None:
            return Refused(spec.addressed.missing, settles=False, code=Code.NOT_FOUND)
    found = broken(spec.needs, current)
    try:
        # A press of a command that acts on no record says what it can of the one it makes.
        about = named if command is None and not (spec.target or spec.addressed) else current
        change = spec.change(command, about) if found is None and spec.change is not None else None
    except HostRefusal as refused:
        if command is not None and not isinstance(refused, PolicyError):
            raise
        return Refused(refused.reason, settles=refused.settles, details=refused.details)
    if isinstance(change, Refused):
        return change
    for each in change.declares if change is not None else ():
        found = found or broken(declaring(each), each)
    if found is not None:
        read = found.reading
        return Refused(found.said, settles=read.settles, details=read.details, fix_url=read.fix_url)
    if change is not None and change.already:
        return Refused(f"{f'The {spec.target.noun}' if spec.target else 'It'} is already set this way.", settles=False)
    return None


def named_by(spec: CapabilitySpec, command: Any, target: str | int | None) -> Named:
    """What a press of ``spec`` names of this call: its target, else its
    command's fields, each spelled as a press's address spells it, a field of
    a nested one by its dotted name (``parameters.mount``)."""

    if spec.target:
        return "" if target is None else str(target)
    return dict(_spelled(_fields_of(command) or {}))


def _fields_of(value: object) -> dict[str, Any] | None:
    """The fields of a command, or of an object nested in one; None for a plain value."""

    if is_dataclass(value):
        return {each.name: getattr(value, each.name) for each in dataclass_fields(value)}
    return dict(value) if isinstance(value, Mapping | BaseModel) else None


def _spelled(sent: Mapping[str, Any], *under: str) -> Iterator[tuple[str, str | tuple[str, ...]]]:
    """Each field of ``sent`` as an address carries it: text, or a list of
    text; none for one left out."""

    for name, value in sent.items():
        if (nested := _fields_of(value)) is not None:
            yield from _spelled(nested, *under, name)
        elif isinstance(value, list | tuple | frozenset | set):
            yield ".".join((*under, name)), tuple(str(each) for each in value)
        elif value is not None:
            yield ".".join((*under, name)), str(value)


def capability_registry() -> tuple[CapabilitySpec, ...]:
    """Every command, at the catalog adopted now. It is walked, never
    searched: one command is ``capability_spec``'s."""

    return tuple(compiled_graph.integration_graph().capabilities.values())


class CapabilitySummary(TypedDict):
    """One command as an index names it, without its summary or schema."""

    name: Annotated[str, Describe("The command's dotted name, which you run it by.", examples=("asset.update",))]
    label: Annotated[str, Describe("The command's name, as HQ's pages show it.")]
    effect: Effect
    resource: Annotated[
        str | None,
        Describe("The list its targets are read from, by the name `describe_resources` gives it; null for none."),
    ]


class CapabilityDescription(CapabilitySummary):
    """One registry entry as every adapter describes it."""

    summary: Annotated[
        str, Describe("What the command does beyond what its label says, in a sentence; empty for none.")
    ]
    permitted: Permitted
    verb: Annotated[str, Describe("What its button says.")]
    variants: Annotated[
        dict[str, str],
        Describe("What its button says in each mode, by mode name, where one label cannot fit every mode."),
    ]
    required_capabilities: RequiredPermissions
    target: Annotated[
        str | None,
        Describe(f"What names the record it acts on: {listed(TARGET_KINDS)}; null for a command that takes none."),
    ]
    target_label: Annotated[str, Describe("The type of record it acts on, as HQ's pages name it; empty for none.")]
    target_help: Annotated[str, Describe("What to send as the target, in a sentence; empty for none.")]
    target_query: Annotated[
        dict[str, str | int | float | bool],
        Describe("What a record must hold to be offered as its target, value by field; empty for any record."),
    ]
    execution_notes: Annotated[list[str], Describe("What running it does, step by step, a sentence each.")]
    target_initial_fields: Annotated[
        list[str], Describe("The command's fields filled in from the target's record, which you may change.")
    ]
    input_schema: Annotated[dict[str, Any], Describe("The JSON Schema of the command it takes as `payload`.")]


class InvalidCapabilityQuery(QueryRefusal):
    """A narrowing input the capability catalog cannot be read by; ``reason`` says which."""


def _reachable(principal: Principal, *, name: str | None = None, resource: str | None = None) -> list[CapabilitySpec]:
    """What ``principal``'s interface could ever hold under the dotted ``name`` and about ``resource``.

    ``name`` is a whole capability name or a prefix of whole segments (``infrastructure`` holds
    ``infrastructure.resource.reconcile``), so a filter never matches half a word; one that names nothing is refused.
    """

    if name is not None and not DOTTED_NAME.fullmatch(name):
        raise InvalidCapabilityQuery("capabilities: name is a dotted capability name or a prefix of one.")
    if resource is not None and resource not in held_graph().resources:
        raise InvalidCapabilityQuery("HQ has no list by that name. describe_resources names each one.")
    return [
        spec
        for spec in capability_registry()
        if (name is None or spec.name == name or spec.name.startswith(f"{name}."))
        and (resource is None or spec.subject_resource == resource)
        and could_ever_hold(principal, spec.required_capabilities)
    ]


# The shape describe_capabilities answers in; it moves when that shape does.
CAPABILITIES_SCHEMA_VERSION = 2


class CapabilityCatalog(TypedDict):
    """What ``describe_capabilities`` answers."""

    schema_version: SchemaVersion
    capabilities: Annotated[list[CapabilityDescription], Describe("Each command asked for that you can run from here.")]


def capability_index(*, principal: Principal) -> list[tuple[CapabilitySummary, bool]]:
    """Each capability ``principal``'s interface could ever hold, as an index names it, and whether it is permitted."""

    return [(_summarized(spec), spec.permitted_to(principal)) for spec in _reachable(principal)]


def _summarized(spec: CapabilitySpec) -> CapabilitySummary:
    return {
        "name": spec.name,
        "label": spec.title,
        "effect": spec.effect,
        "resource": spec.subject_resource,
    }


def describe_capabilities(
    *, principal: Principal, name: str | None = None, resource: str | None = None
) -> CapabilityCatalog:
    """Every capability ``principal``'s interface could ever hold, or those under a dotted ``name`` and about a
    ``resource``, with its JSON Schema and effects and whether ``principal`` is ``permitted`` it; a token is never
    shown a command only a person can run, whatever its grant.
    """

    described: list[CapabilityDescription] = [
        {
            **_summarized(spec),
            "summary": spec.summary,
            "verb": spec.words(),
            "variants": dict(spec.variants),
            "required_capabilities": [
                capability.value if isinstance(capability, Capability) else capability
                for capability in spec.required_capabilities
            ],
            "target": spec.target.sent_as if spec.target else None,
            "target_label": spec.target.label if spec.target else "",
            "target_help": spec.target.help if spec.target else "",
            "target_query": dict(spec.target.query) if spec.target else {},
            "execution_notes": [*spec.execution_notes, *((WAITS_FOR_APPROVAL,) if no_rule_allows(spec) else ())],
            "target_initial_fields": list(spec.target_initial_fields),
            "input_schema": capability_schema(spec),
            "permitted": spec.permitted_to(principal),
        }
        for spec in _reachable(principal, name=name, resource=resource)
    ]
    return {"schema_version": CAPABILITIES_SCHEMA_VERSION, "capabilities": described}


def acted_on(
    spec: CapabilitySpec,
    command: Any,
    target: str | int | None,
    asker: Principal | None = None,
    *,
    drawn: bool = False,
) -> Any:
    """The record a call acts on, by its target or its own fields, refused as
    not found where HQ holds none; None for a command about none."""

    if spec.target is not None:
        return spec.target.record(target, drawn=drawn) if target is not None else None
    if spec.addressed is None:
        return None
    if (found := spec.addressed.record(dict(_spelled(_fields_of(command) or {})), asker)) is None:
        raise RecordNotFound(spec.addressed.missing)
    return found


def execute_capability(
    name: str,
    payload: dict[str, Any],
    *,
    principal: Principal,
    target: str | int | None = None,
    expected_updated_at: str | None = None,
) -> dict[str, Any]:
    """Validate JSON and execute one allowlisted application capability."""

    return run_capability(
        name, payload, principal=principal, target=target, expected_updated_at=expected_updated_at
    ).answer


@with_config(ConfigDict(extra="allow"))
class Performed(TypedDict):
    """A capability that ran, as its runner answers: ``ok``, beside what its command answers."""

    ok: Literal[True]


def first_answer(principal: Principal, key: str) -> dict[str, Any] | None:
    """What ``principal``'s call under retry ``key`` was answered when it ran, or None while it has none."""

    answer = idempotency.answered(actor=agent_subject(principal), key=key)
    if answer is not None and showing_demo():
        # Its words were kept as they were said when it ran, by the real names.
        return {name: value for name, value in answer.items() if name != "message"}
    return answer


class Ran(NamedTuple):
    """A capability's answer, and whether it is the first answer to its retry key, replayed."""

    answer: dict[str, Any]
    replayed: bool = False


def run_capability(
    name: str,
    payload: dict[str, Any],
    *,
    principal: Principal,
    target: str | int | None = None,
    expected_updated_at: str | None = None,
    idempotency_key: str | None = None,
    key_in_payload: bool = True,
    instance: str | None = None,
) -> Ran:
    """Run one capability: the one place a retry key is read, required and kept.

    ``execute_capability`` is this with the answer alone, the signature
    ``hq_sdk`` publishes. A door with no place beside the payload sends the key
    as its ``idempotency_key``; the API's header says ``key_in_payload=False``.
    ``instance`` is the workflow instance the call is the press of
    (``call_envelope.InstanceName``), None where it names none.
    """

    # Its checks (authority, shape, consent) share one projection; its
    # transaction reads in one of its own (``serialized_reads``).
    with (
        span(f"capability {name}", **{"hq.capability": name, "hq.interface": principal.interface}),
        stored_values() as demo,
        shared_until_written(),
    ):
        ran = _named_run(
            name,
            payload,
            principal=principal,
            target=target,
            expected_updated_at=expected_updated_at,
            idempotency_key=idempotency_key,
            key_in_payload=key_in_payload,
            instance=instance,
        )
        failed = refused(ran.answer)
        note(
            **{"hq.ok": not failed, "hq.replayed": ran.replayed},
            **({"error.type": refusal_of(ran.answer).code} if failed else {}),
        )
        if demo is not None and (demo.told or ran.replayed):
            return Ran(_said_in_a_demo(name, ran.answer), ran.replayed)
        return ran


def private_in_command(name: str) -> Callable[[str], Kind | None] | None:
    """What stands in for each value a call of the capability ``name`` sends,
    or a read of its record says, by its field: what the record's model keeps
    as private, and each name the read makes of one (``label``, ``asset_name``).
    None where the record keeps nothing private."""

    spec = capability_spec(name)
    if spec is None:
        return None
    if spec.keeps is not None and spec.keeps.shape is not None:
        return private_in(spec.keeps.shape).get
    resource = resource_registry().get(spec.subject_resource or "")
    model = resource.search.model if resource is not None and resource.search is not None else None
    if model is None or not (kinds := private_in(model)):
        return None
    columns = {field.name for field in model._meta.concrete_fields}

    def kind_of(field: str) -> Kind | None:
        if (kind := kinds.get(field)) is not None:
            return replace(kind, scaled="")
        made = field not in columns and field.removesuffix("_label") not in columns
        return NAME if made and field.rsplit("_", maxsplit=1)[-1] in ("name", "label", "title") else None

    return kind_of


def _said_in_a_demo(name: str, answer: dict[str, Any]) -> dict[str, Any]:
    """A command's answer without its words, which it made knowing private
    values as stored: the command's own title where it ran, its code where it
    was refused."""

    if refused(answer):
        return {**refuse(refusal_of(dict(answer)).code, "HQ refused this. Turn demo data off to read why.")}
    spec = capability_spec(name)
    return {**answer, "message": spec.title} if spec is not None and answer.get("message") else answer


def _named_run(
    name: str,
    payload: dict[str, Any],
    *,
    principal: Principal,
    target: str | int | None,
    expected_updated_at: str | None,
    idempotency_key: str | None,
    key_in_payload: bool,
    instance: str | None,
) -> Ran:
    spec = capability_spec(name)
    if spec is None:
        return Ran(
            refuse(
                Code.UNKNOWN_CAPABILITY,
                f"Unknown capability {name!r}. describe_capabilities lists the ones you may run.",
                {"next": next_call("describe_capabilities")},
            )
        )
    try:
        return _authorized_run(
            spec,
            payload,
            principal=principal,
            target=target,
            expected_updated_at=expected_updated_at,
            sent_key=idempotency_key,
            key_in_payload=key_in_payload,
            instance=instance,
        )
    except idempotency.InvalidIdempotencyKey as exc:
        return Ran(refuse(Code.INVALID_IDEMPOTENCY_KEY, exc.reason))
    except UndeclaredRefusal:
        raise
    except Exception as exc:  # noqa: BLE001 - every other failure is answered in the one refusal shape
        return Ran(adapter_refusal(name, exc, principal=principal))


def adapter_refusal(name: str, exc: Exception, *, principal: Principal | None) -> dict[str, Any]:
    """What an adapter answers for ``exc``, raised running ``name``: a code, and only HQ's own words.

    The one policy every adapter applies to an exception it caught, a
    capability's and an MCP tool's alike (``refusal_status.refusal_of``).
    """

    return refusal_of(exc, name=name, principal=principal).answer()


def _authorized_run(
    spec: CapabilitySpec,
    payload: dict[str, Any],
    *,
    principal: Principal,
    target: str | int | None,
    expected_updated_at: str | None,
    sent_key: str | None,
    key_in_payload: bool,
    instance: str | None = None,
) -> Ran:
    """Check authority, the target, the retry key, shape and consent, then run once under the caller's key."""

    # The one order every command is refused in. First whether the caller may
    # run it at all, its authority and the operator's rule for it, so one who
    # may not learns nothing of what it named. Then the call's shape. Then the
    # record it names, and only of one HQ holds, whether HQ can act on it now
    # (``needs``): both as the call is held and as it runs.
    permit(spec, principal)
    refused = _target_refusal(spec, target, expected_updated_at, instance)
    if refused is not None:
        return Ran(refused)
    if (hidden := _would_store_stand_ins(spec, "" if target is None else str(target))) is not None:
        return Ran({**hidden.answer()})
    key, payload = _retry_key(spec, payload, sent_key, key_in_payload=key_in_payload)
    if not key and key_required(spec.effect, principal):
        # A retry of a change sent without a key could act twice.
        where = f"payload.{IDEMPOTENCY_FIELD}" if key_in_payload else f"{IDEMPOTENCY_HEADER} header"
        return Ran(
            refuse(
                Code.IDEMPOTENCY_KEY_REQUIRED,
                f"A capability that changes something needs an idempotency key. Send a new {where}, "
                "and the same one when you retry this change.",
                {"field": where.removesuffix(" header")},
            )
        )
    command = validate_command(spec, payload, target)
    principal.require(*(needed for flag, needed in spec.also_takes.items() if getattr(command, flag)))
    # A retry of a call that ran is answered as it was, whatever its record and
    # its workflow's instance say since: the call may be what moved them. A
    # held request has acted on nothing, so it is answered afresh each time.
    actor = agent_subject(principal)
    asked_as = {"command": payload, "target": target, "expected_updated_at": expected_updated_at}
    request = idempotency.request_fingerprint(spec.name, asked_as)
    try:
        if key and (first := idempotency.answered(actor=actor, key=key, request_sha256=request)) is not None:
            return Ran(first, replayed=True)
    except idempotency.IdempotencyConflict as exc:
        return Ran(refuse(Code.IDEMPOTENCY_CONFLICT, exc.reason))

    def filed() -> Flow | None:
        return filed_for(spec.name, named_by(spec, command, target), principal, instance or "")

    consented = _consent(spec, payload, command, target, principal, filed, {key: request} if key else {})
    if not isinstance(consented, Consented):
        return Ran({**consented})

    asked = spec.asks(command) if spec.asks is not None else None

    def act() -> dict[str, Any]:
        return _run(
            spec,
            command,
            consented=consented,
            target=target,
            expected_updated_at=expected_updated_at,
            sent=frozenset(payload),
            asked=asked,
        )

    # Every capability is one transaction, holding the write lock only from
    # its first write, and one projection until then, so nothing it reads or
    # derives first holds a writer back or is derived twice.
    if not key:
        return Ran(serialized_reads(act))
    try:
        return serialized_reads(
            lambda: Ran(*idempotency.execute_once(actor=actor, key=key, request_sha256=request, operation=act))
        )
    except idempotency.IdempotencyConflict as exc:
        return Ran(refuse(Code.IDEMPOTENCY_CONFLICT, exc.reason))


def key_required(effect: Effect, principal: Principal) -> bool:
    """Whether ``principal`` must send a retry key to run a capability of ``effect``: a change, from any door but the shell's.

    A token's client retries what a lost connection left unanswered, and a
    browser resends a form (``web_writes``). An allowlist of the one door not
    asked, so a door added later is asked, as ``INTERACTIVE_INTERFACES`` is
    built the safe way round.
    """

    return effect.changes and principal.interface not in KEYLESS_INTERFACES


# Not asked for a key: the host's shell, where a person runs a command once, by hand.
KEYLESS_INTERFACES = frozenset({CLI_INTERFACE})


def _retry_key(
    spec: CapabilitySpec, payload: dict[str, Any], sent: str | None, *, key_in_payload: bool
) -> tuple[str, dict[str, Any]]:
    """``(key, payload)``: the caller's retry key, and the payload its command reads.

    A call's key arrives one way: beside the payload (``sent``), or, where none
    is and the door takes one there, in it. A key in the payload otherwise, or
    of a read, is a field the command does not have. No command sees the key:
    a retry is this runner's to answer.
    """

    if not spec.effect.changes or not isinstance(payload, dict):
        return "", payload
    if sent is not None or not key_in_payload or IDEMPOTENCY_FIELD not in payload:
        return ("" if sent is None else _valid_key(sent)), payload
    # A payload's key is judged whenever the field is there: a null is a key
    # of the wrong shape, as the document declares it, never a key left out.
    key = _valid_key(payload[IDEMPOTENCY_FIELD])
    return key, {name: value for name, value in payload.items() if name != IDEMPOTENCY_FIELD}


def _valid_key(given: object) -> str:
    """``given`` as a retry key; raises ``InvalidIdempotencyKey`` for any other value.

    A key sent empty is a key of the wrong shape, as the API document declares
    it, never a key left out: a door whose form posts the field empty leaves it
    out itself (``web_writes._call_key``).
    """

    if not isinstance(given, str):
        raise idempotency.InvalidIdempotencyKey(idempotency.KEY_SHAPE)
    return idempotency.validate_key(given)


def _target_refusal(
    spec: CapabilitySpec, target: str | int | None, expected_updated_at: str | None, instance: str | None = None
) -> dict[str, Any] | None:
    """The error for a target the capability requires and lacks or refuses, or for what the call carries.

    The one read of every door's target and stale-write token (``read_call``).
    Whether a target belongs is the capability's alone, so it is asked here
    rather than of the envelope, whose schema every capability shares.
    """

    if spec.target and target is None:
        return refuse(
            Code.TARGET_REQUIRED,
            f"{spec.name} requires a target: send the record it acts on as target.",
            {"field": "target"},
        )
    if not spec.target and target is not None:
        return refuse(
            Code.TARGET_NOT_ALLOWED,
            f"{spec.name} does not accept a target: send the call without one.",
            {"field": "target"},
        )
    sent = {"target": target, "expected_updated_at": expected_updated_at, "instance": instance}
    call = read_call(spec, {field: value for field, value in sent.items() if value is not None})
    return call.answer() if isinstance(call, Refusal) else None


def validate_command(
    spec: CapabilitySpec, payload: dict[str, Any], target: str | int | None = None, *, drawn: bool = False
) -> Any:
    """The command ``payload`` becomes: what runs, and so what policy judges.

    A write that keeps what it is not sent of its record (``Kept``), the one
    ``target`` names or a single-row record's, is that record with
    ``payload`` laid over it, validated whole, so a rule that reads two
    fields reads them as the record will hold them.
    """

    kept = spec.keeps
    if kept is not None and spec.target is None:
        payload = {**kept.read(), **payload}
    elif kept is not None and spec.target is not None and target is not None:
        payload = {**kept.read(spec.target.record(target, drawn=drawn)), **payload}
    # Read as JSON in strict mode, the form every door's payload holds: the
    # published schema's types are the only ones taken, so ``0`` is never
    # false nor ``"3"`` a number, and a day or a UUID is its text.
    return command_adapter(spec.command_type).validate_json(to_json(_one_number(payload)), strict=True)


def _one_number(value: Any) -> Any:
    """``value`` with each whole float as the integer JSON Schema reads it as.

    JSON has one number type, and the schema calls ``2.0`` an integer, where a
    strict read takes only ``2``.
    """

    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {key: _one_number(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_one_number(item) for item in value]
    return value


# What a declaration write the consent does not admit is refused with.
NEEDS_APPROVAL: Final = (
    "This change needs approval. Ask for it through the API or MCP, then approve it in HQ in the browser."
)


@final
class Consented(Sealed):
    """What the capability runner decided for one run, which every declaration write asks (``sealing``).

    A declaration writer takes this in place of a principal and asks it for the
    kind it writes (``Consent.require``), so no gated declaration is written
    without a person's consent, whichever handler writes it. Only ``_consent``
    and ``execute_approved`` make one, and who acts and who approved are read
    from it alone.
    """

    __slots__ = ()


@dataclass(frozen=True, slots=True)
class Consent:
    """What a ``Consented`` carries: who acts, whether a person approved the
    run, and the workflow instance HQ found the call is the press of
    (``instances.filed_for``), which the work it starts is a step of."""

    principal: Principal
    approved: bool = False
    filed: Flow | None = None

    def admits(self, kind: str) -> bool:
        """Whether this run may write a declaration of ``kind``.

        The one place the rule lives. The hold judges a run by the kind its
        command names; this judges the kind actually written, so a write of a
        kind the command never named is refused all the same.
        """

        provider = PROVIDERS.get(kind)
        if provider is None or not kind_waits(provider, self.principal):
            return True
        return self.approved or is_interactive(self.principal) or bool(self.principal.approved_by)

    def require(self, kind: str) -> None:
        """Refuse a write of ``kind`` this run may not make (``admits``)."""

        if not self.admits(kind):
            raise PolicyError(NEEDS_APPROVAL)


_seal, consent = sealer(Consented, Consent)


def _consent(
    spec: CapabilitySpec,
    payload: dict[str, Any],
    command: Any,
    target: str | int | None,
    principal: Principal,
    filed: Callable[[], Flow | None],
    asked_under: Mapping[str, str],
) -> HeldCall | RefusalEnvelope | Consented:
    """A held request's answer, its refusal where its command would refuse it now, or the consent to run as.

    Asked last, after authority and shape, so only a valid request becomes a
    decision a person has to read. Judged on the validated command, never the
    payload: validation coerces (``1`` is ``True``), and a rule read off the
    payload would let a coercible spelling past it.
    """

    decision = decide(spec, principal, command, target)
    # A deny set since ``permit`` asked waits for a person as an approval does.
    if decision.rule != Rule.ALLOW:
        held = hold_for_approval(
            spec, payload, command, target, principal=principal, filed=filed, asked_under=asked_under
        )
        if held is not None:
            return held
    if decision.overrides_a_hold:
        # Standing policy is the consent; carried where consent travels.
        return _seal(Consent(replace(principal, approved_by=decision.source), filed=filed()))
    return _seal(Consent(principal, filed=filed()))


# What the act of a write that recorded no row of its own is filed under.
CAPABILITY_AUDIT_TYPE = "Capability"


def _run(
    spec: CapabilitySpec,
    command: Any,
    *,
    consented: Consented,
    target: str | int | None,
    expected_updated_at: str | None,
    sent: frozenset[str],
    asked: Any = None,
) -> dict[str, Any]:
    """Bind the target and run the handler, in one place.

    Every audit event the handler records names the caller and the capability,
    and a command that names a connection attributes them to it too. What
    the runner hands beside the command goes only to a handler that declares
    it (``CapabilitySpec.takes``).
    """

    # The decision every press of it was drawn by, asked again of the call
    # itself, so access or state that changed since the page drew refuses it.
    principal = consent(consented).principal
    current = acted_on(spec, command, target, principal)
    if (refused := refused_now(spec, named_by(spec, command, target), principal, command)) is not None:
        return {**refused.answer()}
    given = {
        "principal": principal,
        CONSENT_KEYWORD: consented,
        SENT_KEYWORD: sent,
        ASKED_KEYWORD: asked,
    }
    if spec.change is not None and CHANGE_KEYWORD in spec.takes:
        # Worked out from the record, which it is handed in place of.
        acted = {CHANGE_KEYWORD: spec.change(command, current)}
    else:
        acted = {CURRENT: current} if current is not None else {}
    arguments = acted | {keyword: given[keyword] for keyword in spec.takes & given.keys()}
    with (
        bindings.audit_operation(operation=spec.name, principal=principal),
        audit_connection(getattr(command, "connection_ref", "") or ""),
        tallied() as written,
        ringing() as rung,
    ):
        try:
            with read_at(current, expected_updated_at):
                # ast-grep-ignore: capability-handler-run-by-the-runner
                result = spec.handler(command, **arguments)
        except StaleRecord as exc:
            if spec.target is None:
                raise
            raise StaleRecord(f"That {spec.target.noun} changed after it was read.") from exc
        except PolicyError as said:
            # What it needs was met as it began. Asked again, a record that
            # moved since says so; met still, nothing it declares says this. A
            # field that names nothing HQ has is the call's own, answered as not found.
            if settings.SEVERINO_STRICT_READS:
                with suppress(HostRefusal), projection_scope(apart=True):
                    if refused_now(spec, named_by(spec, command, target), principal, command) is None:
                        raise UndeclaredRefusal(f"{spec.name} refuses for what it does not declare: {said}") from said
            raise
        if spec.effect.changes and not written:
            # A write whose handler recorded no row still leaves its act: what
            # ran, under the row's operation, and how it ended. An ask for a
            # reading is filed with the other read requests.
            asks = spec.effect is Effect.READ_REQUEST
            filed_under = history.read_request_type() if asks else CAPABILITY_AUDIT_TYPE
            message = str(result.get("message") or "")
            work_ended(None, Outcome(message, ok=result.get("ok", True), filed_under=filed_under))
        # A press that ran settles every other request held for it in the
        # same workflow instance: its work is what they asked.
        overtake(spec.name, command, consent(consented).filed, result, by=principal)
        if spec.effect.changes:
            # Every write a person or credential makes passes here, so this is
            # the one place that starts the controller at once rather than at
            # the next minute's ask; whether a pass is due is still
            # `pass_due`'s alone, asked on the doorbell's thread so the request
            # pays for none of it.
            rung.add("controller")
    if Capability.GOVERN_AGENTS in spec.required_capabilities:
        # Every brake a person sets on an agent is such a capability, so a
        # stream held back an event while its agent was refused hears of it
        # here, once the change commits, however many brakes there are.
        agent_registry.standing_changed()
    return dict(result)


def execute_approved(approved: Approved, *, asked_under: Mapping[str, str] = frozendict()) -> dict[str, Any]:
    """Run the change a person has just approved, held payload and all, its
    answer kept for a retry of each key it was asked under.

    The approval gate is not consulted again: the ``Approved`` only a
    person's approval makes is its proof, and ``approval`` refuses anything
    else. Raises rather than answering in an adapter's error shape, so the
    person's page reports it and the transaction keeps the request.
    """

    change = approval(approved)
    consented = _seal(Consent(change.acting, approved=True, filed=change.filed))
    result = _run(
        change.spec,
        change.command,
        consented=consented,
        target=change.target,
        expected_updated_at=None,
        sent=change.sent,
    )
    for key, request in asked_under.items():
        idempotency.keep(actor=agent_subject(change.acting), key=key, request_sha256=request, response=result)
    return result
