"""HQ's API in Pocket ID, as HQ declares it: its catalog's permissions within
Pocket ID's limits, the grants the Agents page sets, and the scopes HQ
advertises only once Pocket ID accepted them."""

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from pydantic import ValidationError

from hq.domains.control_plane.provider_adapters import pocket_id
from hq.domains.control_plane.provider_adapters.pocket_id import API_KEY, API_KIND, PocketIDAPISpec
from hq.platform.application import agent_access
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.security import agent_grantable
from hq.platform.application.tokens import DEVICE_SCOPE
from hq.platform.core.bindings import audit_operation
from hq.platform.core.testing import OPERATOR, connection, declare, operator
from hq.platform.core.tests.test_agent_page import _submit
from hq.platform.mcp.security import token_scopes

AGENT = "example-agent"
SITE = override_settings(OIDC_ISSUER="https://id.example.com", SEVERINO_API_RESOURCE="https://hq.example.com/api/v2/")


def _declared() -> bool:
    with audit_operation(operation=agent_access.DECLARE, principal=OPERATOR):
        return agent_access.declare(principal=OPERATOR)


@SITE
class DeclareTests(TestCase):
    def test_hq_declares_its_whole_catalog_and_rewrites_nothing_unchanged(self):
        connection("pocket_id", manages=True)

        self.assertTrue(_declared())
        record = agent_access.declared()
        self.assertEqual(
            {permission["key"] for permission in record.spec["permissions"]}, agent_grantable() | {DEVICE_SCOPE}
        )
        _declared()
        self.assertEqual(agent_access.declared().generation, record.generation)

    def test_nothing_is_declared_without_a_pocket_id_connection(self):
        self.assertFalse(_declared())
        self.assertIsNone(agent_access.declared())


class SpecTests(SimpleTestCase):
    """A list Pocket ID would take and ruin is refused before it is written."""

    WHOLE = {
        "connection_ref": "example-pocket_id",
        "issuer": "https://id.example.com",
        "resource": "https://hq.example.com/api/v2/",
        "device": DEVICE_SCOPE,
        "permissions": [{"key": "read", "name": "Read"}, {"key": DEVICE_SCOPE, "name": "Own device"}],
    }

    def test_each_list_pocket_id_would_ruin_is_refused(self):
        PocketIDAPISpec.model_validate(self.WHOLE)
        listed = self.WHOLE["permissions"]
        for case, change in {
            "a reserved key": {"permissions": [*listed, {"key": "openid", "name": "Sign in"}]},
            "no device standing": {"permissions": listed[:1]},
            "a name past its limit": {"permissions": [*listed, {"key": "long", "name": "x" * 51}]},
            "the device held as itself": {"grants": [{"client_id": AGENT, "machine": [DEVICE_SCOPE]}]},
            "an unlisted key held": {"grants": [{"client_id": AGENT, "machine": ["manage"]}]},
        }.items():
            with self.subTest(case), self.assertRaises(ValidationError):
                PocketIDAPISpec.model_validate({**self.WHOLE, **change})

    def test_a_long_description_ends_on_a_whole_title_and_counts_the_rest(self):
        titles = [f"Command number {n} with a long title" for n in range(20)]

        *shown, rest = pocket_id.described(titles).split("; ")

        self.assertLessEqual(len("; ".join([*shown, rest])), pocket_id.DESCRIPTION_LIMIT)
        self.assertEqual(set(shown) - set(titles), set())
        self.assertEqual(rest, f"and {len(titles) - len(shown)} more")


class AdvertisedTests(TestCase):
    def test_only_the_scopes_pocket_id_accepted_are_advertised(self):
        self.assertEqual(set(token_scopes()), agent_grantable())

        declare(API_KEY, API_KIND, status={"accepted": ["read", DEVICE_SCOPE]})

        self.assertEqual(token_scopes(), ["read"])


@SITE
class GrantPageTests(TestCase):
    def setUp(self):
        operator(self.client)
        connection("pocket_id", manages=True)
        _declared()

    def grants(self):
        return agent_access.declared().spec["grants"]

    def grant(self, **fields):
        return self.client.post(reverse("agent_grant"), form_keyed({"__target": AGENT, **fields}))

    def test_a_grant_set_on_the_agents_page_is_declared_and_its_row_removes_it(self):
        self.grant(delegated="on", machine="read")
        self.assertEqual(self.grants(), [{"client_id": AGENT, "delegated": True, "machine": ["read"]}])

        _submit(self.client, self.client.get(reverse("agent_policy")), "data-grant", AGENT)

        self.assertEqual(self.grants(), [])

    def test_a_permission_no_agent_may_hold_is_refused(self):
        self.grant(machine="govern_agents")

        self.assertEqual(self.grants(), [])
