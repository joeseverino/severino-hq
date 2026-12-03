"""What the registry states, as the schemas the controller is generated from.

Each fact the registry declares once (a value both sides check is ``SHARED`` on
the module that owns it) becomes component schemas here, built from the
declaration every time and never read back; ``bridge_contract`` joins them to
the bridge's own messages.
"""

import re
from collections.abc import Iterable, Mapping
from typing import Any

from django.utils.text import capfirst
from pydantic.json_schema import JsonSchemaMode

from hq.platform.application.json_schemas import json_schema
from hq.platform.application.ui import ended
lazy from hq.domains.jobs.models import ANSWERED_STATES
lazy from hq.platform.application.cadence import swept
lazy from hq.platform.application.inbound_events import CHANNEL_EVERY
lazy from hq.platform.application.sweep_verdict import SweepStep

from . import connection_shapes, provider_spec
from .connection_kinds import SHAPES
from .observations import OBSERVATIONS
from .provider_adapters import ADMITTED, CONNECTIONS, INBOUND
from .provider_adapters.contracts import FAILURES, REFUSALS
from .provider_spec import ConnectionShape, SharedValue
from .providers import STORED_KINDS
from .reading_parts import parts_of
lazy from .models import InboundSource

REFERENCE = "#/components/schemas/"

# How a word of a registry name is written in a controller constant, where
# capitalizing its first letter is not it.
_CASING = {
    "acl": "ACL",
    "acme": "ACME",
    "adguard": "AdGuard",
    "api": "API",
    "cpanel": "CPanel",
    "d1": "D1",
    "dns": "DNS",
    "github": "GitHub",
    "hq": "HQ",
    "https": "HTTPS",
    "id": "ID",
    "npm": "NPM",
    "oauth": "OAuth",
    "onepassword": "OnePassword",
    "pki": "PKI",
    "querylog": "QueryLog",
    "ssh": "SSH",
    "tls": "TLS",
    "url": "URL",
}


def go_name(value: str) -> str:
    """A registry name as the controller spells it: ``npm.proxy_host`` is
    ``NPMProxyHost``.

    A pure function of the name and ``_CASING``, so a name the registry keeps
    keeps its constant. Changing a word here renames every constant that has
    it, and the controller then fails to build wherever it used the old one.
    """

    return "".join(_CASING.get(word, capfirst(word)) for word in re.split(r"[._]", value.lower()) if word)


def _enum(description: str, values: list[str], constants: list[str]) -> dict[str, Any]:
    """A closed list of names, with the controller's constant for each.

    The generator keeps one value per constant and drops the rest, so each
    value has a constant of its own.
    """

    if len(constants) != len(values) or len(set(constants)) != len(constants):
        raise ValueError(f"Each value of {values} needs its own controller constant, not {constants}.")
    return {"type": "string", "description": description, "enum": values, "x-enum-varnames": constants}


def _enumeration(description: str, values: Iterable[str], prefix: str, *, blank: str = "") -> dict[str, Any]:
    listed = list(values)
    return _enum(description, listed, [(prefix + go_name(value)) if value else blank for value in listed])


def swept_kinds() -> list[str]:
    """Every kind a controller reads in a sweep (``cadence.swept``)."""

    return sorted(kind for kind in STORED_KINDS if swept(kind))


def _enumerations() -> dict[str, dict[str, Any]]:
    kinds = sorted(STORED_KINDS)
    parts = sorted({part for kind in kinds for part in parts_of(kind)})
    return {
        "ResourceKind": _enumeration(
            "Every kind of resource or reading HQ's provider registry declares.",
            kinds,
            "ResourceKind",
        ),
        "SweptKind": _enumeration(
            "A kind the controller reads in a sweep: exactly the kinds it registers a reader for.",
            swept_kinds(),
            "Swept",
        ),
        "SweepStep": _enumeration(
            "A step of a pass beside reading kinds, each on the sweep's clock.",
            SweepStep,
            "SweepStep",
        ),
        "Refusal": _enumeration(
            "Why a provider refused a read: the credential itself, or one permission "
            "it lacks. Empty when the reason is unclassified.",
            ("", *REFUSALS),
            "Refusal",
            blank="RefusalUnclassified",
        ),
        "FailureClass": _enumeration(
            "Why a read got no usable answer: refused, the wrong service answered, or "
            "nothing answered. Empty when unclassified.",
            ("", *FAILURES),
            "FailureClass",
            blank="FailureClassUnclassified",
        ),
        "ConnectionProvider": _enumeration(
            "A connection provider HQ's registry declares: what a credential is for.",
            sorted(CONNECTIONS),
            "ConnectionProvider",
        ),
        "InboundProvider": _enumeration(
            "A provider whose events HQ takes, as an admitted module's INBOUND declares it.",
            sorted(INBOUND),
            "InboundProvider",
        ),
        "InboundSource": _enumeration(
            "Who was told an event happened: the listener on the Worker's socket, or HQ's own host jobs.",
            InboundSource.values,
            "InboundSource",
        ),
        "JobState": _enumeration(
            "How a job stands when HQ answers for it.",
            (state.value for state in ANSWERED_STATES),
            "JobState",
        ),
        "ReadingPartName": _enumeration(
            "A part a reading is read in, as HQ's registry declares them; empty for "
            "the whole reading. HQ stores a refusal only for a part the kind declares.",
            parts,
            "Part",
            blank="PartWhole",
        ),
    }


def _nullable(members: list[dict[str, Any]]) -> dict[str, Any] | None:
    """``X | null`` as one schema with a type list, where X states one type."""

    others = [member for member in members if member != {"type": "null"}]
    if len(others) != 1 or len(members) != 2 or not isinstance(others[0].get("type"), str):
        return None
    return {**others[0], "type": [others[0]["type"], "null"]}


def _clean(node: Any, rename: Mapping[str, str]) -> Any:
    """A pydantic schema as the contract carries it.

    Titles are a form's, not the wire's. A nullable value states its type as a
    list, which the controller's generator reads as one type. A reference
    follows ``rename`` to where its target is filed.
    """

    if isinstance(node, list):
        return [_clean(item, rename) for item in node]
    if not isinstance(node, dict):
        return node
    found = {key: _clean(value, rename) for key, value in node.items() if key != "title" or not isinstance(value, str)}
    reference = found.get("$ref")
    if isinstance(reference, str):
        found["$ref"] = REFERENCE + rename[reference.removeprefix(REFERENCE)]
    if "anyOf" in found:
        nullable = _nullable(found["anyOf"])
        if nullable is not None:
            del found["anyOf"]
            found = {**nullable, **found}
    return found


def components(
    name: str,
    schema: Any,
    *,
    mode: JsonSchemaMode = "validation",
    description: str = "",
    owner: str = "",
) -> dict[str, dict[str, Any]]:
    """One type as component schemas: itself under ``name``, and each type it
    is built from under the owner's name followed by its own."""

    raw = json_schema(schema, mode=mode, ref_template=REFERENCE + "{model}")
    nested = raw.pop("$defs", {})
    prefix = owner or name
    rename = {inner: prefix + inner for inner in nested}
    found = {name: _clean(raw, rename)}
    if description:
        found[name]["description"] = description
    for inner, definition in nested.items():
        found[rename[inner]] = _clean(definition, rename)
    if mode == "serialization":
        # What HQ sends is a validated model written out: every field is there.
        for schema in found.values():
            if "properties" in schema:
                schema["required"] = list(schema["properties"])
    return found


def _shared(value: SharedValue) -> dict[str, dict[str, Any]]:
    if isinstance(value.schema, tuple):
        if not value.varnames:
            return {value.name: _enumeration(value.description, value.schema, value.name)}
        return {value.name: _enum(value.description, list(value.schema), list(value.varnames))}
    found = components(value.name, value.schema, mode=value.mode, description=value.description)
    for field, target in value.refs:
        found[value.name]["properties"][field] = {"$ref": REFERENCE + target}
    return found


def record_name(kind: str) -> str:
    """The component a reading's record is filed under."""

    return go_name(kind) + "Record"


def _records() -> Iterable[dict[str, dict[str, Any]]]:
    """Every record a controller or the playbook worker reports, from the model HQ validates it with."""

    for kind, spec in OBSERVATIONS.items():
        if not swept(kind) and spec.read_by != "runner":
            continue
        name = record_name(kind)
        described = " ".join((spec.record.__doc__ or "").split())
        found = components(name, spec.record, owner=name.removesuffix("Record"))
        found[name]["description"] = described or ended(f"One {kind} record: {spec.label}")
        yield found


def _heartbeat() -> dict[str, dict[str, Any]]:
    """How often an event reader says it is listening while nothing
    happens: the interval HQ holds its channel's silence to."""

    return {
        "InboundHeartbeatSeconds": {
            "type": "integer",
            "default": int(CHANNEL_EVERY.total_seconds()),
            "description": "How often an event reader posts a batch with no events while it is listening.",
        }
    }


def _declared() -> Iterable[dict[str, dict[str, Any]]]:
    yield _enumerations()
    yield _heartbeat()
    for module in (provider_spec, connection_shapes, *ADMITTED):
        for value in getattr(module, "SHARED", ()):
            yield _shared(value)
    yield from _records()


def schemas() -> dict[str, dict[str, Any]]:
    """Every component schema the registry owns, by name.

    Two declarations under one name are an error, whichever came first.
    """

    found: dict[str, dict[str, Any]] = {}
    for group in _declared():
        for name, schema in group.items():
            if name in found:
                raise ValueError(f"Two declarations emit the bridge schema {name!r}.")
            found[name] = schema
    return dict(sorted(found.items()))


# ---------------------------------------------------------------- connections

CONNECTIONS_TITLE = "HQ controller connections"


def setting_key(name: str) -> str:
    """A setting's member name in the connections document."""

    return name.lower()


# A secret setting's Go type, which prints and encodes redacted.
SECRET_GO_TYPE = {
    "x-go-type": "secret.Value",
    "x-go-type-import": {"path": "github.com/joeseverino/severino-hq/controller/internal/secret"},
}


def _shape(shape: ConnectionShape) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    for setting in shape.settings:
        properties[setting_key(setting.name)] = {
            "type": "string",
            "x-go-name": go_name(setting.name),
            "x-oapi-codegen-extra-tags": {"setting": setting.name},
            **({"description": setting.holds} if setting.holds else {}),
            **(SECRET_GO_TYPE if setting.secret else {}),
        }
    return {
        "type": "object",
        "description": f"The settings a connection of the {shape.name} shape arrives with.",
        "properties": properties,
        "required": [setting_key(setting.name) for setting in shape.settings if not setting.optional],
        "additionalProperties": False,
    }


def connections_document() -> dict[str, Any]:
    """The schema of the document that carries connections to the controller.

    The renderer writes the document and the controller reads it, both through
    the types generated from this. A connection states who it is for and holds
    its settings under the one shape it arrived in.
    """

    shapes = {go_name(name): shape for name, shape in SHAPES.items()}
    members = {
        shape.name: {
            "$ref": REFERENCE + name,
            "x-go-name": name,
            "x-go-type-skip-optional-pointer": False,
        }
        for name, shape in shapes.items()
    }
    connection = {
        "type": "object",
        "description": (
            "One connection: its reference, provider, credential store and settings, "
            "and whether HQ may change things through it."
        ),
        "properties": {
            "ref": {"type": "string"},
            "provider": {"type": "string"},
            "manages": {"type": "boolean"},
            "store": {"$ref": REFERENCE + "Store"},
            **members,
        },
        "required": ["ref", "provider", "manages", "store"],
        "additionalProperties": False,
    }
    store = {
        "type": "object",
        "description": (
            "References to a connection's credential: its vault, its item, and the "
            "bootstrap item that mints a replacement."
        ),
        "properties": {
            "vault": {"type": "string"},
            "item": {"type": "string"},
            "bootstrap": {"type": "string"},
        },
        "required": ["vault", "item"],
        "additionalProperties": False,
    }
    document = {
        "type": "object",
        "description": "Every connection the controller may open.",
        "properties": {
            "schema_version": {"type": "integer"},
            "connections": {
                "type": "array",
                "items": {"$ref": REFERENCE + "Connection"},
            },
        },
        "required": ["schema_version", "connections"],
        "additionalProperties": False,
    }
    return {
        "openapi": "3.2.0",
        "info": {
            "title": CONNECTIONS_TITLE,
            "version": f"{connection_shapes.CONNECTIONS_VERSION}.0.0",
            "description": (
                "The document that carries provider connections from the secret "
                "renderer to the controller. It is a file, not an API: there are no "
                "paths. Emitted from the connection shapes HQ's registry declares; "
                "the Go types both programs use are generated from it."
            ),
        },
        "paths": {},
        "components": {
            "schemas": {
                "Connection": connection,
                "Document": document,
                "Store": store,
                **{name: _shape(shape) for name, shape in sorted(shapes.items())},
            }
        },
    }
