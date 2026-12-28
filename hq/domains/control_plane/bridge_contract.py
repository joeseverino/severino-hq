"""The controller bridge's contract, emitted whole from HQ's declarations.

``bridge_registry`` builds the registry's schemas, and the bridge's paths and
the messages they carry from its actions (``bridge_actions``) and the types
HQ reads and answers them with. The document is held in memory and written
for the controller's generator: docs/Architecture.md#the-controller.
"""

import json
from functools import cache
from pathlib import Path
from typing import Any

from django.conf import settings

lazy from hq.platform.application.run_outcome import StatedBytes

lazy from .bridge_actions import DECLARED, LINES, BridgeBody, Problem
lazy from .bridge_registry import REFERENCE, connections_document, paths, schemas
lazy from .connection_kinds import renderer_registry
lazy from .observations.contract import member_names, schema_nodes
lazy from .provider_adapters.caddy import PublishAsked
lazy from .provider_adapters.contracts import Landed
lazy from .provider_adapters.github import SaveAsked

INFO = {
    "title": "HQ controller bridge",
    "version": "1.0.0",
    "description": (
        "The contract between Severino HQ and its infrastructure controller. Each path is one bridge action: a "
        "POST over HTTP on HQ's private Unix socket, parameters in the query, the payload as the JSON body, the "
        "answer as JSON, and a refusal as an RFC 9457 problem. HQ emits it whole from its declarations: each "
        "action's, the types it reads and answers the messages with, and its provider registry's. Go types and "
        "the controller's client are generated from this document."
    ),
}


@cache
def contract() -> dict[str, Any]:
    """The bridge's OpenAPI document.

    A reference to a component nothing declares is an error: a message cannot
    name a schema that is not there.
    """

    registry = schemas()
    found, messages = paths(
        DECLARED.values(), (Problem, BridgeBody, StatedBytes, Landed, PublishAsked, SaveAsked, *LINES), registry
    )
    document: dict[str, Any] = {
        "openapi": "3.2.0",
        "info": INFO,
        "paths": found,
        "components": {"schemas": dict(sorted({**registry, **messages}.items()))},
    }
    declared = document["components"]["schemas"]
    missing = sorted(
        {
            reference
            for node in schema_nodes(document)
            if isinstance(reference := node.get("$ref"), str) and reference.removeprefix(REFERENCE) not in declared
        }
    )
    if missing:
        raise ValueError(f"the bridge contract refers to schemas nothing declares: {missing}")
    return document


def render(document: dict[str, Any]) -> str:
    """A document as the file that carries it."""

    return json.dumps(document, indent=2) + "\n"


def emitted() -> dict[Path, str]:
    """Every file written from the registry, with its content.

    Each path is named only here, so no Python reads a fact back from a file
    it writes: the controller's generator and the secret renderer read them.
    """

    root = Path(settings.BASE_DIR)
    return {
        root / "controller/api/hq-controller.openapi.json": render(contract()),
        root / "controller/api/hq-connections.openapi.json": render(connections_document()),
        root / "hq/config/controller-connections.json": render(renderer_registry()),
    }


@cache
def declared_names() -> frozenset[str]:
    """Every name the contract gives a member or a key: its properties, its
    query parameters, the kinds a sweep's inventory is keyed by, and the parts
    a reading's alert counts are keyed by.

    Each is the contract's own word, so the bridge's door never strikes one
    as a member named as a secret; a member the contract leaves open still is.
    """

    schemas = contract()["components"]["schemas"]
    keys = ("ResourceKind", "SweptKind", "ReadingPartName")
    kinds = (kind for name in keys for kind in schemas[name]["enum"])
    parameters = (
        parameter["name"] for item in contract()["paths"].values() for parameter in item["post"].get("parameters", ())
    )
    return frozenset((*member_names(schemas), *kinds, *parameters))
