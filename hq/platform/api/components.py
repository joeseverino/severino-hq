"""The API document's components/schemas: each schema kept once under its name, its local definitions hoisted.

``openapi`` builds the document; this is where a schema it names lands.
"""

import copy
from collections import defaultdict
from typing import Any

from hq.platform.application.json_schemas import (
    LOCAL,
    ClashingDefinition,
    json_schemas,
    map_parts,
    merged_definitions,
    references,
    schema_nodes,
)

from .fragments import said_wrong

SCHEMAS = "#/components/schemas/"
# A component's copy for an answer a field mask cuts, suffixed as Pydantic names a mode's schema.
PARTIAL = "Partial"
# What a cut answer can lack: a field, or the one a discriminator reads.
_PROMISES = ("required", "discriminator", "oneOf")


class Components:
    """components/schemas, filled once per name."""

    def __init__(self) -> None:
        self.schemas: dict[str, Any] = {}
        # The components a caller's field mask cuts, each a record or a row.
        self.masked: set[str] = set()

    def mask(self, name: str) -> dict[str, Any]:
        """The ``$ref`` an answer a caller's field mask cuts makes to the component ``name``."""

        self.masked.add(name)
        return {"$ref": SCHEMAS + name + PARTIAL}

    def written(self) -> dict[str, Any]:
        """The schemas and the partial copies a field mask needs (docs/API.md)."""

        # Walk out from masked roots once, then back from the components
        # that promise fields. Cycles and shared branches need no rescans.
        parents: dict[str, set[str]] = defaultdict(set)
        reached = set(self.masked)
        waiting = list(reached)
        partial = set(self.masked)
        while waiting:
            name = waiting.pop()
            schema = self.schemas[name]
            if _promises(schema):
                partial.add(name)
            for child in references(schema, SCHEMAS):
                parents[child].add(name)
                if child not in reached:
                    reached.add(child)
                    waiting.append(child)
        waiting = list(partial)
        while waiting:
            for parent in parents[waiting.pop()] - partial:
                partial.add(parent)
                waiting.append(parent)
        written = dict(self.schemas)
        for name in partial:
            merged_definitions(written, {name + PARTIAL: _relaxed(self.schemas[name], partial, SCHEMAS + name)})
        return written

    def typed(self, types: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """Schemas for Python types, their definitions hoisted into components."""

        refs, definitions = json_schemas(types, mode="serialization", ref_template=SCHEMAS + "{model}")
        for name, schema in definitions.items():
            self.add(name, schema)
        return refs

    def add(self, name: str, schema: dict[str, Any]) -> str:
        """``schema`` kept as ``name``; where another already holds the name,
        the first is kept and the clash said wrong (``said_wrong``)."""

        try:
            merged_definitions(self.schemas, {name: schema})
        except ClashingDefinition as clash:
            said_wrong(str(clash))
        return SCHEMAS + name

    def hoist(self, schema: dict[str, Any]) -> dict[str, Any]:
        """Move a JSON Schema's local ``$defs`` into components, each under its own name.

        Inside an OpenAPI document ``#/$defs/X`` resolves against the document,
        not the schema. A definition is named for the type it is, so one alias
        used by many schemas is one component, and two that mean different
        things under one name fail in ``merged_definitions``.
        """

        for key, definition in schema.get("$defs", {}).items():
            self.add(key, _rewritten(definition))
        return _rewritten(schema)


def _rewritten(schema: dict[str, Any]) -> dict[str, Any]:
    """Point local references at the hoisted components, leaving literal values intact."""

    rewritten = copy.deepcopy({key: value for key, value in schema.items() if key != "$defs"})
    for node in schema_nodes(rewritten):
        if (ref := node.get("$ref", "")).startswith(LOCAL):
            node["$ref"] = SCHEMAS + ref.removeprefix(LOCAL)
    return rewritten


def _promises(schema: dict[str, Any]) -> bool:
    """Whether a cut answer could lack what ``schema`` or a part inside it promises, short of a ``$ref``'s target."""

    return any(key in node for node in schema_nodes(schema) for key in _PROMISES)


def _relaxed(schema: dict[str, Any], partial: set[str], at: str) -> dict[str, Any]:
    """``schema``, which is at ``at``, promising no field, each ``$ref`` to a component in ``partial`` to its copy."""

    if "description" in schema and not _promises(schema) and not references(schema, SCHEMAS) & partial:
        return {"$ref": at}
    relaxed = map_parts(schema, lambda part, suffix: _relaxed(part, partial, at + suffix))
    relaxed.pop("required", None)
    relaxed.pop("discriminator", None)
    named, _, inside = schema.get("$ref", "").removeprefix(SCHEMAS).partition("/")
    if named in partial:
        relaxed["$ref"] = SCHEMAS + named + PARTIAL + (inside and "/" + inside)
    # A cut object may lack the key a ``oneOf``'s branches are told apart by.
    if "oneOf" in relaxed:
        relaxed["anyOf"] = relaxed.pop("oneOf")
    return relaxed
