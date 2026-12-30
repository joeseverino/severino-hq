"""What HQ declares, as the schemas the controller is generated from.

Each fact the registry declares once (a value both sides check is ``SHARED`` on
the module that owns it) becomes component schemas here, and so do the
bridge's paths and the messages they carry, from the actions and types that
declare them, built every time and never read back (``bridge_contract``).
"""

import re
from collections.abc import Collection, Iterable, Mapping
from types import GenericAlias
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, create_model
from pydantic.config import JsonDict
from pydantic.json_schema import JsonSchemaMode

from hq.platform.application.json_schemas import json_schema, json_schemas
from hq.platform.application.labels import capfirst
from hq.platform.application.ui import ended
lazy from hq.domains.jobs.models import ANSWERED_STATES
lazy from hq.platform.application.cadence import swept
lazy from hq.platform.application.inbound_events import CHANNEL_EVERY, INBOUND_PROVIDER
lazy from hq.platform.application.sweep import READING_PART
lazy from hq.platform.application.sweep_verdict import SweepStep
lazy from hq.platform.core.sign_in_key import LIFETIME_SECONDS

from . import connection_shapes, provider_spec
from .bridge_names import FAILURE_CLASS, REFUSAL, Enumeration
from .connection_kinds import SHAPES
from .observations import OBSERVATIONS
from .observations.contract import schema_nodes
from .provider_adapters import ADMITTED, CONNECTIONS
from .provider_spec import ConnectionShape, Setting, SharedValue
from .providers import PROVIDERS, STORED_KINDS, record_type, registry_label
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
    "oauth": "OAuth",
    "onepassword": "OnePassword",
    "pki": "PKI",
    "querylog": "QueryLog",
    "ssh": "SSH",
    "tls": "TLS",
    "url": "URL",
}


def go_name(value: str) -> str:
    """A registry name as the controller spells it: ``adguard.rewrite`` is
    ``AdGuardRewrite``.

    A pure function of the name and ``_CASING``, so a name the registry keeps
    keeps its constant. Changing a word here renames every constant that has
    it, and the controller then fails to build wherever it used the old one.
    """

    return "".join(_CASING.get(word, capfirst(word)) for word in re.split(r"[._:-]", value.lower()) if word)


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


def _held(enumeration: Enumeration) -> dict[str, Any]:
    """An enumeration a message's member is held to, as its component."""

    return _enumeration(enumeration.description, enumeration.values(), enumeration.prefix, blank=enumeration.blank)


def swept_kinds() -> list[str]:
    """Every kind a controller reads in a sweep (``cadence.swept``)."""

    return sorted(kind for kind in STORED_KINDS if swept(kind))


def _enumerations() -> dict[str, dict[str, Any]]:
    kinds = sorted(STORED_KINDS)
    return {
        "ResourceKind": _enumeration(
            "Every kind of resource or reading HQ's provider registry declares.",
            kinds,
            "ResourceKind",
        ),
        "ResourceAction": _enumeration(
            "An action the controller may run on a kind, as the kind and the action.",
            [f"{kind}:{action}" for kind, actions in _acts().items() for action in actions],
            "Action",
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
        "Refusal": _held(REFUSAL),
        "FailureClass": _held(FAILURE_CLASS),
        "ConnectionProvider": _enumeration(
            "A connection provider HQ's registry declares: what a credential is for.",
            sorted(CONNECTIONS),
            "ConnectionProvider",
        ),
        "InboundProvider": _held(INBOUND_PROVIDER),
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
        "ReadingPartName": _held(READING_PART),
    }


def _nullable(members: list[dict[str, Any]]) -> dict[str, Any]:
    """``X | null``, as one schema with a type list where X states one type.
    The controller holds it behind a pointer and leaves an unread one out, so
    nothing is said of it: a zero, or the ``[]`` the bridge sends for a nil
    slice, is what was read."""

    pointer = {"x-go-type-skip-optional-pointer": False}
    others = [member for member in members if member != {"type": "null"}]
    if len(others) == 1 and isinstance(kind := others[0].get("type"), str):
        return {**others[0], "type": [kind, "null"], **pointer}
    return {"anyOf": members, **pointer}


def _types(schema: Mapping[str, Any]) -> list[str]:
    said = schema.get("type")
    return [said] if isinstance(said, str) else said if isinstance(said, list) else []


def _clean(node: Any, rename: Mapping[str, str], inline: Mapping[str, Any] | None = None) -> Any:
    """A pydantic schema as the contract carries it.

    A title and a text's media type are a form's, not the wire's. A nullable value states its type as a
    list, which the controller's generator reads as one type. A reference
    follows ``rename`` to where its target is filed, or is replaced by its
    target where ``inline`` holds it.
    """

    if isinstance(node, list):
        return [_clean(item, rename, inline) for item in node]
    if not isinstance(node, dict):
        return node
    found = {
        key: _clean(value, rename, inline)
        for key, value in node.items()
        if key not in ("title", "contentMediaType") or not isinstance(value, str)
    }
    if "properties" in found:
        # What one member asks of another is HQ's to hold, before it is sent.
        found.pop("anyOf", None)
    reference = found.get("$ref")
    if isinstance(reference, str):
        target = reference.removeprefix(REFERENCE)
        if inline and target in inline:
            del found["$ref"]
            found = {**_clean(inline[target], rename), **found}
        else:
            found["$ref"] = REFERENCE + rename.get(target, target)
    if {"type": "null"} in found.get("anyOf", ()):
        found = {**_nullable(found.pop("anyOf")), **found}
    if "number" in _types(found):
        # Go's own float; the generator's default holds half the digits.
        found.setdefault("format", "double")
    return found


def components(
    name: str,
    schema: Any,
    *,
    mode: JsonSchemaMode = "validation",
    description: str = "",
    owner: str | None = None,
    refers: Mapping[str, str] = frozendict(),
    whole: bool = True,
) -> dict[str, dict[str, Any]]:
    """One type as component schemas: itself under ``name``, and each type it
    is built from under the owner's name followed by its own.

    An owner of "" keeps each type's own name and its description on one
    line, and writes an enumeration where it is used, as the bridge's own
    messages are filed. A type in ``refers`` is another declaration's
    component, by the name it is filed under. A model written out holds every
    field unless ``whole`` says a default may be left out.
    """

    raw = json_schema(schema, mode=mode, ref_template=REFERENCE + "{model}")
    nested = {inner: definition for inner, definition in raw.pop("$defs", {}).items() if inner not in refers}
    prefix = name if owner is None else owner
    inline = (
        {}
        if prefix
        else {
            inner: nested.pop(inner)
            for inner in list(nested)
            if "enum" in nested[inner] and not _constants(nested[inner])
        }
    )
    rename = {**refers, **{inner: inner if _constants(nested[inner]) else prefix + inner for inner in nested}}
    found = {name: _clean(raw, rename, inline)}
    if description:
        found[name]["description"] = description
    for inner, definition in nested.items():
        found[rename[inner]] = _clean(definition, rename, inline)
    for schema in found.values():
        if whole and mode == "serialization" and "properties" in schema:
            # A model written out holds every field; one that may be null, or
            # is ``LEFT_OUT``, is left out instead, so unread is never a value.
            schema["required"] = [
                member
                for member, said in schema["properties"].items()
                if member in schema.get("required", ()) or "x-go-type-skip-optional-pointer" not in said
            ]
        if not prefix and "description" in schema:
            schema["description"] = " ".join(schema["description"].split())
    for union in [inner for inner, schema in found.items() if "discriminator" in schema]:
        _flatten(union, found)
    return found


def _constants(schema: Mapping[str, Any]) -> bool:
    """Whether a type is an enumeration that names its own constants."""

    return "x-enum-varnames" in schema


def _flatten(union: str, found: dict[str, dict[str, Any]]) -> None:
    """A union told apart by one member as one object holding every variant's
    members, optional where a variant lacks it: HQ has held each value to its
    variant, and the controller reads one type."""

    tag = found[union]["discriminator"]["propertyName"]
    variants = [found.pop(variant["$ref"].removeprefix(REFERENCE)) for variant in found[union]["oneOf"]]
    members = {name: said for variant in variants for name, said in variant["properties"].items()}
    kinds = sorted(variant["properties"][tag]["const"] for variant in variants)
    found[union + go_name(tag)] = _enumeration(f"Which {union} it is.", kinds, union + go_name(tag))
    found[union] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {**members, tag: {"$ref": REFERENCE + union + go_name(tag)}},
        "required": [name for name in members if all(name in variant["required"] for variant in variants)],
    }


def _shared(value: SharedValue) -> dict[str, dict[str, Any]]:
    if isinstance(value.schema, tuple):
        if not value.varnames:
            return {value.name: _enumeration(value.description, value.schema, value.name)}
        return {value.name: _enum(value.description, list(value.schema), list(value.varnames))}
    return components(value.name, value.schema, mode=value.mode, description=value.description)


def _declared_values() -> Iterable[SharedValue]:
    for module in (provider_spec, connection_shapes, *ADMITTED):
        yield from getattr(module, "SHARED", ())


def record_name(kind: str) -> str:
    """The component a reading's record is filed under."""

    return go_name(kind) + "Record"


def _records() -> Iterable[dict[str, dict[str, Any]]]:
    """Every record a controller or the playbook worker reports, from the model HQ validates it with."""

    for kind in sorted(STORED_KINDS):
        reading, record = OBSERVATIONS.get(kind), record_type(kind)
        if record is None or not (swept(kind) or (reading and reading.read_by == "runner")):
            continue
        name = record_name(kind)
        described = " ".join((record.__doc__ or "").split())
        found = components(name, record, mode="serialization", owner="")
        found[name]["description"] = described or ended(f"One {kind} record: {registry_label(kind)}")
        yield found


def _acts() -> dict[str, tuple[str, ...]]:
    """Each kind the controller acts on, with every action it may run."""

    acts = {kind: spec.applied for kind, spec in sorted(PROVIDERS.items())}
    return {kind: actions for kind, actions in acts.items() if actions}


def _payloads() -> Iterable[dict[str, dict[str, Any]]]:
    """What the controller is handed of each record it acts on, and what each
    action reports of it: the first action's type as the kind's status, any
    other's under the action's name."""

    refers = {value.name: value.name for value in _declared_values() if isinstance(value.schema, tuple)}
    refers |= {record.__name__: record_name(kind) for kind in swept_kinds() if (record := record_type(kind))}
    for kind, actions in _acts().items():
        spec, name = PROVIDERS[kind], go_name(kind)
        yield components(
            f"{name}Spec", spec.resolved_type or spec.spec_type, mode="serialization", owner="", refers=refers
        )
        filed: set[type[BaseModel] | None] = {None, record_type(kind)}
        for action in actions:
            if (report := spec.reports[action]) in filed:
                continue
            part = "" if action == actions[0] else go_name(action)
            filed.add(report)
            yield components(f"{name}{part}Status", report, mode="serialization", owner="", refers=refers, whole=False)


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


def _assertion() -> dict[str, dict[str, Any]]:
    """How long a client assertion HQ signs stands, its web's, the host
    signer's and the controller's alike: one declaration for all three."""

    return {
        "ClientAssertionSeconds": {
            "type": "integer",
            "default": LIFETIME_SECONDS,
            "description": "How long a client assertion stands, from its iat to its exp.",
        }
    }


def _declared() -> Iterable[dict[str, dict[str, Any]]]:
    enumerations = _enumerations()
    yield enumerations
    yield _heartbeat()
    yield _assertion()
    for value in _declared_values():
        yield _shared(value)
    yield from _records()
    yield from _payloads()


def schemas() -> dict[str, dict[str, Any]]:
    """Every component schema the registry owns, by name.

    A type two records are built from is one component. Two that differ
    under one name are an error, whichever came first.
    """

    found: dict[str, dict[str, Any]] = {}
    for group in _declared():
        for name, schema in group.items():
            if found.get(name, schema) != schema:
                raise ValueError(f"Two declarations emit the bridge schema {name!r}.")
            found[name] = schema
    return dict(sorted(found.items()))


# ---------------------------------------------------------------------- paths

# What every action answers when HQ refuses or fails it.
_REFUSED = {
    "description": "The action was refused or failed.",
    "content": {"application/problem+json": {"schema": {"$ref": REFERENCE + "Problem"}}},
}


def _json(schema: dict[str, Any]) -> dict[str, Any]:
    return {"content": {"application/json": {"schema": schema}}}


def _one_line(node: Any) -> Any:
    """``node`` with each description on one line, as a Go comment carries it."""

    if isinstance(node, list):
        return [_one_line(item) for item in node]
    if not isinstance(node, dict):
        return node
    found = {key: _one_line(value) for key, value in node.items()}
    if isinstance(found.get("description"), str):
        found["description"] = " ".join(found["description"].split())
    return found


def paths(
    actions: Iterable[Any], roots: Iterable[Any], registry: Collection[str]
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """The contract's paths, one POST per action, and every component they and
    ``roots`` name beside the ``registry``'s, from the types that declare them.

    A type filed under a registry component's name is that component. An
    enumeration the controller names no constants of is written where it is
    used.
    """

    actions = sorted(actions, key=lambda action: action.name)
    kinds: dict[str, Any] = {f"root {index}": root for index, root in enumerate(roots)}
    for action in actions:
        kinds |= {f"{action.name} answer": action.answer, f"{action.name} query": action.query}
        if action.body is not None:
            kinds[f"{action.name} payload"] = action.body
    said, defined = json_schemas(kinds, mode="validation", ref_template=REFERENCE + "{model}")
    inline = {
        name: schema
        for name, schema in defined.items()
        if "enum" in schema and "x-enum-varnames" not in schema and name not in registry
    }
    found: dict[str, Any] = {}
    for action in actions:
        operation: dict[str, Any] = {"operationId": action.name, "summary": action.summary}
        query = defined[action.query.__name__]
        if query.get("properties"):
            operation["parameters"] = [
                {
                    "name": name,
                    "in": "query",
                    "required": name in query.get("required", ()),
                    "description": member["description"],
                    # A default is the component's or HQ's, never the caller's to send.
                    "schema": {
                        key: value for key, value in _clean(member, {}).items() if key not in ("description", "default")
                    },
                }
                for name, member in query["properties"].items()
            ]
        if action.body is not None:
            operation["requestBody"] = {"required": True, **_json(_clean(said[f"{action.name} payload"], {}, inline))}
        operation["responses"] = {
            "200": {"description": "The action's answer.", **_json(_clean(said[f"{action.name} answer"], {}, inline))},
            "default": _REFUSED,
        }
        found[f"/{action.name}"] = {"post": operation}
    # Only what the paths and roots reach: a query is said as its parameters,
    # and a registry component's own parts are the registry's.
    reached: dict[str, dict[str, Any]] = {}
    waiting = [found, *(said[key] for key in said if key.startswith("root "))]
    while waiting:
        for node in schema_nodes(waiting.pop()):
            name = str(node.get("$ref", "")).removeprefix(REFERENCE)
            if name in defined and name not in registry and name not in inline and name not in reached:
                reached[name] = _clean(defined[name], {}, inline)
                waiting.append(reached[name])
    return _one_line(found), _one_line(reached)


# ---------------------------------------------------------------- connections

CONNECTIONS_TITLE = "HQ controller connections"


def setting_key(name: str) -> str:
    """A setting's member name in the connections document."""

    return name.lower()


# A secret setting's Go type, which prints and encodes redacted.
SECRET_GO_TYPE: JsonDict = {
    "x-go-type": "secret.Value",
    "x-go-type-import": {"path": "github.com/joeseverino/severino-hq/controller/internal/secret"},
}


class Store(BaseModel):
    """References to a connection's credential: its vault, its item, and the
    bootstrap item that mints a replacement."""

    model_config = ConfigDict(extra="forbid")

    vault: str
    item: str
    bootstrap: str = ""


def _setting(setting: Setting) -> Any:
    extra: JsonDict = {"x-go-name": go_name(setting.name), "x-oapi-codegen-extra-tags": {"setting": setting.name}}
    if setting.secret:
        extra |= SECRET_GO_TYPE
    default: Any = "" if setting.optional else ...
    return (str, Field(default, description=setting.holds or None, json_schema_extra=extra))


def _document() -> type[BaseModel]:
    """The connections document: a connection states who it is for and holds
    its settings under the one shape it arrived in."""

    def shape(name: str, shape: ConnectionShape) -> Any:
        settings = create_model(
            go_name(name),
            __config__=ConfigDict(extra="forbid"),
            __doc__=f"The settings a connection of the {shape.name} shape arrives with.",
            **{setting_key(setting.name): _setting(setting) for setting in shape.settings},
        )
        member: JsonDict = {"x-go-name": go_name(name), "x-go-type-skip-optional-pointer": False}
        return (settings, Field(None, json_schema_extra=member))

    connection = create_model(
        "Connection",
        __config__=ConfigDict(extra="forbid"),
        __doc__="One connection: its reference, provider, credential store and settings, "
        "and whether HQ may change things through it.",
        ref=str,
        provider=str,
        manages=bool,
        store=Store,
        **{each.name: shape(name, each) for name, each in SHAPES.items()},
    )
    # A list of a type built here, which no annotation can name.
    connections: Any = GenericAlias(list, (connection,))
    return create_model(
        "Document",
        __config__=ConfigDict(extra="forbid"),
        __doc__="Every connection the controller may open.",
        schema_version=int,
        connections=connections,
    )


def connections_document() -> dict[str, Any]:
    """The schema of the document that carries connections to the controller.

    The renderer writes the document and the controller reads it, both through
    the types generated from this.
    """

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
        "components": {"schemas": dict(sorted(components("Document", _document(), owner="").items()))},
    }
