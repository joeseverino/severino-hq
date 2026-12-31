"""Contract tests for the one compiled integration graph."""

import os
from dataclasses import dataclass
from typing import TypedDict
from unittest import mock

from django.test import TestCase
from pydantic import BaseModel, ConfigDict, Field, with_config

from hq.domains.projects.models import Project
from hq.platform.application.projection import page_of

from ..capabilities import CapabilitySpec
from ..command_target import Target
from ..compiled_graph import compiled
from ..connections.reachable import ConnectionAbility, ConnectionSpec, describe_connections
from ..contracts import Closed
from ..integration_specs import ListRead
from ..integration_testing import override_integration_graph
from ..integrations import (
    IntegrationGraphError,
    compile_integration_graph,
    held_graph,
)
from ..record_errors import RecordNotFound
from ..resources import EmptyQuery, ResourceSpec
from ..search_contracts import SearchDefinition
from ..security import Capability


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


def command(name="example.read", *, acts_on=None, **declared):
    handler = execute_targeted if acts_on else execute_synthetic
    effect = "remote_write" if acts_on or "wants" in declared else "read"
    return CapabilitySpec(name, "Example.", effect, Capability.READ, SyntheticCommand, handler, acts_on, **declared)


def kind(**declared):
    return ResourceSpec("example.records", "Records", "Example.", Capability.READ, **declared)


def gateway(*abilities, **declared):
    """A connection that offers one ability for each of ``abilities``, as it is declared."""

    offered = tuple(
        ConnectionAbility(f"example.read_{at}", f"Example {at}", "Example.", grant="none", **ability)
        for at, ability in enumerate(abilities)
    )
    return ConnectionSpec(
        "example.gateway", "Gateway", "Example.", Capability.READ, tuple, abilities=offered, **declared
    )


class NamesFields(Closed):
    fields: str = ""


class AliasesFields(Closed):
    keys: str = Field("", alias="fields")


class OpenToAnyFilter(BaseModel):
    status: str = ""


def listed(name, *, query=EmptyQuery, item=SyntheticRecord, fields=()):
    """A kind whose list is declared so."""

    read = ListRead(lambda **_asked: page_of([]), query, item, fields=fields)
    return ResourceSpec(f"example.{name}", "Records", "Example.", Capability.READ, listing=read)


MISLISTED = {
    "repeats a field": listed("repeated", fields=("name", "name")),
    "names a part of one": listed("dotted", fields=("parts.name",)),
    "names no field": listed("blank", fields=("",)),
    "names one its item has not got": listed("undeclared", fields=("body",)),
    "says no type of item": listed("untyped", item=dict),
    "takes the selection's name": listed("named", query=NamesFields),
    "takes it by an alias": listed("aliased", query=AliasesFields),
    "drops a filter it does not declare": listed("open", query=OpenToAnyFilter),
}
LISTED = kind(listing=ListRead(lambda **_asked: page_of([]), item=SyntheticRecord))
SEARCHED = SearchDefinition("example.records", Project, "slug", ("name",))
ALIKE = tuple(command(f"example.{name}.read", label=f"Look up {name}", verb="Look up") for name in ("name", "address"))
MISWORDED = (
    command("example.untargeted.set", wants="keep {target}"),
    command("example.missing.set", wants="keep the note", acts_on=target()),
    command("example.twice.set", wants="move {target} beside {target}", acts_on=target()),
    command("example.other.set", wants="keep {note}", acts_on=target()),
)
# What is contributed, each violation the compiler names in order, and what its refusal says of them.
REFUSED = {
    "links that lead nowhere": (
        {
            "capabilities": (
                command("example.missing.read", subject_resource="example.missing"),
                command("example.records.update", acts_on=target(resource=LISTED.name, query=(("unknown", "value"),))),
            ),
            "resources": (LISTED,),
            "connections": (gateway({"capability": "example.unknown", "subject_resource": "example.unknown"}),),
        },
        (
            "capability.unknown_resource",
            "capability.invalid_target_query",
            "connection.unknown_capability",
            "connection.unknown_resource",
        ),
        ("example.missing", "example.unknown"),
    ),
    "two commands one connection offers in the same words": (
        {"capabilities": ALIKE, "connections": (gateway(*({"capability": each.name} for each in ALIKE)),)},
        ("connection.repeated_words",),
        ("example.gateway", *(each.name for each in ALIKE)),
    ),
    "what is wrong in itself, beside a name taken twice": (
        {
            "capabilities": (command(), command(), command("example.bad.read", variants=(("", "Read"),))),
            "resources": (kind(),),
            "connections": (gateway(documentation_url="javascript:alert(1)"),),
        },
        ("invalid.capability", "duplicate.capability", "invalid.resource", "invalid.connection"),
        ("names each variant once", "exposes no operations", "invalid documentation URL"),
    ),
    "what a command wants, naming its target where it takes none or not exactly once": (
        {"capabilities": (command("example.keep.set", wants="keep the note {target}", acts_on=target()), *MISWORDED)},
        ("invalid.capability",) * len(MISWORDED),
        tuple(each.name for each in MISWORDED),
    ),
    "what is no spec": (
        {"capabilities": (object(),), "resources": ("not a resource",), "connections": (None,)},
        ("invalid.capability", "invalid.resource", "invalid.connection"),
        (
            "returned object, expected CapabilitySpec",
            "returned str, expected ResourceSpec",
            "returned NoneType, expected ConnectionSpec",
        ),
    ),
    "a search under the name of a resource's": (
        {"resources": (kind(search=SEARCHED),), "search": (SEARCHED,)},
        ("duplicate.search",),
        ("example.records",),
    ),
    "what is no search": (
        {"resources": (kind(search="not a definition"),), "search": (object(),)},
        ("invalid.resource", "search.invalid_definition"),
        ("invalid search definition", "standalone contribution 0 returned object"),
    ),
    "a list whose fields, item or filters could not be answered": (
        {"resources": tuple(MISLISTED.values())},
        ("invalid.resource",) * len(MISLISTED),
        (
            *(each.name for each in MISLISTED.values()),
            "must be the unique top-level names",
            "['body'] are not keys of its item",
            "must type its list read with a TypedDict",
            "may not declare 'fields'",
            "must refuse a filter it does not declare",
        ),
    ),
    "a governed kind that is no kind": (
        {"connections": (gateway({"governs_kinds": ("not a dotted kind",)}),)},
        ("invalid.connection",),
        ("invalid governed kinds",),
    ),
}


class IntegrationGraphTests(TestCase):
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
        self.assertIs(held_graph(), held_graph(), "compiled once while the set stands")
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

    def test_what_does_not_hold_together_is_refused_with_every_other_violation_at_once(self):
        nothing = {"capabilities": (), "resources": (), "connections": ()}
        for case, (contributed, codes, said) in REFUSED.items():
            with self.subTest(case):
                with self.assertRaises(IntegrationGraphError) as raised:
                    compile_integration_graph(**nothing | contributed)
                self.assertEqual(tuple(each.code for each in raised.exception.violations), codes)
                self.assertEqual([words for words in said if words not in str(raised.exception)], [])

    def test_an_effect_nothing_declares_is_refused_where_it_is_written(self):
        # Imported where it runs, so this module imports at a base without it.
        from ..contracts import Effect

        for build in (
            lambda effect: CapabilitySpec(
                "example.bad.read", "Bad effect.", effect, Capability.READ, SyntheticCommand, execute_synthetic
            ),
            lambda effect: ConnectionAbility("example.bad", "Bad", "Bad effect.", grant="none", effect=effect),
        ):
            with self.assertRaises(ValueError):
                build("maybe_writes")
            self.assertIs(build("destructive").effect, Effect.DESTRUCTIVE)

    def test_a_command_that_keeps_a_config_or_whose_base_does_is_refused_as_it_is_declared(self):
        """Pydantic takes such a config over the one that closes a command, so
        such a command would accept a member it does not declare."""

        class OpenBase(TypedDict):
            __pydantic_config__ = ConfigDict(extra="ignore")  # type: ignore[misc]

        class Between(OpenBase):
            pass

        class Mapped(Between):
            pass

        @with_config(ConfigDict(extra="ignore"))
        @dataclass(frozen=True)
        class OpenRecord:
            pass

        @dataclass(frozen=True)
        class Record(OpenRecord):
            pass

        def declared(command):
            return CapabilitySpec("example.read", "Example.", "read", Capability.READ, command, execute_synthetic)

        class Model(BaseModel):
            pass

        # Closed today, and one edit of its config from open.
        @with_config(ConfigDict(extra="forbid"))
        class Closing(TypedDict):
            pass

        for command in (Mapped, Record, Model, Closing):
            with self.subTest(command.__name__), self.assertRaisesRegex(TypeError, "config of its own"):
                declared(command)
        self.assertIs(declared(SyntheticRecord).command_type, SyntheticRecord)


class ConnectionCatalogTests(TestCase):
    def test_the_catalog_says_what_each_ability_is_and_the_family_named_what_it_needs(self):
        ability = ConnectionAbility(
            "example.read", "Read examples", "Reads the examples.", grant="scoped", required_scopes=("example:read",)
        )
        connection = ConnectionSpec(
            "example.gateway", "Example gateway", "Example gateway.", "read", lambda: (), abilities=(ability,)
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
