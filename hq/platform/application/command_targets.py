"""Authorized target choices derived from the canonical resource registry."""

from collections.abc import Collection
from dataclasses import dataclass, replace
from typing import Any

lazy from django.apps import apps

from hq.domains.control_plane.providers import PROVIDERS
from hq.platform.core.errors import UpstreamUnavailable

from .capabilities import CapabilitySpec
from .command_fields import among, named_records, referred
from .command_target import Stored, Target
from .contracts import route_url
from .entity_links import kind_label, named_record
from .field_masks import WHOLE_RECORD
from .integration_specs import ON_ITS_PAGE, STALE_WRITE_KEYWORD, ResourceSpec
from .integrations import held_graph
from .json_schemas import fields
from .labels import any_of, one
from .projection import MAX_PAGE_SIZE, shared_until_written
from .record_errors import RecordNotFound
from .resources import ResourceError, get_resource, list_resource, resource_registry
from .security import AuthorizationError, Capability, Principal
lazy from . import references
lazy from .domains import page_name
lazy from .page_reads import here


@dataclass(frozen=True, slots=True)
class CommandTargetOption:
    value: str
    label: str
    # What type of thing it is, in the words its own pages use; a long list
    # is offered under these.
    group: str = ""


def item_name(item: dict[str, Any]) -> str:
    """What a record read says it is called, or "" where it names nothing."""

    for field in ("name", "title", "label", "item_name", "item"):
        candidate = item.get(field)
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return ""


def _option(item: dict[str, Any], value: str, resource: str, key: str) -> CommandTargetOption:
    kind = item.get("kind")
    label = named_record(resource, value) or item_name(item) or value
    # A choice addressed by its kind (a type of reading) is a type, under
    # none, and so is one whose name already says its type (a connection).
    group = kind_label(kind) if isinstance(kind, str) and kind.strip() and key != "kind" else ""
    return CommandTargetOption(value, label, "" if group.casefold() in label.casefold() else group)


def _notes(resource: ResourceSpec, key: str, values: Collection[str]) -> dict[str, str]:
    """What tells each record from another of its name, by its ``key``, where its
    model says one (``Referable.note``)."""

    model = resource.search.model if resource.search else None
    target = next((each for each in references.targets().values() if each.model is model), None)
    if model is None or target is None or not target.declared.note:
        return {}
    rows = model._default_manager.filter(**{f"{key}__in": values})
    return {str(getattr(row, key)): target.note_of(row) for row in rows}


def capability_target_options(
    spec: CapabilitySpec,
    *,
    principal: Principal,
) -> tuple[CommandTargetOption, ...] | None:
    """List local authorized targets, or ``None`` when the spec is not listable."""

    if (kind := spec.target) is not None and kind.names is not None:
        if not principal.permits(kind.reads or Capability.READ):
            return None
        called = kind.called or str
        offered = tuple(CommandTargetOption(name, called(name)) for name in sorted(kind.names()))
        # One HQ takes by any name (``find=str``) is typed where HQ read none to offer.
        return offered or (None if kind.find is str else ())
    if kind is None or not spec.subject_resource:
        return None
    resource = held_graph().resources.get(spec.subject_resource)
    if isinstance(kind.find, Stored) and resource and resource.listing and not resource.lists_its_records:
        return _stored_options(kind, kind.find) if resource.permitted_to(principal) else None
    return resource_options(
        spec.subject_resource,
        principal=principal,
        query=dict(kind.query),
    )


def _stored_options(kind: Target, find: Stored) -> tuple[CommandTargetOption, ...]:
    """Every row a command's target is found among, for one whose resource
    lists something else (a calendar's days, not its entries)."""

    rows = {str(getattr(row, find.lookup)): row for row in find.rows()}
    called = references.told_apart(
        [("", kind.name_of(row), kind.apart(row) if kind.apart else value) for value, row in rows.items()]
    )
    options = (CommandTargetOption(value, label) for value, label in zip(rows, called, strict=True))
    return tuple(sorted(options, key=lambda option: option.label.casefold()))


def as_here(spec: CapabilitySpec) -> CapabilitySpec:
    """``spec`` in a page's words: its target called only by the kinds of it the install has."""

    kinds = spec.target.kinds if spec.target else ()
    held = tuple(kind for kind in kinds if here((kind,)))
    if spec.target is None or held in ((), kinds):
        return spec
    noun = any_of(PROVIDERS[kind].label for kind in held)
    label = spec.label.replace(one(spec.target.noun), one(noun))
    return replace(spec, target=replace(spec.target, noun=noun), label=label)


def starting_page(spec: CapabilitySpec) -> tuple[str, str] | None:
    """``(label, url)`` of the page a person starts a ``reached_from``
    command from, or ``None`` for one the page of whatever it acts on sends."""

    route = spec.reached_from
    if not route or route == ON_ITS_PAGE:
        return None
    return page_named(route)


def target_page(spec: CapabilitySpec, target: str) -> str:
    """The page of the record ``target`` names, as the resource the command
    acts on files it for search, or "" where it has none or is gone."""

    resource = held_graph().resources.get(spec.subject_resource or "")
    return resource.search.page(target) if resource and resource.search and target else ""


def page_named(route: str) -> tuple[str, str]:
    """``(label, url)`` of the page at ``route``."""

    return page_name(route), route_url(route)


def record_options(
    schema: dict[str, Any], *, principal: Principal
) -> dict[str, tuple[CommandTargetOption, ...] | None]:
    """The records each record-naming field of a command offers, by field.

    A field whose source cannot be listed maps to ``None``, so the form asks
    for the value typed rather than failing the page. One that may name only
    some of its records (``Among``) offers only those.
    """

    offered: dict[str, tuple[CommandTargetOption, ...] | None] = {}
    for name, field in fields(schema).items():
        declared = named_records(field)
        if declared is not None:
            listed = resource_options(declared["resource"], principal=principal, key=declared.get("key", ""))
            if listed is not None and (only := among(field)) is not None:
                listed = tuple(option for option in listed if option.value in only)
            offered[name] = listed
        elif (reference := referred(field)) is not None:
            offered[name] = reference_options(*reference, principal=principal)
    return offered


def reference_options(model: str, field: str, *, principal: Principal) -> tuple[CommandTargetOption, ...]:
    """What one model's reference column offers this caller, under the
    headings the record's own form shows: ``references.choices`` is the one
    list, so the two forms cannot disagree."""

    column = apps.get_model(model)._meta.get_field(field)
    return tuple(
        CommandTargetOption(value, label, heading)
        for heading, group in references.choices(column, principal=principal)
        if isinstance(group, list)
        for value, label in group
    )


def resource_options(
    resource_name: str,
    *,
    principal: Principal,
    query: dict[str, Any] | None = None,
    key: str = "",
) -> tuple[CommandTargetOption, ...] | None:
    """Every record of one resource the caller may read, as choices by ``key``
    (the resource's identifier unless named), or ``None`` when it is not
    listable."""

    resource = held_graph().resources.get(resource_name)
    key = key or (resource.identifier if resource else "") or ""
    if not resource or not resource.listing or not key:
        return None

    query = dict(query or {})
    # A choice list is the whole catalog: a default-sized page would leave
    # every resource past it unselectable.
    query.setdefault("limit", MAX_PAGE_SIZE)

    try:
        # Whole items: an option is named by whichever of its fields names it.
        collection = list_resource(resource.name, query, principal=principal, fields=[WHOLE_RECORD])
    except UpstreamUnavailable, AuthorizationError:
        # The source is down, not configured or not the caller's to read: the
        # value is typed instead of chosen, rather than the page failing.
        return None
    items = {str(item[key]): item for item in collection["items"] if item.get(key) is not None}
    # Names are read once for the whole list, on a page and off one.
    with shared_until_written():
        options = [_option(item, value, resource.name, key) for value, item in items.items()]
    notes = _notes(resource, key, items)
    called = references.told_apart(
        [
            (
                option.group,
                option.label,
                notes.get(value) or str(item.get("summary") or ("" if value.isdecimal() else value)),
            )
            for option, (value, item) in zip(options, items.items(), strict=True)
        ]
    )
    # By type, then name, and those of one name in the order their list holds them.
    named = sorted(zip(options, called, strict=True), key=lambda pair: (pair[0].group, pair[0].label.casefold()))
    return tuple(replace(option, label=label) for option, label in named)


def with_requested_target(
    spec: CapabilitySpec,
    options: tuple[CommandTargetOption, ...],
    target: str,
    *,
    principal: Principal,
) -> tuple[CommandTargetOption, ...]:
    """The choices, holding the one a link asked for even past the listed page.

    A remedy links here with its target, and a catalog larger than one page
    would otherwise drop it. It is added only when the caller may read it and
    it is the kind this command acts on, so a link cannot widen the choice.
    """

    if not target or any(option.value == target for option in options):
        return options
    if not spec.target or not spec.subject_resource:
        return options
    try:
        detail = get_resource(spec.subject_resource, target, principal=principal)
    except ResourceError, RecordNotFound:  # an unknown, malformed or missing target is not offered
        return options
    item = detail.get("resource", detail)
    if not isinstance(item, dict):
        return options
    held = resource_registry()[spec.subject_resource]
    listing = held.listing
    # A filter the listing declares keeps any of its comma-separated values of its lookup.
    lookups = {each.name: each.lookup for each in listing.filters} if listing else {}
    for field, value in spec.target.query:
        if field in lookups and item.get(lookups[field]) not in str(value).split(","):
            return options
        if field not in lookups and item.get(field) != value:
            return options
    return (_option(item, target, held.name, held.identifier or ""), *options)


def capability_target_initial(spec: CapabilitySpec, target: str, *, principal: Principal) -> dict[str, Any]:
    """Hydrate declared command fields from one authorized local target."""

    kind = spec.target
    if kind is None or not spec.target_initial_fields:
        return {}
    if kind.holds is not None:
        record = kind.drawn(target) if principal.permits(kind.reads or Capability.READ) else None
        source = kind.holds(record) if record is not None else {}
    elif spec.subject_resource:
        detail = get_resource(spec.subject_resource, target, principal=principal)
        source = detail.get("resource", detail)
    else:
        return {}
    if not isinstance(source, dict):
        return {}
    initial = {field: source[field] for field in spec.target_initial_fields if field in source}
    updated_at = source.get("updated_at")
    if isinstance(updated_at, str):
        initial[STALE_WRITE_KEYWORD] = updated_at
    return initial
