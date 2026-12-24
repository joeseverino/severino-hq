"""HQ's API in Pocket ID, as HQ declares it: its catalog's permissions within
Pocket ID's limits, the grants the Agents page sets, and the scopes HQ
advertises only once Pocket ID accepted them."""

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from pydantic import ValidationError

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.provider_adapters import pocket_id
from hq.domains.control_plane.provider_adapters.pocket_id import API_KIND, API_RECORD, DEVICE_SCOPE, PocketIDAPISpec
from hq.platform.application import agent_access, agent_registry
from hq.platform.application.agent_access import REMOVE_AGENT
from hq.platform.application.capabilities import enveloped, run_capability
from hq.platform.application.command_forms import CONFIRMATION
from hq.platform.application.command_routes import command_url
from hq.platform.application.linked_accounts import sign_in_subject
from hq.platform.application.markup_testing import all_elements, press, select
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.security import MCP_INTERFACE, Principal, agent_grantable, agent_principal, agent_subject
from hq.platform.application.web_writes import RETRY_KEY_FIELD
from hq.platform.core.bindings import audit_operation
from hq.platform.core.testing import OPERATOR, declare, operator
from hq.platform.mcp.security import token_scopes

AGENT = "example-agent"
ISSUER = "https://id.example.com"
PERSON = "example-person"
SITE = override_settings(
    OIDC_ISSUER=ISSUER,
    SEVERINO_API_RESOURCE="https://hq.example.com/api/v2",
    SEVERINO_SITE_HOST="hq.example.com",
)
UPDATE = "infrastructure.resource.update"


def _declared() -> bool:
    with audit_operation(operation=agent_access.DECLARE, principal=OPERATOR):
        return agent_access.declare(principal=OPERATOR)


@SITE
class DeclareTests(TestCase):
    def test_hq_declares_its_whole_catalog_and_rewrites_nothing_unchanged(self):
        self.assertTrue(_declared())
        record = agent_access.declared()
        self.assertEqual(set(record.spec["permissions"]), agent_grantable())
        # The manager's assertions name HQ by its address, the only Issuer Pocket ID's form takes.
        self.assertEqual(record.spec["origin"], "https://hq.example.com")
        _declared()
        self.assertEqual(agent_access.declared().generation, record.generation)

        with override_settings(OIDC_ISSUER=""):
            self.assertFalse(_declared(), "declared where HQ signs in through no Pocket ID")


class SpecTests(SimpleTestCase):
    """A declaration Pocket ID would take and ruin is refused before it is written."""

    WHOLE = {
        "issuer": "https://id.example.com",
        "resource": "https://hq.example.com/api/v2",
        "permissions": {"read": {"name": "Read"}},
    }

    def test_each_declaration_pocket_id_would_ruin_is_refused(self):
        PocketIDAPISpec.model_validate(self.WHOLE)
        listed = self.WHOLE["permissions"]
        for case, change in {
            "a reserved key": {"permissions": {**listed, "OpenID": {"name": "Sign in"}}},
            "the device listed as a permission": {"permissions": {**listed, DEVICE_SCOPE: {"name": "Own device"}}},
            "the device held as itself": {"grants": {AGENT: {"machine": [DEVICE_SCOPE]}}},
            "an unlisted key held": {"grants": {AGENT: {"machine": ["manage"]}}},
            # Pocket ID stores neither with the slash, so the API would never be found.
            "a resource ending in a slash": {"resource": "https://hq.example.com/api/v2/"},
            "an issuer ending in a slash": {"issuer": "https://id.example.com/"},
        }.items():
            with self.subTest(case), self.assertRaises(ValidationError):
                PocketIDAPISpec.model_validate({**self.WHOLE, **change})

    def test_a_long_description_ends_on_a_whole_title_and_counts_the_rest(self):
        titles = [f"Command number {n} with a long title" for n in range(20)]

        *shown, rest = pocket_id.described(titles).split("; ")

        self.assertLessEqual(len("; ".join([*shown, rest])), pocket_id.DESCRIPTION_LIMIT)
        self.assertEqual(set(shown) - set(titles), set())
        self.assertEqual(rest, f"and {len(titles) - len(shown)} more")


@SITE
class AdvertisedTests(TestCase):
    def test_only_the_scopes_pocket_id_accepted_are_advertised(self):
        self.assertEqual(set(token_scopes()), agent_grantable())

        signed = {"signing": "", "signed_before": "", "signing_since": ""}
        declare(API_RECORD, API_KIND, {"issuer": ISSUER}, status={**signed, "accepted": ["read", DEVICE_SCOPE]})

        self.assertEqual(token_scopes(), ["read"])


@SITE
class GrantPageTests(TestCase):
    def setUp(self):
        operator(self.client)
        _declared()

    def grants(self):
        return agent_access.declared().spec["grants"]

    def refused(self, person: str = PERSON) -> str:
        """The agent a person signed in whose token carried nothing, listed as admission lists it."""

        principal = Principal(AGENT, MCP_INTERFACE, frozenset(), person_key=sign_in_subject(ISSUER, person))
        agent_registry.observe_ungranted(principal)
        return agent_subject(principal)

    def row(self, subject):
        (row,) = select(self.client.get(reverse("agent_policy")), "data-agent", subject)
        return row

    def test_a_persons_agent_refused_for_no_grant_is_granted_from_its_row(self):
        subject = self.refused()
        self.assertEqual(self.row(subject).attrs["data-admission"], "not_granted")

        press(self.client, self.client.get(reverse("agent_policy")), "data-agent", subject, "delegated")

        self.assertEqual(self.grants(), {AGENT: {"delegated": True, "machine": []}})
        self.assertEqual(self.row(subject).attrs["data-admission"], "granting")

    def test_a_machines_grant_is_the_permissions_its_row_editor_names(self):
        agent_registry.observe(agent_principal(AGENT, MCP_INTERFACE, frozenset({"read"})))
        browser = self.client
        browser.handler.enforce_csrf_checks = True
        action = reverse("agent_grant", args=[AGENT])
        elements = all_elements(browser.get(reverse("agent_policy"), {"edit": AGENT}))
        (form,) = (element for element in elements if element.tag == "form" and element.attrs.get("action") == action)
        hidden = {
            element.attrs["name"]: element.attrs.get("value", "")
            for element in elements
            if element.tag == "input" and element.attrs.get("type") == "hidden" and form in element.ancestors
        }

        answer = browser.post(action, {**hidden, "machine": ["read", "sync_documentation"]})

        self.assertEqual(answer.status_code, 302)
        self.assertEqual(self.grants(), {AGENT: {"delegated": False, "machine": ["read", "sync_documentation"]}})
        # One no agent may hold is refused, and the grant stands as it was.
        browser.post(action, {**hidden, RETRY_KEY_FIELD: "example-other", "machine": ["govern_agents"]})
        self.assertEqual(self.grants(), {AGENT: {"delegated": False, "machine": ["read", "sync_documentation"]}})

    def test_removing_a_clients_last_agent_withdraws_its_grant(self):
        first, second = self.refused(), self.refused("example-other")
        self.client.post(reverse("agent_grant", args=[AGENT]), form_keyed({"delegated": "on"}))

        for subject, left in ((first, {AGENT: {"delegated": True, "machine": []}}), (second, {})):
            with self.subTest(subject):
                self.client.post(command_url(REMOVE_AGENT), form_keyed({"__target": subject, CONFIRMATION: "on"}))
                self.assertEqual(self.grants(), left)

    def test_removing_an_agent_with_no_grant_declares_nothing(self):
        subject = self.refused()
        record = agent_access.declared()
        # A declaration the next sweep would write anew.
        ManagedResource.objects.filter(pk=record.pk).update(spec={**record.spec, "permissions": {}})

        self.client.post(command_url(REMOVE_AGENT), form_keyed({"__target": subject, CONFIRMATION: "on"}))

        self.assertFalse(agent_registry.identity_of(subject).exists())
        self.assertEqual(agent_access.declared().generation, record.generation)

    def test_hqs_api_is_written_only_from_its_catalog_and_the_grants(self):
        record = agent_access.declared()
        moved = {**record.spec, "issuer": "https://elsewhere.example.com"}
        for name, payload, target in (
            ("infrastructure.resource.create", {"key": "example-api", "kind": API_KIND, "spec": record.spec}, None),
            (UPDATE, {"spec": moved}, API_RECORD),
        ):
            with self.subTest(name):
                answer = enveloped(
                    run_capability(name, payload, principal=OPERATOR, target=target, idempotency_key=name)
                )
                self.assertFalse(answer["ok"], answer)
        self.assertEqual(list(ManagedResource.objects.filter(kind=API_KIND)), [record])
        self.assertEqual(agent_access.declared().spec, record.spec)

        off = {"enabled": False}
        switched = run_capability(UPDATE, off, principal=OPERATOR, target=API_RECORD, idempotency_key="example-off")

        self.assertTrue(switched.answer["ok"], switched.answer)
