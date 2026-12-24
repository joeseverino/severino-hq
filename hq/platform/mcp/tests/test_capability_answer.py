"""The catalogs an agent finds its calls in: each entry says, for the caller,
whether it is permitted; describe_capabilities answers an index until a name
or a resource narrows it, and a narrowed answer holds each schema definition
once."""

from unittest import mock

from asgiref.sync import async_to_sync
from django.test import TestCase
from pydantic import ValidationError

from hq.platform.api.tests.doors import Caller, at_the_door, each_door
from hq.platform.application import capabilities
from hq.platform.application.capabilities import describe_capabilities
from hq.platform.application.integration_specs import IDEMPOTENCY_FIELD, IDEMPOTENCY_FIELD_SCHEMA
from hq.platform.application.record_errors import HostRefusal
from hq.platform.application.resources import describe_resources
from hq.platform.application.security import Principal, operator_capabilities
from hq.platform.core.testing import MCP_READER

from ..identity import set_principal
from ..server import mcp

HOLDER = Principal("example-reader", "mcp", operator_capabilities())
READER = Caller("example-reader", "read")
LOCAL = "#/$defs/"


def _within(value, key):
    """Each value ``value`` holds under ``key``, at any depth."""

    if isinstance(value, dict):
        for name, inner in value.items():
            if name == key:
                yield inner
            yield from _within(inner, key)
    elif isinstance(value, list):
        for inner in value:
            yield from _within(inner, key)


class PermittedTests(TestCase):
    def test_each_entry_is_permitted_exactly_when_the_reader_holds_what_it_requires(self):
        at_the_door(self)
        for tool, key in (
            ("describe_capabilities", "capabilities"),
            ("describe_resources", "resources"),
            ("describe_connections", "connections"),
        ):
            for door in each_door(self, READER, tool):
                with self.subTest(tool), door:
                    entries = door(tool)[key]
                    # The capability and resource indexes name no permission; their full entries do.
                    described = entries
                    if key == "capabilities":
                        described = describe_capabilities(principal=MCP_READER)["capabilities"]
                        # A command only a person can run is not one to grant a token.
                        self.assertFalse({"certificate.upload", "receipt.upload"} & {each["name"] for each in entries})
                    elif key == "resources":
                        described = [describe_resources(name=entry["name"])["resources"][0] for entry in entries]
                    required = {entry["name"]: set(entry["required_capabilities"]) for entry in described}

                    self.assertTrue(entries)
                    # MCP's index states a refusal; the full catalogs say `permitted`. MCP leaves out false.
                    index = (door.name, key) == ("mcp", "capabilities")
                    field, held = ("refused", False) if index else ("permitted", True)
                    self.assertEqual(
                        {entry["name"]: entry.get(field, False) == held for entry in entries},
                        {entry["name"]: required[entry["name"]] <= {"read"} for entry in entries},
                    )


class CapabilityAnswerTests(TestCase):
    def setUp(self):
        self.enterContext(set_principal(HOLDER))
        self.whole = describe_capabilities(principal=HOLDER)["capabilities"]

    def _answered(self, **arguments):
        return async_to_sync(mcp.tools["describe_capabilities"].call)(arguments)

    def test_with_no_narrowing_it_names_every_capability_without_building_a_schema(self):
        with mock.patch.object(capabilities, "capability_schema", wraps=capabilities.capability_schema) as built:
            index = self._answered()["capabilities"]
            built.assert_not_called()
            narrowed = self._answered(name="project")["capabilities"]
        self.assertEqual([call.args[0].name for call in built.call_args_list], [entry["name"] for entry in narrowed])
        self.assertEqual([entry["name"] for entry in index], [entry["name"] for entry in self.whole])
        self.assertFalse(any(entry.get("refused") or "input_schema" in entry for entry in index))

    def test_it_narrows_to_whole_segments_of_a_name_or_to_a_resource_and_refuses_neither(self):
        def names(**arguments):
            return {entry["name"] for entry in self._answered(**arguments)["capabilities"]}

        under = {entry["name"] for entry in self.whole if entry["name"].startswith("infrastructure.")}
        self.assertEqual(names(name="infrastructure"), under)
        self.assertEqual(names(name="infra"), set())
        acting = {entry["name"] for entry in self.whole if entry["resource"] == "infrastructure"}
        self.assertEqual(names(resource="infrastructure"), acting)
        for refused, arguments in (
            (HostRefusal, {"name": "Infrastructure!"}),
            (HostRefusal, {"resource": "example.nothing"}),
            (ValidationError, {"name": 5}),
        ):
            with self.subTest(arguments=arguments), self.assertRaises(refused):
                self._answered(**arguments)

    def test_every_narrowed_schema_reads_as_its_whole_one_with_each_definition_held_once(self):
        whole = {entry["name"]: entry["input_schema"] for entry in self.whole}
        for entry in self.whole:
            # A change is told of the retry key it takes in its payload, and a read of none.
            if entry["effect"].changes:
                schema = whole[entry["name"]]
                keyed = {**schema.get("properties", {}), IDEMPOTENCY_FIELD: IDEMPOTENCY_FIELD_SCHEMA}
                whole[entry["name"]] = {**schema, "properties": keyed}
        for segment in sorted({name.split(".")[0] for name in whole}):
            answer = self._answered(name=segment)
            definitions = answer.get("$defs", {})
            entries = answer["capabilities"]
            self.assertEqual(list(_within(entries, "$defs")), [], "no schema carries definitions of its own")
            refs = {ref.removeprefix(LOCAL) for ref in _within(answer, "$ref") if str(ref).startswith(LOCAL)}
            self.assertLessEqual(refs, set(definitions))
            for entry in entries:
                with self.subTest(capability=entry["name"]):
                    schema = whole[entry["name"]]
                    own = {name: definitions.get(name) for name in schema.get("$defs", {})}
                    self.assertEqual({**entry["input_schema"], **({"$defs": own} if own else {})}, schema)
