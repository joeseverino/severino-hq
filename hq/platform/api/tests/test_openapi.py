"""The OpenAPI document: whom it is served to, and what it may not say.

What the API really answers is held to it by ``ContractClient`` on every
request a test makes, and by the generated walks in ``tests/fuzz``.
"""

from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from hq.platform.application import integration_specs
from hq.platform.application.approvals import RefusedHold
from hq.platform.application.capabilities import capability_registry
from hq.platform.application.connections.reachable import ConnectionSpec
from hq.platform.application.integration_testing import override_integration_graph
from hq.platform.application.integrations import IntegrationGraphError, IntegrationViolation, compile_integration_graph
from hq.platform.application.security import AuthorizationError, Capability
from hq.platform.application.tests.procedures import SECOND, catalog, procedure
from hq.platform.application.tests.test_automation_adoption import AdoptionTestCase
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import operator, person

from .. import views
from ..checks import capability_contract_check
from ..components import SCHEMAS, Components
from ..fragments import said_once
from ..openapi import document
from ..testing import ContractClient
from .doors import at_the_door
from .tokens import OTHER_KEY, _token


class ServedDocumentTests(TestCase):
    """The one address a browser session opens beside a token, and nothing after it."""

    def test_a_token_or_a_session_that_reads_opens_the_document_and_a_session_nothing_else(self):
        at_the_door(self)
        served, root = reverse("hq_api:openapi"), reverse("hq_api:root")
        good, bad = ({"Authorization": f"Bearer {token}"} for token in (_token(), _token(key=OTHER_KEY)))
        nobody, signed_in, no_role = ContractClient(), ContractClient(), ContractClient()
        operator(signed_in)
        person(no_role, "example-nobody")
        for client, url, headers, expected, off in (
            (nobody, served, {}, 401, 503),
            (nobody, served, good, 200, 503),
            (signed_in, served, {}, 200, 200),
            # A session opens nothing else, and a presented token is judged even with one.
            (signed_in, root, {}, 401, 503),
            (signed_in, served, bad, 401, 503),
            (no_role, served, {}, 403, None),
        ):
            with self.subTest(url=url, expected=expected, off=off):
                response = client.get(url, headers=headers)
                self.assertEqual(response.status_code, expected)
                if expected == 200:
                    self.assertEqual(response.json(), document())
                    self.assertEqual(response["Cache-Control"], "private, no-store")
                if off:
                    # With no resource to hold a token's audience to, the surface is off but for a session.
                    with override_settings(SEVERINO_API_RESOURCE=""):
                        self.assertEqual(client.get(url, headers=headers).status_code, off)
        denial = AuditLog.objects.filter(action=AuditLog.Action.DENIED, metadata__interface="web").get()
        self.assertEqual(denial.metadata["capability"], Capability.READ)


_NOTES = {"description": "Anything else worth keeping.", "type": "string"}


class SaidOnceTests(SimpleTestCase):
    def test_a_served_document_is_never_refused_and_what_it_says_wrong_is_logged(self):
        said = {"Notes": _NOTES, "A": {"properties": {"default": _NOTES}}}
        twice = {"paths": {}, "tags": [], "components": {"schemas": said}}
        held = Components()
        held.add("A", _NOTES)
        with self.settings(SEVERINO_STRICT_PRINT=False), self.assertLogs("severino.print", "ERROR") as logged:
            self.assertIs(said_once(twice), twice)
            # Two parts claiming one name: the first is kept.
            held.add("A", {**_NOTES, "description": "Something else."})
        self.assertEqual(held.schemas["A"], _NOTES)
        self.assertEqual(len(logged.records), 2)


class OperatorDataTests(AdoptionTestCase):
    def test_an_input_several_playbooks_declare_alike_is_said_once_for_all_of_them(self):
        # ``check`` and ``look`` declare ``service`` in the same words, as two of an operator's playbooks may.
        other = procedure("other", description="The service it reads.")
        self.adopt(self.proposed(catalog(procedure("check"), procedure("look"), other)))

        said = document()
        schemas = said["components"]["schemas"]
        alike = {schemas[name]["properties"]["service"]["$ref"] for name in ("ExampleCheckInputs", "ExampleLookInputs")}
        self.assertEqual(len(alike), 1)
        self.assertEqual(schemas[alike.pop().removeprefix(SCHEMAS)]["description"], "The service.")
        self.assertEqual(schemas["ExampleOtherInputs"]["properties"]["service"]["description"], "The service it reads.")

    def test_a_playbook_id_named_in_the_api_as_one_adopted_from_an_earlier_commit_is_refused(self):
        alike = procedure("unit.history", description="The service it reads.")
        self.adopt(self.proposed(catalog(procedure("unit_history"))))
        later = self.proposed(catalog(alike, revision=SECOND))
        answer = self.adopt(later, key="example-adopt-later", playbook="example.unit.history")
        self.assertFalse(answer["ok"], answer)
        self.assertIn("example.unit_history", " ".join(answer["error"]["details"]["refused"]))
        document()


class DeclaredTests(SimpleTestCase):
    """What a declaration the types cannot refuse is stopped for when the process starts or the gate runs."""

    def test_every_host_capability_names_the_shape_it_answers(self):
        host = [spec for spec in capability_registry() if spec.handler.__module__.startswith("hq.")]

        self.assertTrue(host)
        self.assertEqual(
            [spec.name for spec in host if integration_specs.answer_type(spec.handler) is None],
            [],
            "Annotate the handler's return with the TypedDict it answers, beside the handler; it raises a refusal.",
        )

    def test_every_refusal_a_capability_can_raise_has_its_own_status(self):
        """A refusal code with no status would answer 400, "you sent nonsense"."""

        def tree(base):
            return {base}.union(*(tree(sub) for sub in base.__subclasses__()))

        # RefusedHold itself is only ever raised as one of its kinds.
        refusals = tree(AuthorizationError) | (tree(RefusedHold) - {RefusedHold})
        self.assertGreaterEqual(len(refusals), 4)
        self.assertEqual([each for each in refusals if each.code not in views.execute_codes(None)], [])

    def test_the_startup_check_names_every_violation_and_an_unresolvable_route(self):
        violations = tuple(IntegrationViolation(f"example.{each}", "A violation.") for each in ("first", "second"))
        with patch("hq.platform.api.checks.held_graph", side_effect=IntegrationGraphError(violations)):
            errors = capability_contract_check(None)
        self.assertEqual(
            [(error.id, error.hint) for error in errors],
            [("hq_api.E001", f"Integration violation: example.{each}") for each in ("first", "second")],
        )

        family = ConnectionSpec(
            "example.finance", "Finance", "An example.", "read", lambda: (), web_route="missing:list"
        )
        graph = compile_integration_graph(capabilities=(), resources=(), connections=(family,))
        with override_integration_graph(graph):
            (error,) = capability_contract_check(None)
        self.assertEqual(error.id, "hq_api.E006")
