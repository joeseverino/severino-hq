"""Whose account a sign-in reaches, and the role their groups give them: resolved at each sign-in and renewal."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.models import DashboardConfiguration
from hq.platform.api.tests.tokens import ISSUER, _serving
from hq.platform.application import roles
from hq.platform.application.appearance import theme_for
from hq.platform.application.linked_accounts import bind_sign_in, sign_in_subject
from hq.platform.application.pages import offered
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.role_choices import Role
from hq.platform.application.security import DEVICE_INTERFACE, Capability, Principal, held_now, web_principal
from hq.platform.core.audit import audited_labels
from hq.platform.core.models import AuditLog, LinkedAccount, PersonRole
from hq.platform.core.oidc import SSO_FAILURE_SESSION_KEY, HQOIDCAuthenticationBackend
from hq.platform.core.test_runner import no_default_role
from hq.platform.core.testing import operator, person
from hq.platform.core.tests.test_id_token import CLIENT, NONCE, _id_token

User = get_user_model()
BACKEND = "hq.platform.core.oidc.HQOIDCAuthenticationBackend"
SUBJECT = "example-person"
ROLE_GROUPS = {"admins": "operator", "family": "viewer"}
SIGN_IN = override_settings(
    OIDC_ISSUER=ISSUER,
    OIDC_RP_CLIENT_ID=CLIENT,
    OIDC_RP_SIGN_ALGO="RS256",
    SEVERINO_OIDC_ROLE_GROUPS=ROLE_GROUPS,
)


def _signed_in(subject, **claims):
    """The user the backend signs ``subject`` in as, the provider's userinfo answering ``claims``."""

    claims = {"sub": subject, "groups": ["admins"], **claims}
    backend = HQOIDCAuthenticationBackend()
    # Partway through a sign-in, as ``authenticate()`` leaves it.
    backend.request = type("Request", (), {"session": {}})()
    with patch.object(HQOIDCAuthenticationBackend, "get_userinfo", return_value=claims):
        return backend.get_or_create_user("access-token", "id-token", claims)


def _role(user) -> str:
    user.refresh_from_db()
    return getattr(getattr(user, "person_role", None), "role", "")


@SIGN_IN
class AccountTests(TestCase):
    """The subject finds the account it signed in to before; until then, only an address the provider verified."""

    def test_only_a_verified_address_introduces_a_subject_and_then_the_subject_alone_decides(self):
        joe = operator(username="joe", email="joe@example.com")
        sam = operator(username="sam", email="sam@example.com")
        named = {"preferred_username": "joe", "email": "JOE@example.com"}
        verified = {"email_verified": True}
        for case, subject, claims, reached in (
            ("a matching name", "subject-1", {"preferred_username": "joe"}, None),
            ("an address nobody verified", "subject-2", named, None),
            ("an address said to be unverified", "subject-3", {**named, "email_verified": False}, None),
            ("a verification that is no yes", "subject-4", {**named, "email_verified": "true"}, None),
            ("a verified address", "subject-5", {"email": "Joe@Example.com", **verified}, joe),
            # Renamed at the provider, to another person's name and address.
            ("the subject again, renamed", "subject-5", {**named, "preferred_username": "sam"}, joe),
            ("a stranger with a bound address", "subject-6", {**named, **verified}, None),
            ("another account's verified address", "subject-7", {"email": "sam@example.com", **verified}, sam),
        ):
            with self.subTest(case):
                user = _signed_in(subject, **claims)

                if reached is None:
                    self.assertNotIn(user, (joe, sam))
                else:
                    self.assertEqual(user, reached)
                account = user.linked_accounts.get(provider=LinkedAccount.Provider.SIGN_IN)
                self.assertEqual(account.login, sign_in_subject(ISSUER, subject))

    def test_an_address_is_kept_only_when_the_provider_verified_it(self):
        for email, verified, kept in (
            ("typed@example.com", False, ""),
            ("sam@example.com", True, "sam@example.com"),
            ("taken@example.com", False, "sam@example.com"),
            ("new@example.com", True, "new@example.com"),
        ):
            with self.subTest(email=email):
                user = _signed_in("subject-1", preferred_username="sam", email=email, email_verified=verified)
                user.refresh_from_db()
                self.assertEqual(user.email, kept)

    def test_a_sign_in_links_the_accounts_it_claims_until_it_no_longer_does_and_never_another_persons(self):
        first = _signed_in("subject-1", preferred_username="sam", tailscale_principal=" operator@passkey ")
        with self.assertLogs("severino.auth", "WARNING"):
            second = _signed_in("subject-2", preferred_username="kim", tailscale_principal="operator@passkey")

        links = dict(
            first.linked_accounts.exclude(provider=LinkedAccount.Provider.SIGN_IN).values_list("provider", "login")
        )
        self.assertEqual(links, {"tailscale": "operator@passkey"})
        self.assertFalse(second.linked_accounts.exclude(provider=LinkedAccount.Provider.SIGN_IN).exists())

        _signed_in("subject-1", preferred_username="sam", tailscale_principal=["operator@passkey"])
        self.assertFalse(first.linked_accounts.filter(provider="tailscale").exists())


@SIGN_IN
class ResolvedRoleTests(TestCase):
    def test_a_persons_highest_group_gives_their_role_and_a_change_of_it_is_audited(self):
        for groups, role in ((["family"], "viewer"), (["family", "admins"], "operator"), (["family"], "viewer")):
            with self.subTest(groups=groups), no_default_role():
                user = _signed_in("subject-1", preferred_username="joe", groups=groups)
                self.assertEqual(_role(user), role)

        changed = AuditLog.objects.filter(object_type=audited_labels()[PersonRole], action=AuditLog.Action.UPDATED)
        # The person is named in the row itself, so it outlives their account.
        self.assertEqual(
            [(row.metadata["changes"]["role"], row.metadata["actor"]) for row in changed.order_by("pk")],
            [(["viewer", "operator"], "joe"), (["operator", "viewer"], "joe")],
        )

    def test_an_entry_without_a_known_role_stops_hq(self):
        for entries in (["admins"], ["admins=owner"], ["=operator"], ["admins=operator", "admins=viewer"]):
            with self.subTest(entries=entries), self.assertRaises(RuntimeError):
                roles.parse(entries, setting="SEVERINO_OIDC_ROLE_GROUPS")


class WebPrincipalTests(TestCase):
    def test_a_role_permits_what_it_names_and_no_role_nothing(self):
        nobody, viewer = person(username="example-person"), User.objects.create_user("example-viewer")
        roles.assign(viewer, Role.VIEWER)
        principal = web_principal(User.objects.get(pk=viewer.pk))

        self.assertEqual(web_principal(nobody).capabilities, frozenset())
        self.assertTrue(principal.permits(Capability.READ))
        for write in (Capability.MANAGE_INFRASTRUCTURE, "write_projects"):
            self.assertFalse(principal.permits(write))
        with no_default_role():
            self.assertEqual(_role(User.objects.create_superuser("example-admin")), "operator")

    def test_a_link_is_offered_by_what_its_reader_may_open_now_whoever_asked_before(self):
        """What an address opens is remembered for the process, and who may open it never is."""

        log = reverse("core:audit_list")
        viewer = User.objects.create_user("example-viewer")
        roles.assign(viewer, Role.VIEWER)

        self.assertTrue(offered(operator(), log))
        self.assertFalse(offered(User.objects.get(pk=viewer.pk), log))
        self.assertFalse(offered(None, log))
        roles.assign(viewer, Role.OPERATOR)
        self.assertTrue(offered(User.objects.get(pk=viewer.pk), log))
        roles.assign(viewer, Role.VIEWER)
        self.assertFalse(offered(User.objects.get(pk=viewer.pk), log))

    def test_a_viewer_chooses_their_own_theme_and_not_the_dashboard_everyone_shares(self):
        user = User.objects.create_user("example-person")
        roles.assign(user, Role.VIEWER)
        self.client.force_login(user, backend=BACKEND)

        self.client.post(reverse("theme"), form_keyed({"theme": "dark"}))
        self.client.post(reverse("dashboard_glance_settings"), form_keyed({"weather_label": "Outside"}))

        self.assertEqual(theme_for(User.objects.get(pk=user.pk)), "dark")
        self.assertFalse(DashboardConfiguration.objects.filter(weather_label="Outside").exists())

    def test_one_request_reads_the_role_at_most_once(self):
        user = User.objects.create_user("example-person")
        self.client.force_login(user, backend=BACKEND)

        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)

        reads = [query["sql"] for query in queries if "core_personrole" in query["sql"]]
        self.assertLessEqual(len(reads), 1, reads)


class CallbackMixin:
    """The provider's answer to a sign-in, arriving at HQ's callback."""

    STATE = "example-state"

    def _callback(self, claims, *, id_token=None):
        session = self.client.session
        session["oidc_states"] = {self.STATE: {"nonce": NONCE, "code_verifier": None}}
        session.save()
        with (
            _serving(),
            patch.object(
                HQOIDCAuthenticationBackend,
                "get_token",
                return_value={"id_token": id_token or _id_token(sub=SUBJECT), "access_token": "example-access"},
            ),
            patch.object(HQOIDCAuthenticationBackend, "get_userinfo", return_value=claims) as self.userinfo,
        ):
            return self.client.get(reverse("oidc_authentication_callback"), {"code": "example", "state": self.STATE})


@SIGN_IN
class RefusedSignInTests(CallbackMixin, TestCase):
    """A sign-in HQ refuses lands on the sign-in page saying why, and the audit holds the same reason."""

    PERSON = {"sub": SUBJECT, "preferred_username": "example-person", "groups": ["admins"]}

    def test_each_refusal_signs_nobody_in_and_says_why_on_the_page_and_in_the_audit(self):
        def without(*names, **changed):
            return {**{name: value for name, value in self.PERSON.items() if name not in names}, **changed}

        for case, claims, admitted in (
            ("an unknown group", without(groups=["strangers"]), ROLE_GROUPS),
            ("no groups", without("groups"), ROLE_GROUPS),
            ("groups that is not a list", without(groups="admins"), ROLE_GROUPS),
            ("a host that admits nobody", self.PERSON, {}),
            ("no name or address", without("preferred_username"), ROLE_GROUPS),
            ("no subject", without("sub"), ROLE_GROUPS),
        ):
            with self.subTest(case), override_settings(SEVERINO_OIDC_ROLE_GROUPS=admitted):
                response = self._callback(claims)
                shown = self.client.get(response["Location"]).context["sso_failure"]

                denied = AuditLog.objects.filter(object_type="Sign-in", action=AuditLog.Action.DENIED).latest("pk")
                self.assertEqual(shown, denied.message)
                # Which groups exist is the operator's to say.
                self.assertNotIn("strangers", shown)
                self.assertNotIn("_auth_user_id", self.client.session)
        self.assertFalse(User.objects.exists())

    def test_a_refusal_while_signed_in_ends_the_session(self):
        user = User.objects.create_user("example-person")
        bind_sign_in(user, sign_in_subject(ISSUER, SUBJECT))
        elsewhere = Principal(
            "example-client", DEVICE_INTERFACE, frozenset(), person_key=sign_in_subject(ISSUER, SUBJECT)
        )
        minted = roles.Resolution(Role.OPERATOR, timezone.now())
        for case, claims, token, role in (
            ("a token for another client", self.PERSON, _id_token(sub=SUBJECT, aud="example-other"), "operator"),
            # The provider said nothing of their groups, which is no word that they left them.
            ("no groups", {**self.PERSON, "groups": None}, _id_token(sub=SUBJECT), "operator"),
            ("groups that is not a list", {**self.PERSON, "groups": "family"}, _id_token(sub=SUBJECT), "operator"),
            ("no admitted group", {**self.PERSON, "groups": ["strangers"]}, _id_token(sub=SUBJECT), ""),
        ):
            with self.subTest(case):
                self.client.force_login(user, backend=BACKEND)
                response = self._callback(claims, id_token=token)

                self.assertNotIn("_auth_user_id", self.client.session)
                self.assertIn(SSO_FAILURE_SESSION_KEY, self.client.session)
                self.assertIn("sso_failed", response["Location"])
                self.assertEqual(_role(user), role)
                # What they hold in another browser, on a device and through a token minted before goes with it.
                self.assertEqual(bool(web_principal(user).capabilities), bool(role))
                self.assertEqual(bool(held_now(elsewhere).capabilities), bool(role))
                self.assertEqual(roles.held_by(elsewhere.person_key, minted), role)
                # A token HQ refuses is never spent on asking the provider who it names.
                self.assertEqual(self.userinfo.called, claims is not self.PERSON)

    def _answered(self, *held, **answer):
        """Where an answer lands on a session that asked for /projects/ and holds the states ``held``."""

        session = self.client.session
        session["oidc_states"] = {state: {"nonce": NONCE, "code_verifier": None} for state in held}
        session["oidc_login_next"] = "/projects/"
        session.save()
        return self.client.get(reverse("oidc_authentication_callback"), answer)["Location"]

    def test_an_answer_that_names_no_sign_in_of_this_session_is_not_used(self):
        self.client.force_login(User.objects.create_user("example-person"), backend=BACKEND)
        for answer in ({}, {"error": "x"}, *({kind: "x", "state": self.STATE} for kind in ("code", "error"))):
            with self.subTest(answer):
                # Two sign-ins side by side: the session kept the other one's state.
                landed = self._answered("example-other", **answer)
                self.assertIn("_auth_user_id", self.client.session)
                self.assertEqual(landed, "/projects/")
                self.assertIn("example-other", self.client.session["oidc_states"])

    def test_a_cancelled_sign_in_spends_its_state_and_ends_no_session(self):
        cancelled = {"error": "access_denied", "state": self.STATE}
        self.assertIn("sso_failed", self._answered(self.STATE, "example-other", **cancelled))
        self.assertEqual(list(self.client.session["oidc_states"]), ["example-other"])

        self.client.force_login(User.objects.create_user("example-person"), backend=BACKEND)
        landed = self._answered(self.STATE, "example-other", **cancelled)
        self.assertIn("_auth_user_id", self.client.session)
        self.assertEqual(landed, "/projects/")
        self.assertEqual(list(self.client.session["oidc_states"]), ["example-other"])
