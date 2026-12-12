"""A token a person signed in never does more than that person's role, through either door.

A delegated agent and a person's own device hold their grant within the
person's role, as the token's own groups resolve it; a machine's own token
holds its grant; a token naming a person with no role is refused, and one
that cannot say the person's role is not accepted.
"""

from datetime import timedelta

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from hq.platform.application import roles, tokens
from hq.platform.application.agent_admission import Unadmitted, admit
from hq.platform.application.agent_registry import observe
from hq.platform.application.linked_accounts import bind_sign_in, sign_in_subject
from hq.platform.application.role_choices import Role
from hq.platform.application.security import DEVICE_INTERFACE, AuthorizationError, Capability, web_principal
from hq.platform.core.models import AgentIdentity, AuditLog, OwnDevice
from hq.platform.core.testing import GROUPS_GIVE_ROLES, person, resolving

from .tokens import ISSUER, RESOURCE, _serving, _token

PERSON = "3f1c2b7e-5a4d-4e8b-9c1a-0d2e3f4a5b6c"
AGENT = "example-agent"
PHONE = "example-phone"
# What a generous token asks for: a read, a record write and an infrastructure change.
ASKED = "read write_projects manage_infrastructure"


@override_settings(
    OIDC_ISSUER=ISSUER,
    SEVERINO_API_RESOURCE=RESOURCE,
    SEVERINO_API_LEEWAY_SECONDS=30,
    OIDC_RP_SIGN_ALGO="RS256",
)
@GROUPS_GIVE_ROLES
class RoleBoundTokenTests(TestCase):
    def setUp(self):
        self.person = person(username="example-person")
        bind_sign_in(self.person, sign_in_subject(ISSUER, PERSON))

    def _principal(self, scope, *, role=Role.OPERATOR, client=AGENT, sub=PERSON, interface="api"):
        claims = {"client_id": client, "sub": sub, "scope": scope, **resolving(role)}
        return tokens.token_principal(claims, interface)

    def _signed_in_earlier(self, role):
        """``role``, as the person's browser sign-in resolved it a while before any token here."""

        roles.assign(self.person, role, timezone.now() - timedelta(hours=1))

    def test_a_delegated_agent_holds_its_grant_within_its_persons_role(self):
        # A viewer's agent is held to the read, whatever else its token grants.
        for role, held in ((Role.OPERATOR, ASKED.split()), (Role.VIEWER, ["read"])):
            for interface in ("api", "mcp"):
                with self.subTest(role=role, interface=interface):
                    principal = self._principal(ASKED, role=role, interface=interface)

                    self.assertEqual(principal.actor, AGENT)
                    self.assertEqual(principal.capabilities, frozenset(held))
                    self.assertEqual(principal.granted, frozenset(ASKED.split()))

    def test_a_persons_device_holds_its_grant_within_their_role(self):
        OwnDevice.objects.create(user=self.person, client_id=PHONE)
        for role, changes in ((Role.OPERATOR, True), (Role.VIEWER, False)):
            with self.subTest(role=role):
                principal = self._principal(f"{ASKED} own_device", role=role, client=PHONE)

                self.assertEqual(principal.interface, DEVICE_INTERFACE)
                self.assertTrue(principal.permits(Capability.READ))
                self.assertEqual(principal.permits(Capability.MANAGE_INFRASTRUCTURE), changes)

    def test_a_person_taken_out_of_a_group_is_held_to_it_from_their_agents_next_token(self):
        self._signed_in_earlier(Role.OPERATOR)

        principal = self._principal(ASKED, role=Role.VIEWER)
        observe(principal)

        self.assertEqual(principal.capabilities, frozenset({"read"}))
        # HQ keeps it as a sign-in's, so the browser and the Agents page hold it too.
        self.person.refresh_from_db()
        self.assertEqual(roles.role_of(self.person), Role.VIEWER)
        self.assertFalse(web_principal(self.person).permits(Capability.MANAGE_INFRASTRUCTURE))
        self.assertTrue(AuditLog.objects.filter(object_type="Role", action=AuditLog.Action.UPDATED).exists())

    def test_a_person_taken_out_of_every_group_is_refused_from_their_agents_next_token(self):
        self._signed_in_earlier(Role.OPERATOR)
        OwnDevice.objects.create(user=self.person, client_id=PHONE)

        for client, scope in ((AGENT, ASKED), (PHONE, f"{ASKED} own_device")):
            with self.subTest(client=client), self.assertRaises(AuthorizationError):
                self._principal(scope, role="", client=client)

    def test_a_token_minted_before_a_later_sign_in_holds_what_that_sign_in_resolved(self):
        """An older token never takes back a demotion HQ learned of since."""

        minted = {**resolving(Role.OPERATOR), "iat": int((timezone.now() - timedelta(hours=2)).timestamp())}
        self._signed_in_earlier(Role.VIEWER)

        principal = tokens.token_principal({"client_id": AGENT, "sub": PERSON, "scope": ASKED, **minted}, "api")
        observe(principal)

        self.assertEqual(principal.capabilities, frozenset({"read"}))
        self.person.refresh_from_db()
        self.assertEqual(roles.role_of(self.person), Role.VIEWER)

    def test_a_persons_token_without_its_groups_is_not_accepted(self):
        """Whether `groups` is asked for is the client's choice, so leaving it out keeps no role HQ held."""

        self._signed_in_earlier(Role.OPERATOR)
        claims = {"client_id": AGENT, "sub": PERSON, "scope": ASKED, **resolving()}
        del claims["groups"]

        with self.assertRaises(tokens.TokenError):
            tokens.token_principal(claims, "api")
        with _serving():
            token = _token(AGENT, sub=PERSON, scope="read")
            refused = admit(token, interface="mcp", source="")
            response = self.client.get("/api/v2/", HTTP_AUTHORIZATION=f"Bearer {token}")

        # Not accepted, as an expired token is, so the client signs in again.
        self.assertIsInstance(refused, Unadmitted)
        self.assertFalse(refused.verified)
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (401, "invalid_token"))

    def test_a_machines_own_token_holds_its_grant(self):
        principal = tokens.token_principal({"client_id": AGENT, "sub": f"client-{AGENT}", "scope": ASKED}, "api")

        self.assertEqual(principal.capabilities, frozenset(ASKED.split()))

    def test_a_token_naming_no_person_and_not_its_clients_own_is_refused(self):
        # Its subject is the client or nothing, so no person's role caps it,
        # and it is not the client's own token either.
        for sub in (AGENT, ""):
            with self.subTest(sub=sub), self.assertRaises(AuthorizationError):
                self._principal(ASKED, sub=sub)

    def test_a_token_naming_a_person_with_no_role_is_refused(self):
        OwnDevice.objects.create(user=self.person, client_id=PHONE)
        for case, client, sub, role in (
            ("a person in no group HQ admits", AGENT, PERSON, ""),
            ("their device", PHONE, PERSON, ""),
            ("a person HQ has never seen", AGENT, "example-stranger", Role.OPERATOR),
        ):
            scope = f"{ASKED} own_device" if client == PHONE else ASKED
            with self.subTest(case), self.assertRaises(AuthorizationError):
                self._principal(scope, role=role, client=client, sub=sub)

    def test_the_door_answers_403_for_a_person_with_no_role(self):
        with _serving():
            response = self.client.get(
                "/api/v2/", HTTP_AUTHORIZATION=f"Bearer {_token(AGENT, sub=PERSON, scope='read', **resolving(''))}"
            )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["code"], "insufficient_scope")

    def test_a_viewers_agent_cannot_run_a_write(self):
        token = _token(AGENT, sub=PERSON, scope="read write_projects", **resolving(Role.VIEWER))
        with _serving():
            response = self.client.post(
                "/api/v2/capabilities/project.create/",
                data={"payload": {"name": "Viewer", "slug": "viewer", "status": "active"}},
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {token}",
                HTTP_IDEMPOTENCY_KEY="example-viewer-write",
            )

        self.assertEqual(response.status_code, 403, response.content)

    def test_the_agents_person_is_recorded_and_its_machine_token_is_a_row_of_its_own(self):
        observe(self._principal("read"))
        self.assertEqual(AgentIdentity.objects.get(client_id=AGENT).person, self.person)

        observe(tokens.token_principal({"client_id": AGENT, "sub": f"client-{AGENT}", "scope": "read"}, "api"))
        rows = AgentIdentity.objects.filter(client_id=AGENT).order_by("person_key")
        self.assertEqual([row.person for row in rows], [None, self.person])
        self.assertFalse(AuditLog.objects.filter(action=AuditLog.Action.UPDATED, metadata__actor=AGENT).exists())

    def test_one_admission_reads_a_bounded_number_of_rows_whatever_the_role_holds(self):
        token = _token(AGENT, sub=PERSON, scope=ASKED, **resolving())
        with _serving():
            admit(token, interface="api", source="")
            with CaptureQueriesContext(connection) as queries:
                admitted = admit(token, interface="api", source="")

        self.assertEqual(admitted.actor, AGENT)
        self.assertLessEqual(len(queries), 6, [query["sql"] for query in queries])
