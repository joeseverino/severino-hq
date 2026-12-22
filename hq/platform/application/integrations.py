"""Compile HQ's independently emitted contracts into one immutable graph."""

from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from django.core.exceptions import ImproperlyConfigured
from pydantic import ValidationError

from .connections.contracts import ConnectionSpec
from .contracts import DOTTED_NAME
from .integration_specs import CapabilitySpec, ResourceSpec
from .integration_validation import (
    validate_capability_spec,
    validate_connection_spec,
    validate_resource_spec,
)
from .search_contracts import SearchDefinition
from .ui import ended
lazy from . import automation_adoption, compiled_graph


@dataclass(frozen=True, slots=True)
class IntegrationViolation:
    code: str
    message: str
    subjects: tuple[str, ...] = ()


class IntegrationGraphError(ImproperlyConfigured):
    """Every violation found while compiling one composition."""

    def __init__(self, violations: Iterable[IntegrationViolation]):
        self.violations = tuple(violations)
        rendered = "\n".join(f"- [{violation.code}] {violation.message}" for violation in self.violations)
        super().__init__(f"Invalid integration graph:\n{rendered}")


@dataclass(frozen=True, slots=True)
class IntegrationGraph:
    capabilities: Mapping[str, CapabilitySpec]
    resources: Mapping[str, ResourceSpec]
    connections: Mapping[str, ConnectionSpec]
    search: Mapping[str, SearchDefinition]
    # Each domain's resources by name, by the domain's id: what a reader of the
    # domain's records reads. Built from the same declarations as ``resources``,
    # so asking which a domain declares builds no spec.
    sections: Mapping[str, tuple[str, ...]] = frozendict()
    # ``search`` by the model each indexes. Every save asks it, so it is built
    # with the graph and cleared with it.
    search_models: Mapping[type, SearchDefinition] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "capabilities", frozendict(dict(self.capabilities)))
        object.__setattr__(self, "resources", frozendict(dict(self.resources)))
        object.__setattr__(self, "connections", frozendict(dict(self.connections)))
        object.__setattr__(self, "search", frozendict(dict(self.search)))
        object.__setattr__(self, "sections", frozendict({key: tuple(names) for key, names in self.sections.items()}))
        object.__setattr__(
            self, "search_models", frozendict({definition.model: definition for definition in self.search.values()})
        )


class Named(Protocol):
    """A contribution indexed by its name."""

    @property
    def name(self) -> str:
        """What it is indexed by."""


def _index[Spec: Named](
    label: str,
    specs: Iterable[Spec],
    violations: list[IntegrationViolation],
) -> Mapping[str, Spec]:
    items = tuple(specs)
    indexed = {spec.name: spec for spec in items}
    duplicates = tuple(sorted(name for name, count in Counter(spec.name for spec in items).items() if count > 1))
    if duplicates:
        violations.append(
            IntegrationViolation(
                f"duplicate.{label}",
                ended(f"Duplicate {label} names: {', '.join(duplicates)}"),
                duplicates,
            )
        )
    return indexed


def _validated_index[Spec: Named](
    label: str,
    specs: Iterable[Any],
    expected_type: type[Spec],
    validate: Callable[[Spec], None],
    violations: list[IntegrationViolation],
) -> Mapping[str, Spec]:
    valid: list[Spec] = []
    for position, candidate in enumerate(specs):
        if not isinstance(candidate, expected_type):
            violations.append(
                IntegrationViolation(
                    f"invalid.{label}",
                    ended(
                        f"{label.title()} contribution {position} returned "
                        f"{type(candidate).__name__}, expected {expected_type.__name__}"
                    ),
                    (f"{label} contribution {position}",),
                )
            )
            continue
        try:
            validate(candidate)
        except ImproperlyConfigured as exc:
            violations.append(IntegrationViolation(f"invalid.{label}", str(exc), (candidate.name,)))
            continue
        valid.append(candidate)
    return _index(label, valid, violations)


def _validate_capability_resources(
    capabilities: Mapping[str, CapabilitySpec],
    resources: Mapping[str, ResourceSpec],
    violations: list[IntegrationViolation],
) -> None:
    missing = sorted(
        {
            spec.subject_resource
            for spec in capabilities.values()
            if spec.subject_resource and spec.subject_resource not in resources
        }
    )
    if missing:
        violations.append(
            IntegrationViolation(
                "capability.unknown_resource",
                ended(f"Capabilities reference unknown resources: {', '.join(missing)}"),
                tuple(missing),
            )
        )

    for capability in capabilities.values():
        if not capability.target or not capability.target.query or not capability.subject_resource:
            continue
        if capability.subject_resource not in resources:
            continue
        resource = resources[capability.subject_resource]
        if resource.listing is None:
            violations.append(
                IntegrationViolation(
                    "capability.unlistable_target_resource",
                    f"Capability {capability.name!r} cannot derive targets from unlistable resource {resource.name!r}.",
                    (capability.name, resource.name),
                )
            )
            continue
        try:
            resource.listing.query.model_validate(dict(capability.target.query), strict=True)
        except ValidationError as exc:
            violations.append(
                IntegrationViolation(
                    "capability.invalid_target_query",
                    f"Capability {capability.name!r} has an invalid target query for {resource.name!r}: {exc}",
                    (capability.name, resource.name),
                )
            )


def _validate_connection_edges(
    connections: Mapping[str, ConnectionSpec],
    capabilities: Mapping[str, CapabilitySpec],
    resources: Mapping[str, ResourceSpec],
    violations: list[IntegrationViolation],
) -> None:
    unknown_capabilities = sorted(
        {
            ability.capability
            for connection in connections.values()
            for ability in connection.abilities
            if ability.capability and ability.capability not in capabilities
        }
    )
    if unknown_capabilities:
        violations.append(
            IntegrationViolation(
                "connection.unknown_capability",
                ended(f"Connection abilities reference unknown capabilities: {', '.join(unknown_capabilities)}"),
                tuple(unknown_capabilities),
            )
        )

    unknown_resources = sorted(
        {
            ability.subject_resource
            for connection in connections.values()
            for ability in connection.abilities
            if ability.subject_resource and ability.subject_resource not in resources
        }
    )
    if unknown_resources:
        violations.append(
            IntegrationViolation(
                "connection.unknown_resource",
                ended(f"Connection abilities reference unknown resources: {', '.join(unknown_resources)}"),
                tuple(unknown_resources),
            )
        )


def _validate_connection_words(
    connections: Mapping[str, ConnectionSpec],
    capabilities: Mapping[str, CapabilitySpec],
    violations: list[IntegrationViolation],
) -> None:
    """A connection's row offers a button for each command its abilities run,
    each saying the command's words, so two commands there may not say the same."""

    for connection in connections.values():
        named = {ability.capability for ability in connection.abilities if ability.capability in capabilities}
        saying: dict[str, list[str]] = {}
        for name in sorted(named):
            saying.setdefault(capabilities[name].words(), []).append(name)
        for words, names in saying.items():
            if len(names) > 1:
                violations.append(
                    IntegrationViolation(
                        "connection.repeated_words",
                        f"Connection {connection.name!r} offers {', '.join(names)}, whose buttons all say {words!r}.",
                        (connection.name, *names),
                    )
                )


def _index_search(
    resources: Mapping[str, ResourceSpec],
    standalone: Iterable[Any],
    violations: list[IntegrationViolation],
) -> Mapping[str, SearchDefinition]:
    candidates = (
        *((f"resource {spec.name!r}", spec.search) for spec in resources.values() if spec.search is not None),
        *((f"standalone contribution {index}", definition) for index, definition in enumerate(standalone)),
    )
    invalid = tuple(
        f"{source} returned {type(definition).__name__}"
        for source, definition in candidates
        if not isinstance(definition, SearchDefinition)
    )
    if invalid:
        violations.append(
            IntegrationViolation(
                "search.invalid_definition",
                ended(f"Search contributions must be SearchDefinition instances: {', '.join(invalid)}"),
                invalid,
            )
        )
    definitions = tuple(definition for _, definition in candidates if isinstance(definition, SearchDefinition))
    invalid_scopes = tuple(
        sorted({definition.scope for definition in definitions if not DOTTED_NAME.fullmatch(definition.scope)})
    )
    if invalid_scopes:
        violations.append(
            IntegrationViolation(
                "search.invalid_scope",
                ended(f"Invalid search scopes: {', '.join(invalid_scopes)}"),
                invalid_scopes,
            )
        )
    duplicates = tuple(
        sorted(scope for scope, count in Counter(definition.scope for definition in definitions).items() if count > 1)
    )
    if duplicates:
        violations.append(
            IntegrationViolation(
                "duplicate.search",
                ended(f"Duplicate search scopes: {', '.join(duplicates)}"),
                duplicates,
            )
        )
    return {definition.scope: definition for definition in definitions}


def compile_integration_graph(
    *,
    capabilities: Iterable[CapabilitySpec],
    resources: Iterable[ResourceSpec],
    connections: Iterable[ConnectionSpec],
    search: Iterable[SearchDefinition] = (),
    sections: Mapping[str, tuple[str, ...]] = frozendict(),
) -> IntegrationGraph:
    violations: list[IntegrationViolation] = []
    capability_index = _validated_index(
        "capability",
        capabilities,
        CapabilitySpec,
        validate_capability_spec,
        violations,
    )
    resource_index = _validated_index("resource", resources, ResourceSpec, validate_resource_spec, violations)
    connection_index = _validated_index(
        "connection",
        connections,
        ConnectionSpec,
        validate_connection_spec,
        violations,
    )
    search_index = _index_search(resource_index, search, violations)
    _validate_capability_resources(capability_index, resource_index, violations)
    _validate_connection_edges(connection_index, capability_index, resource_index, violations)
    _validate_connection_words(connection_index, capability_index, violations)
    if violations:
        raise IntegrationGraphError(violations)
    return IntegrationGraph(capability_index, resource_index, connection_index, search_index, sections)


def held_graph() -> IntegrationGraph:
    """The graph at the catalog this process last read, asking the database
    nothing. Its resources, connections and search, and every command outside
    the procedures' namespace (``automation_runs.runs_procedure``), are the
    same at every generation, so only those are read from it."""

    return compiled_graph.graph_at(automation_adoption.held())
