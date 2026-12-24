"""Who an access token makes its caller, and what it lets them do, at the one
admission behind /api/v2/ and /api/mcp/.

Each case is asked of both doors. Pocket ID names the registered client in
``client_id`` on every token, and on a grant a person allowed it names that
person in ``sub``. So a token is its client's own, an agent acting for a
person within that person's role, or, with the device scope, a person's own
device, which stands as them.
"""

import threading
from datetime import timedelta
from itertools import count
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from jwt.algorithms import ECAlgorithm

from hq.domains.control_plane.models import ApprovalRequest, ManagedResource
from hq.domains.control_plane.provider_adapters.pocket_id import DEVICE_SCOPE
from hq.platform.application import roles, tokens
from hq.platform.application.agent_access import DeclaredAPI, Signing
from hq.platform.application.agent_activity import standings
from hq.platform.application.agent_admission import admit
from hq.platform.application.approvals import APPROVE
from hq.platform.application.capabilities import execute_capability
from hq.platform.application.linked_accounts import bind_sign_in, sign_in_subject
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.record_errors import Refused
from hq.platform.application.role_choices import Role
from hq.platform.application.security import (
    AGENT_SURFACES,
    DEVICE_INTERFACE,
    HELD_ONLY_AT,
    could_hold,
    is_interactive,
    person_of,
    web_principal,
)
from hq.platform.application.tests.consent import pressed
from hq.platform.application.tests.test_approvals import POLICY_KEY, declare_policy, reconcile_payload
from hq.platform.core.models import AgentAccess, AgentIdentity, AuditLog
from hq.platform.core.testing import AGENT, GROUPS_GIVE_ROLES, managing_everything, operator, person, resolving

from .doors import at_the_door
from .tokens import _KEY, ISSUER, KID, OTHER_KEY, RESOURCE, _held, _token, verified

PERSON = "3f1c2b7e-5a4d-4e8b-9c1a-0d2e3f4a5b6c"
CLIENT = "example-agent"
PHONE = "example-phone"
# A read, a record write and an infrastructure change, then what only a person may do.
GRANTABLE = "read write_projects manage_infrastructure"
ASKED = f"{GRANTABLE} decide_approvals"
JWKS = override_settings(OIDC_OP_JWKS_ENDPOINT=f"{ISSUER}/.well-known/jwks.json")


def _made(*without, alg="RS256", typ="at+jwt", key=_KEY, **claims):
    """A token as ``_token`` makes one, less the claims ``without`` names, signed and typed as asked."""

    held = jwt.decode(_token(**claims), options={"verify_signature": False})
    kept = {name: value for name, value in held.items() if name not in without}
    return jwt.encode(kept, key, algorithm=alg, headers={"kid": KID, "typ": typ})


class Admitted(TestCase):
    """Both doors' admission of a token, with the person ``PERSON`` names signed in to HQ."""

    def setUp(self):
        at_the_door(self)
        self.enterContext(GROUPS_GIVE_ROLES)
        self.person = person(username="example-person")
        bind_sign_in(self.person, sign_in_subject(ISSUER, PERSON))
        # When each token of the person's was issued, a second after the last, since the newest says their role.
        self.issued = count(int(timezone.now().timestamp()) - 60)

    def _each(self, token):
        """What each door's admission answers ``token``, by the door's interface."""

        return {door: admit(token, interface=door, source="") for door in sorted(AGENT_SURFACES)}

    def _persons(self, scope, *, role=Role.OPERATOR, client=CLIENT, **claims):
        return _token(client, **{"sub": PERSON, "scope": scope, **resolving(role), "iat": next(self.issued), **claims})


class AcceptedTokenTests(Admitted):
    def test_only_a_token_the_provider_signed_for_hq_and_that_still_holds_is_accepted(self):
        now = timezone.now()
        refused = {
            "expired past the leeway": _token(exp=now - timedelta(minutes=2)),
            "signed by another key": _token(key=OTHER_KEY),
            "signed by another algorithm": _made(alg="RS512"),
            "another issuer": _token(iss="https://evil.example.test"),
            "no issuer": _made("iss"),
            "another audience": _token(aud="https://elsewhere.example.test"),
            "an audience list without HQ": _token(aud=[ISSUER, "https://elsewhere.example.test"]),
            "no audience": _made("aud"),
            # An ID token is signed by the same key, and its audience could be made to match.
            **{f"typed {typ}": _made(typ=typ) for typ in (None, "JWT", "id_token+jwt", "logout+jwt")},
            "not a token": "not-a-token",
            # Whether `groups` is asked for is the client's choice, so leaving it out keeps no role HQ held.
            "a person's without their groups": _made("groups", sub=PERSON, **resolving()),
        }
        for case, token in refused.items():
            for door, answer in self._each(token).items():
                with self.subTest(case, door=door):
                    self.assertIsInstance(answer, Refused)
                    self.assertEqual((answer.code, answer.scope), ("invalid_token", ""))
        with override_settings(OIDC_ISSUER=""), self.assertRaises(tokens.TokenError):
            verified(_token(iss=""))

        accepted = {
            "expired within the leeway": _token(exp=now - timedelta(seconds=10)),
            "an audience list holding HQ": _token(aud=[RESOURCE, ISSUER]),
            **{f"typed {typ}": _made(typ=typ) for typ in ("application/at+jwt", "AT+JWT")},
        }
        for case, token in accepted.items():
            for door, answer in self._each(token).items():
                with self.subTest(case, door=door):
                    self.assertEqual((answer.actor, answer.interface), ("example-automation", door))

    def test_a_token_holds_its_grant_within_its_persons_role_and_nothing_only_a_person_holds(self):
        for case, token, held, whose in (
            ("a client's own", _token(CLIENT, scope=ASKED), GRANTABLE.split(), None),
            ("an operator's agent", self._persons(ASKED), GRANTABLE.split(), self.person),
            ("a viewer's agent", self._persons(ASKED, role=Role.VIEWER), ["read"], self.person),
        ):
            for door, principal in self._each(token).items():
                with self.subTest(case, door=door):
                    self.assertEqual((principal.actor, principal.interface), (CLIENT, door))
                    self.assertEqual({name for name in ASKED.split() if principal.permits(name)}, set(held))
                    # The whole grant, for the Agents page.
                    self.assertEqual(principal.granted, frozenset(ASKED.split()))
                    self.assertFalse(is_interactive(principal))
                    self.assertEqual(person_of(principal), whose)

    def test_a_token_with_no_grant_or_no_known_person_is_refused_as_verified(self):
        device = f"read {DEVICE_SCOPE}"
        refused = {
            "granting nothing": _token(scope=""),
            "granting by another claim": _token(scope="", scp=["read"], permissions=["read"]),
            "its client's name as its subject": _token(CLIENT, sub=CLIENT, scope="read"),
            "no subject": _token(CLIENT, sub="", scope="read"),
            "a person in no group HQ admits": self._persons("read", role=""),
            "their device": self._persons(device, role="", client=PHONE),
            "a person HQ has never seen": self._persons("read", sub="example-stranger"),
            "a stranger's device": self._persons(device, sub="example-stranger", client=PHONE),
            "the device scope alone": self._persons(DEVICE_SCOPE, client=PHONE),
            "a device with no person": _token(PHONE, scope=device),
            # Pocket ID opens an API to such clients all at once, so none of them is anybody's.
            "a client known only by its document, as a device": self._persons(
                device, client="https://agent.example.com/client.json"
            ),
        }
        for case, token in refused.items():
            for door, answer in self._each(token).items():
                with self.subTest(case, door=door):
                    self.assertIsInstance(answer, Refused)
                    self.assertEqual((answer.code, answer.scope), ("insufficient_scope", "read"))

    def test_a_device_stands_as_whoever_signed_it_in_within_their_role(self):
        bind_sign_in(operator(username="someone-else"), sign_in_subject(ISSUER, "7a9e0c1d-2b3f-4c5d-8e6f-1a2b3c4d5e6f"))
        scope = f"{GRANTABLE} {DEVICE_SCOPE}"
        for role, held in ((Role.OPERATOR, GRANTABLE.split()), (Role.VIEWER, ["read"])):
            for door, device in self._each(self._persons(scope, role=role, client=PHONE)).items():
                with self.subTest(role=role, door=door):
                    self.assertEqual((device.actor, device.interface), (PHONE, DEVICE_INTERFACE))
                    self.assertEqual(
                        {name for name in (*ASKED.split(), DEVICE_SCOPE) if device.permits(name)}, set(held)
                    )
                    self.assertEqual(person_of(device), self.person)

    def test_what_only_a_person_holds_is_a_devices_and_never_an_agents(self):
        for capability in HELD_ONLY_AT:
            agents = self._each(self._persons(f"read {capability}"))
            devices = self._each(self._persons(f"read {capability} {DEVICE_SCOPE}", client=PHONE))
            for door, agent in agents.items():
                with self.subTest(capability=capability, door=door):
                    self.assertFalse(agent.permits(capability))
                    self.assertEqual(devices[door].permits(capability), could_hold("web", (capability,)))

    def test_no_token_makes_a_browser_session(self):
        for scope in ("read", f"read {DEVICE_SCOPE}"):
            with self.subTest(scope), self.assertRaises(ValueError):
                tokens.token_principal({"client_id": PHONE, "sub": PERSON, "scope": scope, **resolving()}, "web")

    def test_a_device_pauses_agents_and_approves_as_its_person(self):
        managing_everything()
        declare_policy()
        asked = execute_capability(
            "infrastructure.resource.reconcile", reconcile_payload("asked"), principal=AGENT, target=POLICY_KEY
        )
        self.assertTrue(asked["ok"], asked)
        held = ApprovalRequest.objects.get(state=ApprovalRequest.State.PENDING)
        device = self._each(self._persons(f"{ASKED} govern_agents {DEVICE_SCOPE}", client=PHONE))["api"]

        pressed(APPROVE, approval_id=str(held.id), principal=device)
        paused = pressed("agent.access.set", paused=True, principal=device)

        held.refresh_from_db()
        self.assertEqual(held.state, ApprovalRequest.State.APPROVED)
        self.assertTrue(paused["ok"], paused)
        self.assertTrue(AgentAccess.objects.get(pk=1).paused)
        self.assertEqual(AuditLog.objects.filter(object_type="Agent access").latest("pk").user, self.person)


class WhatHQKeepsTests(Admitted):
    """What HQ knew of a person or a grant before a token, and what it keeps from one."""

    def test_a_demotion_holds_from_the_next_token_and_no_older_token_takes_it_back(self):
        roles.assign(self.person, Role.OPERATOR, timezone.now() - timedelta(hours=1))
        older = self._persons(ASKED, iat=int((timezone.now() - timedelta(minutes=30)).timestamp()))

        for case, token in (("demoted", self._persons(ASKED, role=Role.VIEWER)), ("an older token", older)):
            for door, principal in self._each(token).items():
                with self.subTest(case, door=door):
                    self.assertEqual(principal.capabilities, frozenset({"read"}))
                    # Kept as a sign-in's, so the browser and the Agents page hold it too.
                    self.person.refresh_from_db()
                    self.assertEqual(roles.role_of(self.person), Role.VIEWER)
        self.assertFalse(web_principal(self.person).permits("manage_infrastructure"))
        self.assertTrue(AuditLog.objects.filter(object_type="Role", action=AuditLog.Action.UPDATED).exists())

    def test_an_agents_person_is_recorded_and_its_own_token_is_a_row_of_its_own(self):
        self._each(self._persons("read"))
        self._each(_token(CLIENT, scope="read"))

        rows = AgentIdentity.objects.filter(client_id=CLIENT).order_by("person_key")
        self.assertEqual([row.person for row in rows], [None, self.person])
        self.assertFalse(AuditLog.objects.filter(action=AuditLog.Action.UPDATED, metadata__actor=CLIENT).exists())

    def test_one_admission_reads_a_bounded_number_of_rows_whatever_the_role_holds(self):
        token = self._persons(ASKED)
        self._each(token)
        with CaptureQueriesContext(connection) as queries:
            admit(token, interface="api", source="")

        self.assertLessEqual(len(queries), 6, [query["sql"] for query in queries])

    @override_settings(SEVERINO_SITE_HOST="hq.example.test")
    def test_a_grant_narrowed_in_hq_and_a_new_signing_key_reach_the_next_call(self):
        operator(self.client)
        grant = reverse("agent_grant", args=[CLIENT])
        self.client.post(grant, form_keyed({"machine": ["read", "write_projects"]}))
        token = _token(CLIENT, scope="read write_projects")
        before = self._each(token)
        self.client.post(grant, form_keyed({"machine": ["read"]}))
        for door, after in self._each(token).items():
            with self.subTest(door=door):
                self.assertTrue(before[door].permits("write_projects"))
                self.assertEqual(after.capabilities, frozenset({"read"}))

        # Pocket ID publishes a key only once it signs with it, so HQ reads
        # its keys ahead of the first token signed with the new one.
        changed = timezone.now()
        ManagedResource.objects.filter(key="pocket-id-api").update(
            status={"signing": "ES384", "signed_before": "", "signing_since": changed.isoformat()}
        )
        with (
            patch.object(tokens.KEYS, "wanted", threading.Event()) as wanted,
            patch.object(tokens.KEYS, "read_at", changed.timestamp() - 60),
        ):
            self._each(token)
        self.assertTrue(wanted.is_set())

    @override_settings(SEVERINO_SITE_HOST="hq.example.test")
    def test_a_grant_is_in_force_on_the_agents_page_as_it_is_at_the_door(self):
        """HQ's own holds no token of another issuer, and one that cannot be read lets nothing through."""

        operator(self.client)
        self.client.post(reverse("agent_grant", args=[CLIENT]), form_keyed({"machine": ["read"]}))
        token = _token(CLIENT, scope="read write_projects")
        record = ManagedResource.objects.filter(key="pocket-id-api")
        spec = record.get().spec

        elsewhere = {**spec, "issuer": "https://elsewhere.example.test"}
        signed = {"signing": "", "signed_before": "", "signing_since": ""}
        for case, change, held in (
            ("HQ's own", {}, {"read"}),
            ("another issuer's", {"spec": elsewhere}, {"read", "write_projects"}),
            # What a controller of another release reports beside what admission needs.
            ("a report HQ knows a part of", {"spec": spec, "status": {**signed, "example_new": 1}}, {"read"}),
            ("a switch at no instant", {"status": {**signed, "signing_since": "soon"}}, set()),
            ("an algorithm that is none", {"status": {**signed, "signing": 1}}, set()),
            ("a report that leaves out when it switched", {"status": {"signing": "", "signed_before": ""}}, set()),
        ):
            if change:
                record.update(**change)
            doors = self._each(token)
            (agent,) = standings()
            with self.subTest(case, on="the page"):
                self.assertEqual(set(agent.in_force), held)
                self.assertEqual(bool(agent.grant), held == {"read"})
            for door, answer in doors.items():
                with self.subTest(case, door=door):
                    self.assertEqual(set() if isinstance(answer, Refused) else set(answer.capabilities), held)


class SigningKeyTests(SimpleTestCase):
    def setUp(self):
        at_the_door(self)

    @JWKS
    def test_the_key_set_is_read_on_a_thread_of_its_own_until_the_provider_answers(self):
        """A provider that starts after HQ is read with no sign-in refused first."""

        reader, answered = [], threading.Event()

        def get_signing_keys(client):
            reader.append(threading.current_thread())
            if len(reader) < 3:
                raise jwt.PyJWKClientConnectionError("not started")
            answered.set()
            return list(_held(_KEY).values())

        with (
            patch.object(tokens.KEYS, "held", {}),
            patch.object(tokens, "RETRIES_AFTER", 0.01),
            patch.object(jwt.PyJWKClient, "get_signing_keys", get_signing_keys),
            self.assertLogs("severino.api", "ERROR"),
        ):
            with tokens.keeping_keys():
                self.assertTrue(answered.wait(5))
            self.assertEqual(verified(_token())["client_id"], "example-automation")
        self.assertNotIn(threading.current_thread(), reader)

    @JWKS
    def test_a_token_is_never_verified_by_reaching_the_identity_provider(self):
        """Keys not yet read, or a key not held, refuse the token and ask for a read."""

        for event, held in (("api.keys.not_loaded", {}), ("api.keys.unknown", {"another-key": _held(_KEY)[KID]})):
            with (
                self.subTest(event),
                patch.object(tokens.KEYS, "held", held),
                patch.object(tokens.KEYS, "wanted", threading.Event()) as wanted,
                patch.object(jwt.PyJWKClient, "get_signing_keys") as reached,
                self.assertLogs("severino.api", "WARNING") as logged,
            ):
                with self.assertRaises(tokens.TokenError):
                    verified(_token())
                self.assertTrue(wanted.is_set())
                reached.assert_not_called()
                self.assertEqual(logged.records[0].event, event)

    def test_each_token_is_held_to_the_algorithm_its_api_signed_with_when_it_was_issued(self):
        """None is refused across a switch, and none signed otherwise is taken."""

        switched = timezone.now() - timedelta(minutes=10)
        api = DeclaredAPI(signed=Signing(signing="ES384", signed_before="", signing_since=switched.isoformat()))
        curve = ec.generate_private_key(ec.SECP384R1())
        public = {**ECAlgorithm.to_jwk(curve.public_key(), as_dict=True), "kid": KID, "alg": "ES384"}
        rsa, elliptic = _held(_KEY), {KID: jwt.PyJWK(public)}
        before, after = switched - timedelta(minutes=5), switched + timedelta(minutes=5)

        def client(held, token):
            with patch.object(tokens.KEYS, "held", held):
                return tokens.verify(token, api.signed_with)["client_id"]

        self.assertEqual(client(rsa, _token(iat=before)), "example-automation")
        self.assertEqual(client(elliptic, _made(alg="ES384", key=curve, iat=after)), "example-automation")
        for held, refused in ((rsa, _token(iat=after)), (elliptic, _made(alg="ES384", key=curve, iat=before))):
            with self.subTest(refused), self.assertRaises(tokens.TokenError):
                client(held, refused)
