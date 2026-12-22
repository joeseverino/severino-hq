"""Contract tests for the one compiled integration graph."""

import os
from dataclasses import dataclass
from typing import TypedDict
from unittest import mock

from django.test import TestCase

from hq.domains.projects.models import Project
from hq.domains.projects.specs import ProjectQuery
from hq.platform.application.projection import page_of

from ..capabilities import CapabilitySpec, describe_capabilities
from ..command_center import command_center
from ..command_target import Target
from ..compiled_graph import compiled
from ..connections.reachable import ConnectionAbility, ConnectionSpec, describe_connections
from ..integration_specs import ListRead
from ..integration_testing import override_integration_graph
from ..integrations import (
    IntegrationGraphError,
    compile_integration_graph,
    held_graph,
)
from ..record_errors import RecordNotFound
from ..resources import EmptyQuery, ResourceSpec, describe_resources
from ..search_contracts import SearchDefinition
from ..security import Capability, Principal


class SyntheticRecord(TypedDict):
    name: str


@dataclass(frozen=True, slots=True)
class SyntheticCommand:
    pass


def execute_synthetic(command, *, principal):
    return {"ok": True}


def execute_targeted(command, *, principal, current):
    return {"ok": True}


def target(**declared):
    return Target(noun="record", find=str, sent_as="slug", **declared)


class IntegrationGraphTests(TestCase):
    def test_compilation_is_query_free_and_immutable(self):
        with self.assertNumQueries(0):
            graph = held_graph()

        self.assertIsInstance(graph.capabilities, frozendict)
        self.assertIsInstance(graph.resources, frozendict)
        self.assertIsInstance(graph.connections, frozendict)
        self.assertIsInstance(graph.search, frozendict)

    def test_the_composed_graph_is_compiled_once(self):
        self.assertIs(held_graph(), held_graph())

    def test_the_graph_follows_the_installed_set_with_nothing_cleared(self):
        """The graph is keyed on what the composition is read from: an
        extension installed is in the next graph, and gone once it is not."""

        installed = os.environ.get("SEVERINO_HQ_PLUGINS", "")
        example = "tests.fixtures.example_hq_plugin"
        environment = {
            "SEVERINO_HQ_PLUGINS": ",".join(part for part in (installed, f"{example}.plugin:plugin") if part),
            # A fixture has no signed approval to be admitted by.
            "SEVERINO_HQ_REQUIRE_PLUGIN_ADMISSION": "0",
        }
        lookup = "example.lookup.run"
        self.assertNotIn(lookup, held_graph().capabilities)
        with mock.patch.dict(os.environ, environment):
            self.assertIn(lookup, held_graph().capabilities)
        self.assertNotIn(lookup, held_graph().capabilities)

    def test_no_command_but_an_adopted_procedure_is_named_as_one(self):
        from dataclasses import replace
        from unittest.mock import patch

        from ..records.commands import capability_specs

        specs = capability_specs()
        squatter = replace(specs[0], name="automation.example.check.run")
        with (
            patch("hq.platform.application.compiled_graph.record_capability_specs", return_value=(*specs, squatter)),
            self.assertRaises(IntegrationGraphError) as raised,
        ):
            compiled.cache_clear()
            held_graph()

        self.assertEqual([v.code for v in raised.exception.violations], ["capability_in_procedure_namespace"])

    def test_compilation_reports_every_cross_spec_violation_together(self):
        resource = ResourceSpec(
            "example.records",
            "Records",
            "Synthetic records.",
            Capability.READ,
            listing=ListRead(lambda **kwargs: page_of([]), ProjectQuery, SyntheticRecord),
        )
        capabilities = (
            CapabilitySpec(
                "example.missing.read",
                "Read a missing resource.",
                "read",
                Capability.READ,
                SyntheticCommand,
                execute_synthetic,
                subject_resource="example.missing",
            ),
            CapabilitySpec(
                "example.records.update",
                "Update synthetic records.",
                "remote_write",
                Capability.READ,
                SyntheticCommand,
                execute_targeted,
                target(resource=resource.name, query=(("unknown", "value"),)),
            ),
        )
        connection = ConnectionSpec(
            "example.gateway",
            "Gateway",
            "Synthetic gateway.",
            Capability.READ,
            lambda: (),
            abilities=(
                ConnectionAbility(
                    "missing.read",
                    "Read missing data",
                    "Read through a dangling edge.",
                    capability="example.unknown",
                    subject_resource="example.unknown",
                ),
            ),
        )

        with self.assertRaises(IntegrationGraphError) as raised:
            compile_integration_graph(
                capabilities=capabilities,
                resources=(resource,),
                connections=(connection,),
            )

        self.assertEqual(
            [violation.code for violation in raised.exception.violations],
            [
                "capability.unknown_resource",
                "capability.invalid_target_query",
                "connection.unknown_capability",
                "connection.unknown_resource",
            ],
        )
        self.assertIn("example.missing", str(raised.exception))
        self.assertIn("example.unknown", str(raised.exception))

    def test_two_commands_one_connection_offers_may_not_say_the_same_words(self):
        capabilities = tuple(
            CapabilitySpec(
                f"example.lookup.{name}.read",
                "Look something up.",
                "read",
                Capability.READ,
                SyntheticCommand,
                execute_synthetic,
                label=f"Look up {name}",
                verb="Look up",
            )
            for name in ("name", "address")
        )
        connection = ConnectionSpec(
            "example.resolver",
            "Resolver",
            "Synthetic resolver.",
            Capability.READ,
            lambda: (),
            abilities=tuple(
                ConnectionAbility(f"lookup.{name}", f"Look up {name}", "Look it up.", capability=spec.name)
                for name, spec in zip(("name", "address"), capabilities, strict=True)
            ),
        )

        with self.assertRaises(IntegrationGraphError) as raised:
            compile_integration_graph(capabilities=capabilities, resources=(), connections=(connection,))

        (violation,) = raised.exception.violations
        self.assertEqual(violation.code, "connection.repeated_words")
        self.assertEqual(set(violation.subjects), {"example.resolver", *(spec.name for spec in capabilities)})

    def test_an_effect_nothing_declares_is_refused_where_it_is_written(self):
        # Imported where it runs, so this module imports at a base without it.
        from ..contracts import Effect

        for build in (
            lambda effect: CapabilitySpec(
                "example.bad.read", "Bad effect.", effect, Capability.READ, SyntheticCommand, execute_synthetic
            ),
            lambda effect: ConnectionAbility("example.bad", "Bad", "Bad effect.", effect=effect),
        ):
            with self.assertRaises(ValueError):
                build("maybe_writes")
            self.assertIs(build("destructive").effect, Effect.DESTRUCTIVE)

    def test_compilation_reports_intrinsic_and_duplicate_violations_together(self):
        valid = CapabilitySpec(
            "example.read",
            "Read examples.",
            "read",
            Capability.READ,
            SyntheticCommand,
            execute_synthetic,
        )
        malformed_capability = CapabilitySpec(
            "example.bad.read",
            "Bad variants.",
            "read",
            Capability.READ,
            SyntheticCommand,
            execute_synthetic,
            variants=(("", "Read"),),
        )
        malformed_resource = ResourceSpec("example.empty", "Empty", "Exposes nothing.", Capability.READ)
        malformed_connection = ConnectionSpec(
            "example.gateway",
            "Gateway",
            "Synthetic gateway.",
            Capability.READ,
            lambda: (),
            documentation_url="javascript:alert(1)",
        )

        with self.assertRaises(IntegrationGraphError) as raised:
            compile_integration_graph(
                capabilities=(valid, valid, malformed_capability),
                resources=(malformed_resource,),
                connections=(malformed_connection,),
            )

        self.assertEqual(
            [violation.code for violation in raised.exception.violations],
            [
                "invalid.capability",
                "duplicate.capability",
                "invalid.resource",
                "invalid.connection",
            ],
        )
        self.assertIn("names each variant once", str(raised.exception))
        self.assertIn("exposes no operations", str(raised.exception))
        self.assertIn("invalid documentation URL", str(raised.exception))

    def test_what_a_command_wants_names_its_target_exactly_when_it_takes_one(self):
        def wanting(name, wants, acts_on=None):
            handler = execute_targeted if acts_on else execute_synthetic
            return CapabilitySpec(
                name, "Example.", "remote_write", Capability.READ, SyntheticCommand, handler, acts_on, wants=wants
            )

        refused = (
            wanting("example.untargeted.set", "keep {target}"),
            wanting("example.missing.set", "keep the note", target()),
            wanting("example.twice.set", "move {target} beside {target}", target()),
            wanting("example.other.set", "keep {note}", target()),
        )
        with self.assertRaises(IntegrationGraphError) as raised:
            compile_integration_graph(
                capabilities=(wanting("example.keep.set", "keep the note {target}", target()), *refused),
                resources=(),
                connections=(),
            )

        self.assertEqual(
            [violation.code for violation in raised.exception.violations], ["invalid.capability"] * len(refused)
        )

    def test_non_spec_contributions_are_named_without_aborting_compilation(self):
        with self.assertRaises(IntegrationGraphError) as raised:
            compile_integration_graph(
                capabilities=(object(),),
                resources=("not a resource",),
                connections=(None,),
            )

        self.assertEqual(
            [violation.code for violation in raised.exception.violations],
            ["invalid.capability", "invalid.resource", "invalid.connection"],
        )
        self.assertIn("returned object, expected CapabilitySpec", str(raised.exception))
        self.assertIn("returned str, expected ResourceSpec", str(raised.exception))
        self.assertIn("returned NoneType, expected ConnectionSpec", str(raised.exception))

    def test_standalone_search_is_part_of_the_compiled_graph(self):
        definition = SearchDefinition("example.records", Project, "slug", ("name",))

        graph = compile_integration_graph(capabilities=(), resources=(), connections=(), search=(definition,))

        self.assertIs(graph.search[definition.scope], definition)

    def test_resource_and_standalone_search_scopes_cannot_collide(self):
        definition = SearchDefinition("example.records", Project, "slug", ("name",))
        resource = ResourceSpec(
            "example.records",
            "Records",
            "Synthetic records.",
            Capability.READ,
            search=definition,
        )

        with self.assertRaises(IntegrationGraphError) as raised:
            compile_integration_graph(
                capabilities=(),
                resources=(resource,),
                connections=(),
                search=(definition,),
            )

        self.assertEqual(
            [violation.code for violation in raised.exception.violations],
            ["duplicate.search"],
        )

    def test_invalid_search_contributions_name_their_origin_and_type(self):
        resource = ResourceSpec(
            "example.records",
            "Records",
            "Synthetic records.",
            Capability.READ,
            search="not a definition",
        )

        with self.assertRaises(IntegrationGraphError) as raised:
            compile_integration_graph(
                capabilities=(),
                resources=(resource,),
                connections=(),
                search=(object(),),
            )

        self.assertEqual(
            [violation.code for violation in raised.exception.violations],
            ["invalid.resource", "search.invalid_definition"],
        )
        self.assertIn("invalid search definition", str(raised.exception))
        self.assertEqual(
            raised.exception.violations[1].subjects,
            ("standalone contribution 0 returned object",),
        )

    def test_a_connection_emits_its_capability_edge_once(self):
        graph = held_graph()
        registries = graph.connections["hq.public_registries"]
        lookup = next(ability for ability in registries.abilities if ability.capability == "lookup.name.read")

        self.assertIs(graph.capabilities[lookup.capability], graph.capabilities["lookup.name.read"])

    def test_every_projection_sees_one_synthetic_contribution(self):
        resource = ResourceSpec(
            "example.records",
            "Synthetic records",
            "Synthetic extension records.",
            Capability.READ,
            listing=ListRead(lambda: page_of([]), EmptyQuery, SyntheticRecord),
        )
        capability = CapabilitySpec(
            "example.records.refresh",
            "Refresh synthetic extension records.",
            "read",
            Capability.READ,
            SyntheticCommand,
            execute_synthetic,
            subject_resource=resource.name,
        )
        connection = ConnectionSpec(
            "example.gateway",
            "Synthetic gateway",
            "Synthetic extension boundary.",
            Capability.READ,
            lambda: (),
            abilities=(
                ConnectionAbility(
                    "records.refresh",
                    "Refresh synthetic records",
                    "Read current synthetic records.",
                    capability=capability.name,
                    subject_resource=resource.name,
                ),
            ),
        )
        principal = Principal("operator", "test", frozenset({Capability.READ}))
        graph = compile_integration_graph(
            capabilities=(capability,),
            resources=(resource,),
            connections=(connection,),
        )

        with override_integration_graph(graph):
            discovery = command_center("synthetic", principal=principal)

            self.assertIn(capability.name, graph.capabilities)
            self.assertIn(resource.name, graph.resources)
            self.assertIn(connection.name, graph.connections)
            self.assertIn(
                capability.name,
                {item["name"] for item in describe_capabilities(principal=principal)["capabilities"]},
            )
            self.assertIn(
                resource.name,
                {item["name"] for item in describe_resources()["resources"]},
            )
            self.assertIn(
                connection.name,
                {item["name"] for item in describe_connections()["connections"]},
            )
            self.assertEqual(
                {item.name for group in ("resources", "commands", "connections") for item in discovery[group]},
                {resource.name, capability.name, connection.name},
            )


class ConnectionCatalogTests(TestCase):
    def test_the_catalog_says_what_each_ability_is_and_the_family_named_what_it_needs(self):
        ability = ConnectionAbility(
            "example.read", "Read examples", "Reads the examples.", grant="scoped", required_scopes=("example:read",)
        )
        connection = ConnectionSpec(
            "example.gateway", "Example gateway", "Example gateway.", "read", lambda: (), (ability,)
        )
        with override_integration_graph(
            compile_integration_graph(capabilities=(), resources=(), connections=(connection,))
        ):
            (listed,) = describe_connections()["connections"]
            (named,) = describe_connections(name="example.gateway")["connections"]
            with self.assertRaises(RecordNotFound):
                describe_connections(name="example.missing")

        self.assertEqual(listed["abilities"], [{"name": "example.read", "label": "Read examples", "effect": "read"}])
        (whole,) = named["abilities"]
        self.assertEqual((whole["required_scopes"], whole["grant"]), (["example:read"], "scoped"))
