"""Typed provider declarations: emit once, derive every adapter contract."""

import logging
import os
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from functools import cache, lru_cache
from typing import Any, Literal

from pydantic import BaseModel

from hq.platform.application.json_schemas import json_schema
from hq.platform.application.labels import human_label
from hq.platform.application.record_errors import Sentence, worded
from hq.platform.application.switched_on import SwitchedOn, held
from hq.platform.core.digests import digest
lazy from hq.platform.application.default_hold import needs_approval
lazy from hq.platform.application.entity_links import page_url
lazy from hq.platform.application.plugins import import_reference
lazy from hq.platform.application.references import Kind

from .connection_kinds import CONNECTION_CREDENTIALS, CONNECTION_LABELS, LOGS_IN, unread_with
from .observations import OBSERVATIONS
from .observations.contract import ObservationRecord, Reader, ReadingPart, member_names
from .permissions import Permission
from .provider_adapters import DECLARATIONS
from .provider_spec import (
    SERVICE_FACETS,
    ControllerCapabilityRegistry,
    ControllerProviderCapability,
    ProviderResolutionContext,
    ProviderSpec,
    ReadoutRow,
    adapter,
    expiry_phrase,
)

logger = logging.getLogger("severino.providers")


def service_facets() -> tuple[tuple[str, str], ...]:
    """The facets to render, in catalog order.

    A facet nothing supplies is a gap in HQ, not in the service, and a column
    with nothing in it tells the operator to go fix something they cannot. So a
    facet may be declared ahead of the provider that fills it and stays
    invisible until that provider is registered. A reading fills a facet as a
    declaration does, so either supplies it.
    """

    supplyable = {
        *(provider.facet for provider in PROVIDERS.values() if provider.facet),
        *(spec.facet for spec in OBSERVATIONS.values() if spec.facet),
    }
    return tuple((facet, label) for facet, label in SERVICE_FACETS if facet in supplyable)

    # No operating system field: the tailnet reports `os` for every device.


def registry_label(kind: str) -> str:
    """What a resource or reading kind is called: its declared label, else,
    for a stored kind nothing declares any more, its identifier in words."""

    if kind in PROVIDERS:
        return PROVIDERS[kind].label
    if kind in OBSERVATIONS:
        return OBSERVATIONS[kind].label
    return human_label(kind)


def operator_label(kind: str) -> str:
    """Who answers for a kind's readings, named as the connection they are
    read through; the kind's label where no connection names it, and "" for a
    kind nothing declares."""

    spec = PROVIDERS.get(kind)
    if spec is None:
        return ""
    return CONNECTION_LABELS[spec.connection_providers[0]] if spec.connection_providers else spec.label


def edge_operator(kind: str) -> str:
    """Who a record of ``kind`` puts in front of a name, as its traffic knows them."""

    spec = PROVIDERS.get(kind)
    return (spec.edge if spec is not None else "") or operator_label(kind)


def _registry() -> dict[str, ProviderSpec]:
    registry: dict[str, ProviderSpec] = {}
    for definition in DECLARATIONS:
        if definition.kind in registry:
            raise ValueError(f"Two modules name {definition.kind!r}.")
        if (definition.record is not None) + (definition.kind in OBSERVATIONS) != definition.sweeps:
            raise ValueError(
                f"{definition.kind!r} names one record when a sweep reads it, its own or its reading's, and none otherwise."
            )
        registry[definition.kind] = definition
    return registry


# Every kind any admitted module declares, in admission order. Derived, so a
# provider joins by being admitted and nothing here names it.
PROVIDERS: dict[str, ProviderSpec] = _registry()


def observed(kind: str) -> bool:
    """Whether anything reads ``kind``: it is a reading, or a declaration a
    sweep reads back (``ProviderSpec.sweeps``). A kind nothing declares is not."""

    spec = PROVIDERS.get(kind)
    return kind in OBSERVATIONS or (spec is not None and spec.sweeps)


def unswept(kind: str) -> bool:
    """Whether HQ declares ``kind`` and nothing sweeps it, so it can never be
    behind a sweep. A kind HQ does not declare is read by whatever brings it."""

    spec = PROVIDERS.get(kind)
    return spec is not None and not spec.sweeps


def resource_home(resource: Any) -> str:
    """The URL of the page a resource lives on."""
    provider = PROVIDERS.get(resource.kind)
    home = provider.home if provider is not None else None
    if isinstance(home, str):
        home = import_reference(home)
    return (home(resource) if home else "") or page_url(Kind.RESOURCE, resource.key)


def spec_withheld(kind: str) -> bool:
    """Whether generic surfaces must not show a declaration's spec (``ProviderSpec.withheld``)."""

    provider = PROVIDERS.get(kind)
    return provider is not None and provider.withheld


def shown_spec(kind: str, spec: dict[str, Any]) -> dict[str, Any]:
    """A spec as a generic surface may show it: whole, or nothing of a withheld kind."""

    return {} if spec_withheld(kind) else spec


def readout_rows(resource: Any) -> tuple[ReadoutRow, ...]:
    """``(label, desired, observed)`` as the resource's provider describes it."""

    provider = PROVIDERS.get(resource.kind)
    if provider is None:
        return ()
    try:
        held = last_reported(resource) if provider.status_type else resource.status or {}
        rows = provider.readout(resource.spec, held) if provider.readout else ()
        if not provider.expires:
            return tuple(rows)
        expires = import_reference(provider.expires)(resource)
        return (*rows, ReadoutRow("Expiry", "", expiry_phrase(expires) if expires else ""))
    except KeyError, TypeError, ValueError:
        return ()


def observed_by_sweep(kind: str) -> bool:
    """Whether a sweep's record is what ``kind`` was last observed holding,
    rather than its reconcile's report: the one rule of who writes
    ``ManagedResource.status``."""

    provider = PROVIDERS.get(kind)
    return provider is not None and provider.sweeps


def observation(kind: str, spec: dict[str, Any], record: Mapping[str, Any]) -> dict[str, Any]:
    """What a sweep keeps as ``status`` of a record it read: the spec the
    record reproduces, and the fields its kind keeps (``kept_fields``)."""

    kept = PROVIDERS[kind].kept_fields
    return {**spec, **{name: record[name] for name in kept if name in record}}


def observed_spec(resource: Any) -> dict[str, Any] | None:
    """The spec ``resource``'s last observation reproduces, or None for a kind
    no sweep reads or one not seen yet. Its ``status``'s shape: a ValueError
    or TypeError for a value its kind's observer could not have written."""

    if not isinstance(resource.status, dict):
        raise TypeError("An observation is a JSON object.")
    if not resource.status or not observed_by_sweep(resource.kind):
        return None
    provider = PROVIDERS[resource.kind]
    spec = {name: value for name, value in resource.status.items() if name not in provider.kept_fields}
    if unknown := sorted(set(spec) - set(getattr(provider.spec_type, "model_fields", ()))):
        raise ValueError(f"A {resource.kind} observation holds {', '.join(unknown)}, which its spec does not.")
    return spec


def reported[S: BaseModel](resource: Any, status_type: type[S]) -> S:
    """What ``resource``'s last apply reported, read through the type its kind
    declares (``ProviderSpec.status_type``): a ValueError for a status that
    type refuses, a TypeError for a reader that names another."""

    if PROVIDERS[resource.kind].status_type is not status_type:
        raise TypeError(f"A {resource.kind} status is not a {status_type.__name__}.")
    return status_type.model_validate(resource.status)


def last_reported(resource: Any) -> BaseModel | None:
    """What ``resource``'s last apply reported (``reported``), or None before
    the first and for a kind that reports none."""

    provider = PROVIDERS.get(resource.kind)
    if provider is None or provider.status_type is None or not resource.status:
        return None
    return reported(resource, provider.status_type)


def stored_status(resource: Any) -> BaseModel | dict[str, Any] | None:
    """``ManagedResource.status`` read through its kind's shape: what its apply
    reported (``last_reported``), else what its sweep observed (``observed_spec``)."""

    return last_reported(resource) or observed_spec(resource)


def read_record[T](kind: str, record: ObservationRecord, read: Callable[[dict[str, Any]], T]) -> T | None:
    """What ``read`` makes of the spec a swept record reproduces (``read_spec``),
    or None when its provider cannot read the record."""

    spec = record_spec(kind, record)
    return None if spec is None else read_spec(kind, spec, read)


def reported_asks(kind: str) -> dict[str, Any]:
    """What every declaration of ``kind`` asks of its reported fields
    (``ProviderSpec.reported_fields``): each one's default, since what is
    there is the thing's own account and never a setting anyone writes down."""

    provider = PROVIDERS[kind]
    fields = provider.spec_type.model_fields
    return {name: fields[name].default for name in provider.reported_fields}


def record_spec(kind: str, record: ObservationRecord) -> dict[str, Any] | None:
    """The spec a swept record reproduces (``ProviderSpec.record_spec``), or None."""

    provider = PROVIDERS.get(kind)
    return None if provider is None else provider.record_spec(record)


def read_spec[T](kind: str, spec: Mapping[str, Any], read: Callable[[dict[str, Any]], T]) -> T | None:
    """What ``read`` makes of a declared spec through its provider's hooks, or
    None when they cannot read it.

    The one place a hook's failure on a declaration is caught. validate_spec
    holds every spec on write, so a spec its own provider cannot read is a
    defect in one of the two, and it is logged; leaving the declaration out of
    a page hides it from everything that reads it.
    """

    try:
        return read(dict(spec))
    except (KeyError, TypeError, ValueError) as error:
        logger.warning(
            "A %s spec is one its provider cannot read: %r",
            kind,
            error,
            extra={"event": "providers.spec.unreadable", "kind": kind},
        )
        return None


@dataclass(frozen=True, slots=True)
class Read:
    """One thing a provider reads: a reading, a resource kind a sweep reads
    back, or the parts of another provider's kind."""

    kind: str
    label: str
    source: Literal["reading", "resource", "part"]
    by: Reader = "controller"
    # What the read requires: a reading's own, or its part's.
    permissions: tuple[Permission, ...] = ()
    # The name of the part of another provider's kind it reads; empty for a whole kind.
    part: str = ""


def provider_reads() -> Mapping[str, tuple[Read, ...]]:
    """Everything each provider reads, by provider, for the sections enabled now."""

    return reads_with(held())


@cache
def reads_with(on: SwitchedOn) -> Mapping[str, tuple[Read, ...]]:
    """Everything each provider reads, by provider, with the menu groups ``on``
    enabled: the one index of what reads what, from the declarations alone."""

    unread = unread_with(on)
    found: dict[str, list[Read]] = {}
    for kind, reading in OBSERVATIONS.items():
        if reading.provider is None or kind in unread:
            continue
        found.setdefault(reading.provider, []).append(
            Read(kind, reading.label, "reading", reading.read_by, tuple(reading.requires))
        )
    for kind, spec in PROVIDERS.items():
        if kind in unread:
            continue
        # A part names its credential when it is not the kind's own.
        by_provider: dict[str, list[ReadingPart]] = {provider: [] for provider in spec.connection_providers}
        for part in spec.parts:
            for provider in (part.provider,) if part.provider else spec.connection_providers:
                by_provider.setdefault(provider, []).append(part)
        for provider, parts in by_provider.items():
            needs = tuple(dict.fromkeys((*spec.requires, *(name for part in parts for name in part.requires))))
            if provider not in spec.connection_providers:
                found.setdefault(provider, []).extend(
                    Read(kind, part.label, "part", permissions=part.requires, part=part.name) for part in parts
                )
            elif spec.sweeps:
                found.setdefault(provider, []).append(Read(kind, spec.label, "resource", permissions=needs))
    return frozendict({provider: tuple(reads) for provider, reads in found.items()})


def keyless_reads() -> Mapping[str, tuple[Read, ...]]:
    """Each connection HQ reaches with no credential, and what comes through
    it: the readings taken on HQ's clock or when a page opens, never a sweep."""

    return frozendict(
        {
            provider: through
            for provider, reads in provider_reads().items()
            if provider not in CONNECTION_CREDENTIALS
            and (
                through := tuple(
                    read
                    for read in reads
                    if read.source == "reading" and (read.by == "hq" or OBSERVATIONS[read.kind].on_open)
                )
            )
        }
    )


# Every kind HQ stores a controller's snapshot of, as a resource or a
# reading. A snapshot of any other kind is from a reading since removed, and
# the sweep deletes it (``inventory.record_inventory``).
STORED_KINDS: frozenset[str] = frozenset({*PROVIDERS, *OBSERVATIONS})


def record_type(kind: str) -> type[ObservationRecord] | None:
    """The schema of ``kind``'s records, whichever declaration names it: a
    reading's, or a kind's HQ manages. None for a kind no sweep reads."""

    spec = OBSERVATIONS.get(kind) or PROVIDERS.get(kind)
    return spec.record if spec is not None else None


def _kinds_by_record() -> dict[type[ObservationRecord], str]:
    """Each record class's one kind, so a reader names the class alone."""

    found: dict[type[ObservationRecord], str] = {}
    for kind in sorted(STORED_KINDS):
        if (record := record_type(kind)) is not None and found.setdefault(record, kind) != kind:
            raise ValueError(f"{record.__name__} is the record of {found[record]!r} and of {kind!r}.")
    return found


KIND_OF_RECORD: Mapping[type[ObservationRecord], str] = frozendict(_kinds_by_record())


def record_fingerprint(kind: str, declared: Collection[str]) -> str:
    """What a stored record of the kind may hold: its schema, and which of
    its names the bridge's door keeps as the contract's own (``declared``).

    A release that moves it changed what the records HQ holds were let
    through as, so the boot asks for the kind to be read again.
    """

    schema = json_schema(record_type(kind))
    parts = (OBSERVATIONS.get(kind) or PROVIDERS[kind]).parts
    names = {*member_names(schema), *(part.name for part in parts)}
    return digest({"schema": schema, "declared": sorted(names & set(declared))})


def logging_in(observations: Mapping[str, Any], providers: Iterable[ProviderSpec[Any]]) -> frozenset[str]:
    """The kinds read by logging in to one machine, the only ones whose reader
    the controller lets open a shell."""

    through = {spec.kind: {*spec.connection_providers} for spec in providers}
    through |= {kind: {spec.provider} for kind, spec in observations.items()}
    return frozenset(kind for kind, via in through.items() if via & LOGS_IN)


def unattributed_kinds(observations: Mapping[str, Any], providers: Iterable[ProviderSpec[Any]]) -> list[str]:
    """Kinds read by logging in whose records do not name their connection:
    HQ holds one per machine, so no two may share a reading."""

    providers = tuple(providers)
    records = {spec.kind: spec.record for spec in (*providers, *observations.values()) if spec.record is not None}
    return sorted(
        kind
        for kind in logging_in(observations, providers) & records.keys()
        if (named := records[kind].model_fields.get("connection_ref")) is None or not named.is_required()
    )


# Every kind read by logging in to a machine.
LOGGING_IN = logging_in(OBSERVATIONS, PROVIDERS.values())


if _unattributed := unattributed_kinds(OBSERVATIONS, PROVIDERS.values()):
    raise ValueError(
        f"Types read through a connection of their own must name connection_ref: {', '.join(_unattributed)}."
    )


@lru_cache(maxsize=1)
def controller_capability_registry() -> ControllerCapabilityRegistry:
    """What the controller may do, assembled from the providers themselves.

    A provider knows whether the controller can converge it, whether it should
    do so unprompted, and why not when not; those are properties of the thing,
    not of a deployment.
    """

    missing = sorted(kind for kind, provider in PROVIDERS.items() if not provider.actions)
    if missing:
        raise ValueError("Every connection type must say what HQ may do to it. Missing: " + ", ".join(missing))
    return ControllerCapabilityRegistry(
        schema_version=1,
        capabilities={
            kind: ControllerProviderCapability(actions=dict(provider.actions)) for kind, provider in PROVIDERS.items()
        },
    )


def controller_id() -> str:
    """Which controller this deployment runs.

    An identity of one installation, so it arrives from the environment rather than
    the committed contract. A sweep files its findings under it, so it falls back
    to the machine's own name, which both processes that ask share on the host
    network, where a placeholder would put every container on a host called
    "controller".
    """

    return os.environ.get("HQ_CONTROLLER_ID", "").strip() or os.uname().nodename


def controller_capabilities() -> dict[str, Any]:
    """Return the one validated, JSON-safe controller contract."""

    contract = controller_capability_registry().model_dump(mode="json")
    contract["controller_id"] = controller_id()
    return contract


def enabled_controller_actions(*, automatic_only: bool = False) -> tuple[tuple[str, str], ...]:
    registry = controller_capability_registry()
    return tuple(
        sorted(
            (kind, action)
            for kind, capability in registry.capabilities.items()
            for action, policy in capability.actions.items()
            if policy.mode == "apply" and (policy.automatic or not automatic_only)
        )
    )


def controller_action_policy(kind: str, action: str) -> tuple[bool, Sentence]:
    """Whether the controller may run ``action`` on a ``kind``, and why, as a refusal may say it."""

    capability = controller_capability_registry().capabilities.get(kind)
    policy = capability.actions.get(action) if capability else None
    if not policy:
        return False, worded("HQ does not do that to this type of record.")
    if policy.mode != "apply":
        return False, policy.why_locked()
    return True, worded("HQ can run this action.")


def describe_providers() -> dict[str, Any]:
    capabilities = controller_capabilities()["capabilities"]
    return {
        "schema_version": 1,
        "controller": {
            "id": controller_capabilities()["controller_id"],
            "capabilities": capabilities,
        },
        "providers": [
            {
                "kind": provider.kind,
                "label": provider.label,
                "summary": provider.summary,
                "public_effect": provider.public_effect,
                # Said out loud in the contract, so a caller can know before it
                # calls that this kind waits for a person, rather than
                # discovering it from the answer to a change it has already
                # asked for.
                "requires_approval": needs_approval(provider),
                # Part of the contract, not a detail of one page: anything that
                # offers "add a resource" has to know which kinds stand on their
                # own and which only make sense inside something else.
                "created_from": provider.created_from,
                "controller": capabilities[provider.kind],
                "spec_schema": provider.schema(),
            }
            for provider in PROVIDERS.values()
        ],
    }


def stored_spec(resource: Any) -> dict[str, Any]:
    """A resource's ``spec`` as its kind's provider reads it."""

    return validate_spec(resource.kind, resource.spec)


def validate_spec(kind: str, payload: dict[str, Any], *, sent: bool = False) -> dict[str, Any]:
    """``payload`` as a spec of ``kind``, in JSON's types; one a caller ``sent`` is read as strictly as its command."""

    try:
        provider = PROVIDERS[kind]
    except KeyError as exc:
        raise ValueError(f"Unknown record type {kind!r}.") from exc
    validated = provider.validate(payload, sent=sent)
    dumped: dict[str, Any] = adapter(provider.spec_type).dump_python(validated, mode="json")
    return dumped


def resolve_provider_spec(
    kind: str,
    payload: dict[str, Any],
    *,
    context: ProviderResolutionContext,
) -> dict[str, Any]:
    """Validate authored state, resolve references, then validate runtime state."""

    provider = PROVIDERS[kind]
    authored = validate_spec(kind, payload)
    resolved = provider.resolver(authored, context) if provider.resolver else authored
    resolved_type = provider.resolved_type or provider.spec_type
    value: Any = adapter(resolved_type).validate_python(resolved)
    dumped: dict[str, Any] = adapter(resolved_type).dump_python(value, mode="json")
    return dumped
