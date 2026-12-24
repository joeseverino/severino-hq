"""A refusal a model could only retry blind names, in its details, the call or field that gets past it.

``details.next`` is a call the server serves (a tool and its arguments, or a
protocol method), and ``details.field`` the argument to send; following
either is what these hold, so a refusal cannot point at a call that is
refused in turn.
"""

from asgiref.sync import async_to_sync
from django.test import TestCase
from mcp import types
from mcp.shared.exceptions import MCPError

from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.providers import PROVIDERS
from hq.domains.projects.models import Project
from hq.platform.application.integration_specs import DetailRead, ListRead, ResourceSpec
from hq.platform.application.projection import page_of
from hq.platform.application.record_errors import RecordNotFound
from hq.platform.application.resources import EmptyQuery, resource_registry
from hq.platform.application.security import Principal, mcp_principal

from ..identity import set_principal
from ..server import mcp
from .registry import KIND, ExampleRecord, registry_patched, served, with_kind

CALLER = Principal("example-agent", "mcp", mcp_principal().capabilities | {"write_projects"})
PROJECT = {"name": "Named next", "slug": "named-next", "status": "active"}


def _call(name, arguments, server=mcp):
    params = types.CallToolRequestParams(name=name, arguments=arguments)
    return async_to_sync(server._call)(None, params).structured_content


def _kind(owner_of, *, listing=True, detail=True):
    """A kind whose reads answer only the records its caller owns, serving the reads asked for."""

    def listed(principal):
        return page_of([{"name": name} for name, owner in owner_of.items() if owner == principal.actor])

    def read(identifier, principal) -> ExampleRecord:
        if owner_of.get(identifier) != principal.actor:
            raise RecordNotFound("No record matches the requested identifier.")
        return {"name": identifier, "state": "ok"}

    return ResourceSpec(
        KIND,
        "Example",
        "Records.",
        "read",
        listing=ListRead(listed, EmptyQuery, ExampleRecord) if listing else None,
        detail=DetailRead(read) if detail else None,
        identifier="name",
        pass_principal=True,
    )


class NamedNextTests(TestCase):
    def setUp(self):
        self.enterContext(set_principal(CALLER))
        Project.objects.create(**PROJECT)
        Project.objects.create(name="Elsewhere", slug="elsewhere-entirely")

    def _refused(self, code, name, arguments, server=mcp):
        """The details of the refusal ``code`` one call is answered with."""

        error = _call(name, arguments, server)["error"]
        self.assertEqual(error["code"], code, error)
        return error["details"]

    def _followed(self, named, server=mcp, **more):
        """The answer to the call a refusal names."""

        answer = _call(named["tool"], named["arguments"] | more, server)
        self.assertNotEqual(answer.get("ok"), False, answer)
        return answer

    def test_a_name_nothing_has_names_a_read_that_answers(self):
        catalog = self._refused("unknown_capability", "execute_capability", {"name": "example.missing", "payload": {}})
        self.assertIn("capabilities", self._followed(catalog["next"]))
        # A type of record or reading is the listing's to narrow by, whichever read it was sent to.
        for kind in (*PROVIDERS, *OBSERVATIONS):
            for tool, more in (
                ("describe_resources", {}),
                ("list_resource", {}),
                ("get_resource", {"identifier": "x"}),
            ):
                with self.subTest(kind=kind, tool=tool):
                    self._followed(self._refused("unknown_resource", tool, {"name": kind} | more)["next"])
        record_type = self._refused("unknown_resource", "describe_resources", {"name": "cloudflare.dns_record"})
        self.assertEqual(
            record_type["next"]["arguments"], {"name": "infrastructure", "filters": {"kind": "cloudflare.dns_record"}}
        )
        near = self._refused("unknown_resource", "list_resource", {"name": "project"})["closest"]
        self.assertIn("projects", [each["arguments"]["name"] for each in near])

    def test_a_missed_identifier_names_its_listing_and_the_nearest_records(self):
        missed = self._refused("not_found", "get_resource", {"name": "projects", "identifier": "example-absent"})
        listed = self._followed(missed["next"])["items"]
        self.assertIn(PROJECT["slug"], [item[missed["identifier"]] for item in listed])
        self.assertNotIn("closest", missed)
        for asked in ("named-nxet", "Named-Next", "named"):
            with self.subTest(asked=asked):
                near = self._refused("not_found", "get_resource", {"name": "projects", "identifier": asked})["closest"]
                self.assertEqual(self._followed(near[0])["slug"], PROJECT["slug"])
                self.assertNotIn("elsewhere-entirely", [each["arguments"]["identifier"] for each in near])

    def test_a_candidate_is_only_ever_a_record_the_caller_lists(self):
        kind = _kind({"example-alpha": CALLER.actor, "example-alphb": "example-other"})
        with served(with_kind(kind)) as server:
            missed = self._refused("not_found", "get_resource", {"name": KIND, "identifier": "example-alphc"}, server)

        self.assertEqual([each["arguments"]["identifier"] for each in missed["closest"]], ["example-alpha"])

    def test_a_read_a_resource_does_not_serve_names_the_one_it_does(self):
        owned = {"example-one": CALLER.actor}
        record = {"identifier": "example-one"}
        for case, kind, tool, sent, more in (
            ("no listing", _kind(owned, listing=False), "list_resource", {}, record),
            ("no detail", _kind(owned, detail=False), "get_resource", record, {}),
        ):
            with self.subTest(case), served(with_kind(kind)) as server:
                refused = self._refused("unsupported_operation", tool, {"name": KIND} | sent, server)
                self.assertIn("example-one", str(self._followed(refused["next"], server, **more)))
        host = resource_registry()
        with served(with_kind(_kind(owned))) as server, registry_patched(host):
            gone = self._refused("unknown_resource", "list_resource", {"name": KIND}, server)
            self.assertTrue(self._followed(gone["next"], server)["resources"])

    def test_a_change_names_the_argument_it_lacks_or_does_not_take(self):
        arguments = {"name": "project.create", "payload": PROJECT | {"slug": "keyed"}}
        lacking = self._refused("idempotency_key_required", "execute_capability", arguments)
        container, _, key = lacking["field"].partition(".")
        arguments[container] = arguments[container] | {key: "example-named-key"}
        surplus = self._refused("target_not_allowed", "execute_capability", arguments | {"target": "x"})
        self.assertIn(surplus["field"], mcp.tools["execute_capability"].input_schema["properties"])
        self.assertTrue(_call("execute_capability", arguments)["ok"])

    def test_a_misnamed_argument_or_a_near_value_is_said_as_the_one_to_send(self):
        for tool, arguments, said in (
            ("get_resource", {"kind": "projects", "identifier": "hq"}, "send it as name"),
            ("list_resource", {"name": "machines", "fields": ["name", "hostname"]}, "nearest: hostnames"),
            ("list_resource", {"name": "readings", "filters": {"provider": "cloudflair"}}, "nearest: cloudflare"),
            ("list_resource", {"name": "infrastructure", "filters": {"kinds": ["a", "b"]}}, "comma-separated"),
        ):
            with self.subTest(said):
                self.assertIn(said, _call(tool, arguments)["error"]["message"])

    def test_an_unknown_tool_prompt_or_resource_names_the_request_that_lists_each(self):
        for asked, params in (
            (mcp._call, types.CallToolRequestParams(name="example_missing", arguments={})),
            (mcp._get_prompt, types.GetPromptRequestParams(name="example-missing")),
            (mcp._read_resource, types.ReadResourceRequestParams(uri="hq://example.missing")),
        ):
            with self.subTest(params), self.assertRaises(MCPError) as raised:
                async_to_sync(asked)(None, params)
            self.assertIn(raised.exception.error.data["next"]["method"], mcp.server._request_handlers)
