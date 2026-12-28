"""Every tool lists the shape of what it answers, and each answer meets it, a refusal as much as a success.

The spec has a server's structured result meet the tool's ``outputSchema``
with no exception for ``isError``, while the SDK's client checks only a
success: so each call here is checked by the client's own validator, whatever
it answered. Each success is held to the type its handler declares, too, on
the data set the showcase serves, so a key the type requires and an answer
lacks fails here. The same calls hold the two other things a tool's
declaration promises: one annotated ``readOnlyHint``, which a client calls
without asking, writes nothing, and the call its schema shows is answered
within the bytes it budgets.
"""

import json

from asgiref.sync import async_to_sync
from django.conf import settings
from django.db import connections
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from mcp import Client
from pydantic import TypeAdapter

from hq.domains.control_plane.models import CapabilityRule
from hq.domains.projects.models import Project
from hq.platform.application.projection import MAX_PAGE_SIZE
from hq.platform.application.security import Principal, operator_capabilities
from hq.platform.core import seeds
from hq.platform.core.example_estate.testing import throwaway_media

from ..contract import served_resources
from ..identity import set_principal
from ..server import mcp
from ..shapes import _schema, _Whole, answer_type, declared, example_call, omission_schema

# An agent holding every grant, an extension's too, so each kind is read rather than refused.
READER = Principal("example-reader", "mcp", operator_capabilities())
WRITER = Principal("example-writer", "mcp", frozenset({"write_projects", "read"}))
# An agent whose changes wait for a person, so a held answer is read too.
HELD = Principal("example-held", "mcp", frozenset({"write_projects", "read"}))
PROJECT = {"name": "Shaped", "slug": "shaped", "status": "active"}
HELD_PROJECT = {"name": "Held", "slug": "held", "status": "active", "idempotency_key": "example-held"}
ARGUMENTS = {
    # One kind, with its list's whole query schema.
    "describe_resources": ({}, {"name": "projects"}),
    "execute_capability": ({"name": "project.create", "payload": PROJECT | {"idempotency_key": "example-shaped"}},),
    # The few it answers with, then all of them, since which are most severe turns on what is installed.
    "get_findings": ({}, {"limit": MAX_PAGE_SIZE}),
}


def _successes(lenses):
    """Each call that answers: a tool's defaults, every kind a resource tool names, and each lens's graph."""

    contract = served_resources()
    for name in mcp.tools:
        if name == "list_resource":
            yield from ((name, {"name": kind.name}) for kind in contract.listable)
        elif name == "get_resource":
            yield name, {"name": "projects", "identifier": "read-only"}
        else:
            yield from ((name, arguments) for arguments in ARGUMENTS.get(name, ({},)))
    yield from (("get_topology", {"lens": lens}) for lens in lenses)


def _refused_a_grant(answers):
    """Each call refused for a grant its principal lacks, so a kind that passed by refusal is named."""

    return [
        (name, arguments)
        for name, arguments, result in answers
        if result.is_error and result.structured_content["error"]["code"] in {"forbidden", "insufficient_scope"}
    ]


def _refusals():
    """A call to each tool that is refused: an argument it does not take, and a record that is not there."""

    yield from ((name, {"example_unknown": 1}) for name in mcp.tools)
    yield from (
        ("get_resource", {"name": kind.name, "identifier": "example-absent"}) for kind in served_resources().addressable
    )
    yield "execute_capability", {"name": "example.missing", "payload": {}}


def _writes(queries):
    """Each write among ``queries``, but the cache's, which is HQ's record of nothing."""

    cache = {entry["LOCATION"].lower() for entry in settings.CACHES.values() if "LOCATION" in entry}
    said = [query["sql"].lower() for query in queries]
    return [
        sql
        for sql in said
        if sql.lstrip().startswith(("insert", "update", "delete", "replace"))
        and not any(table in sql for table in cache)
    ]


def _field(schema, key):
    """A field by the shape that names it, so a shape two answers share is proven by either."""

    return json.dumps(schema, sort_keys=True), key


def _branches(schema):
    """``schema`` and each schema an ``anyOf`` in it offers, read whole."""

    if not isinstance(schema, dict):
        return
    yield schema
    for branch in schema.get("anyOf") or ():
        yield from _branches(branch)


def _is(schema, kind):
    named = schema.get("type")
    return named == kind or (isinstance(named, list) and kind in named)


def _named(schema, path):
    """Each field ``schema`` names only some answers hold, at any depth and in
    any branch, and where it first sits. A required one is the validator's,
    which refuses an answer that lacks it, and one whose default the shape
    states is held at that default wherever its parent is, left out or not."""

    for shape in _branches(schema):
        for key, inner in (shape.get("properties") or {}).items():
            if key not in shape.get("required", ()) and "default" not in inner:
                yield _field(shape, key), f"{path}.{key}"
            yield from _named(inner, f"{path}.{key}")
        if _is(shape, "array"):
            yield from _named(shape.get("items"), f"{path}[]")


def _held(schema, value, path, held):
    """Add each field ``schema`` names that ``value`` holds, by where it sits."""

    for shape in _branches(schema):
        if isinstance(value, dict):
            for key, inner in (shape.get("properties") or {}).items():
                if key in value:
                    held.add(_field(shape, key))
                    _held(inner, value[key], f"{path}.{key}", held)
        elif _is(shape, "array") and isinstance(value, list):
            for item in value:
                _held(shape.get("items"), item, f"{path}[]", held)


def _unheld(listed, answers):
    """Where each field a listed tool's success shape names sits, when no
    successful answer among ``answers`` holds it, its left-out fields
    restored."""

    successes = {tool.name: tool.output_schema["anyOf"][0] for tool in listed}
    named = dict(field for name, schema in successes.items() for field in _named(schema, name))
    held: set[tuple[str, str]] = set()
    for name, _arguments, result in answers:
        if not result.is_error:
            _held(successes[name], _restored(name, result.structured_content), name, held)
    return sorted(where for field, where in named.items() if field not in held)


def _pairs(whole, said, key):
    """``whole`` and ``said`` side by side, and each pair of choices they offer, where ``key`` is in both."""

    found = [(whole, said)] if key in whole else []
    for choice in ("anyOf", "oneOf", "allOf"):
        for inner in zip(whole.get(choice) or (), said.get(choice) or (), strict=True):
            found += _pairs(*inner, key)
    return found


def _fits(value, whole, said):
    fields = whole["properties"]
    closed = whole.get("additionalProperties") is False
    # A field one shape fixes (a call's tool) tells the members of a union apart.
    fixed = all(value[name] == field["const"] for name, field in fields.items() if "const" in field and name in value)
    return (
        fixed
        and (not closed or set(value) <= set(fields))
        and all(name in value or "default" in said["properties"][name] for name in whole.get("required", ()))
    )


def _filled(value, whole, said):
    """``value`` with each field its type requires and it left out given the
    default ``said`` states, the shape it fits read first."""

    if isinstance(value, list):
        arrays = _pairs(whole, said, "items")
        if len(arrays) != 1:
            return value
        ((shape, stated),) = arrays
        return [_filled(item, shape["items"], stated["items"]) for item in value]
    if not isinstance(value, dict):
        return value
    for shape, stated in _pairs(whole, said, "properties"):
        if _fits(value, shape, stated):
            return _filled_object(value, shape, stated)
    maps = [
        pair
        for pair in _pairs(whole, said, "additionalProperties")
        if isinstance(pair[0]["additionalProperties"], dict)
    ]
    if len(maps) == 1:
        ((shape, stated),) = maps
        return {
            key: _filled(inner, shape["additionalProperties"], stated["additionalProperties"])
            for key, inner in value.items()
        }
    return value


def _filled_object(value, shape, stated):
    fields, defaults = shape["properties"], stated["properties"]
    missing = {name: defaults[name]["default"] for name in shape.get("required", ()) if name not in value}
    return {
        key: _filled(inner, fields[key], defaults[key]) if key in fields else inner
        for key, inner in {**value, **missing}.items()
    }


def _restored(name, value):
    """``name``'s answer ``value`` with each field its type requires and it left out at its default given back."""

    kind = answer_type(mcp.tools[name].handler)
    # Every part typed as the API document types it, before any default is stated.
    return _filled(value, _schema(kind, _Whole), omission_schema(kind))


class OutputShapeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # The estate the showcase serves, so every list an answer holds has items whose fields are read.
        with throwaway_media(), seeds.built("showcase"):
            pass
        Project.objects.create(name="Read only", slug="read-only")
        CapabilityRule.objects.create(subject=HELD.actor, capability="project.create", rule="approve")

    def _checked(self, principal, calls):
        """Each call's result, checked against its tool's listed outputSchema by the SDK's client."""

        # The connection itself, whose log the event loop may read where it may not ask.
        asked = connections["default"]

        async def run():
            answered = []
            async with Client(mcp.server) as client:
                listed = (await client.list_tools()).tools
                for name, arguments in calls:
                    asked.queries_log.clear()
                    result = await client.call_tool(name, arguments)
                    ran = list(asked.queries_log)
                    code = result.structured_content["error"]["code"] if result.is_error else None
                    # A refused call ran nothing of the tool: a denial's row is the refusal's record.
                    if mcp.tools[name].annotations["readOnlyHint"] and code in {None, "not_found"}:
                        with self.subTest(tool=name, arguments=arguments):
                            self.assertEqual(_writes(ran), [], "annotated readOnlyHint and wrote")
                    # The client checks a success itself; a refusal only on asking.
                    await client.session.validate_tool_result(name, result)
                    answered.append((name, arguments, result))
            return listed, answered

        with set_principal(principal), CaptureQueriesContext(asked):
            return async_to_sync(run)()

    def test_every_tool_lists_an_output_shape_and_answers_its_example_within_its_budget(self):
        examples = [(name, example_call(tool.input_schema)) for name, tool in mcp.tools.items()]
        listed, answered = self._checked(READER, examples)

        for tool, (name, _arguments, result) in zip(listed, answered, strict=True):
            with self.subTest(tool=name):
                self.assertIsNotNone(tool.output_schema)
                self.assertFalse(result.is_error, result.structured_content)
                size = len(result.content[0].text.encode())
                self.assertLessEqual(size, declared(mcp.tools[name].handler).budget.bytes)

    def test_every_answer_meets_its_tools_shape_success_and_refusal_alike(self):
        listed, first = self._checked(READER, [("get_topology", {})])
        lenses = [lens["name"] for lens in first[0][2].structured_content["lenses"]]
        writes = [(name, arguments) for name, arguments in _successes(lenses) if name == "execute_capability"]
        reads = [(name, arguments) for name, arguments in _successes(lenses) if name != "execute_capability"]

        _, answered = self._checked(READER, [*reads, *_refusals()])
        self.assertEqual(_refused_a_grant(answered[: len(reads)]), [], "READER holds every grant, an extension's too")
        _, written = self._checked(WRITER, writes)
        _, held = self._checked(HELD, [("execute_capability", {"name": "project.create", "payload": HELD_PROJECT})])
        self.assertEqual(held[0][2].structured_content.get("status"), "awaiting_approval")
        written += held

        succeeded = {name for name, _, result in [*answered, *written] if not result.is_error}
        refused = {name for name, _, result in answered if result.is_error}
        # Each tool's success and its refusal were both read, so neither half passes unread.
        self.assertEqual(succeeded, set(mcp.tools))
        self.assertEqual(refused, set(mcp.tools))
        # A field a shape names is one an answer holds: each answer holds those
        # its record requires, as the validator checked, and some answer holds
        # every one, so no shape names a field nothing answers.
        # A trace from a node a lens holds, so a graph's edges are read too.
        nodes = [
            node["id"]
            for name, _arguments, result in answered
            if name == "get_topology" and not result.is_error
            for node in result.structured_content.get("nodes") or ()
        ]
        _, traced = self._checked(READER, [("get_topology", {"focus": nodes[0]})])
        answered += traced
        self.maxDiff = None
        self.assertEqual(_unheld(listed, [*answered, *written]), [], "a field a shape names that no answer holds")
        # Each success is of the type its handler declares: a key the type
        # requires is one the answer holds, as Pydantic reads the type.
        types = {name: TypeAdapter(answer_type(tool.handler)) for name, tool in mcp.tools.items()}
        for name, arguments, result in [*answered, *written]:
            if not result.is_error:
                with self.subTest(tool=name, arguments=arguments):
                    types[name].validate_python(_restored(name, result.structured_content))
