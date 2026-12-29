"""A browser's press that needs a passkey: sent to the provider, proven by its answer, and finished once."""

from datetime import timedelta
from unittest import mock
from urllib.parse import parse_qsl, urlsplit

from django.conf import settings
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from hq.platform.api.tests.tokens import ISSUER, _serving
from hq.platform.application import passkey
from hq.platform.application.linked_accounts import bind_sign_in, sign_in_subject
from hq.platform.application.markup_testing import elements, select
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.core.models import AgentIdentity, AuditLog
from hq.platform.core.oidc import HQOIDCAuthenticationBackend
from hq.platform.core.testing import operator
from hq.platform.core.tests.test_sign_in_key import KeyedTestCase, TokenEndpoint
from hq.platform.core.tests.test_sign_in_roles import SIGN_IN

AGENT = "example-agent"
SCRIPT = {"X-Requested-With": "XMLHttpRequest"}


@SIGN_IN
@override_settings(SEVERINO_OIDC_ENABLED=True, OIDC_OP_AUTHORIZATION_ENDPOINT=f"{ISSUER}/authorize")
class PasskeyTests(KeyedTestCase, TestCase):
    """An operator lets a blocked agent back in, through a provider that answers as each case says."""

    def setUp(self):
        super().setUp()
        for name in ("example-person", "example-other"):
            bind_sign_in(operator(username=name), sign_in_subject(ISSUER, name))
        self.provider = TokenEndpoint(self.registered())
        self.enterContext(_serving())
        self.enterContext(mock.patch("mozilla_django_oidc.auth.requests.post", self.provider))
        self.enterContext(
            mock.patch.object(
                HQOIDCAuthenticationBackend,
                "get_userinfo",
                side_effect=lambda _access, _id, payload: {
                    "sub": payload["sub"],
                    "preferred_username": payload["sub"],
                    "groups": ["admins"],
                },
            )
        )
        self.agent = AgentIdentity.objects.create(client_id=AGENT, blocked_at=timezone.now())
        self.client = self.browser()

    def browser(self, person="example-person") -> Client:
        client = Client()
        client.force_login(
            HQOIDCAuthenticationBackend().UserModel.objects.get(username=person),
            backend=settings.AUTHENTICATION_BACKENDS[0],
        )
        return client

    def blocked(self) -> bool:
        self.agent.refresh_from_db()
        return self.agent.blocked_at is not None

    def press(self, client=None, *, blocked="false", **headers):
        sent = form_keyed({"__target": AGENT, "blocked": blocked, "next": "/agents/"})
        return (client or self.client).post(reverse("agent_block"), sent, headers=headers)

    def asked(self, answer) -> dict[str, str]:
        """The question the provider is sent, which ``answer`` leads the browser to."""

        went = urlsplit(answer.headers["Location"])
        self.assertEqual(f"{went.scheme}://{went.netloc}{went.path}", f"{ISSUER}/authorize")
        question = dict(parse_qsl(went.query))
        self.assertEqual((question["prompt"], question["max_age"]), ("login", "0"))
        return question

    def confirm(self, question, client=None, **claims):
        """The provider's answer to ``question``, once the person used their passkey."""

        self.provider.id_token = {
            "nonce": question["nonce"],
            "auth_time": int(timezone.now().timestamp()),
            **claims,
        }
        sent = {"code": "example", "state": question["state"]}
        return (client or self.client).get(reverse("oidc_authentication_callback"), sent)

    def finish(self, client=None, **changed):
        """The page the person comes back to, and its form sent as it was drawn, but for what is ``changed``."""

        client = client or self.client
        page = client.get(reverse("passkey"))
        if page.status_code != 200:
            return page, None
        (form,) = select(page, "action", reverse("agent_block"))
        fields = [each.attrs for each in elements(page, "input") if each.inside(form)]
        sent = {each["name"]: each.get("value", "") for each in fields} | changed
        return page, client.post(form.attrs["action"], sent)

    def test_a_press_runs_once_its_person_used_their_passkey_and_only_that_once(self):
        for headers, status in (({}, 302), (SCRIPT, 401)):
            with self.subTest(status=status):
                AgentIdentity.objects.update(blocked_at=timezone.now())
                asked = self.press(**headers)
                self.assertEqual(asked.status_code, status)
                self.assertRedirects(self.confirm(self.asked(asked)), "/passkey/", fetch_redirect_response=False)
                # The way back is a page alone: nothing ran until its form was sent.
                self.assertTrue(self.blocked())
                page, done = self.finish()
                self.assertTrue(select(page, "data-passkey-used"))
                self.assertRedirects(done, "/agents/", fetch_redirect_response=False)
                self.assertFalse(self.blocked())

                AgentIdentity.objects.update(blocked_at=timezone.now())
                self.asked(self.press())
                self.assertTrue(self.blocked())

    def test_nothing_else_proves_a_press(self):
        """Each case is one attack on the way back, which leaves the press asked for again."""

        def another_sessions_state(question):
            other = self.asked(self.press(self.browser()))
            self.confirm({**question, "state": other["state"]})

        def before_the_press(question):
            self.confirm(question, auth_time=int((timezone.now() - timedelta(minutes=1)).timestamp()))

        def no_time(question):
            self.confirm(question, auth_time=None)

        def another_browser(question):
            # A link to the thief's own press, answered by the person whose session was taken.
            taken = self.client.cookies.pop(passkey.COOKIE)
            self.confirm(question)
            self.client.cookies[passkey.COOKIE] = taken.value

        def a_replaced_press(question):
            self.asked(self.press())
            self.confirm(question)

        def cancelled(question):
            sent = {"error": "access_denied", "state": question["state"]}
            answer = self.client.get(reverse("oidc_authentication_callback"), sent)
            self.assertRedirects(answer, "/passkey/", fetch_redirect_response=False)

        for attack in (
            another_sessions_state,
            before_the_press,
            no_time,
            another_browser,
            a_replaced_press,
            cancelled,
        ):
            with self.subTest(attack.__name__):
                attack(self.asked(self.press()))
                page, sent = self.finish()

                self.assertContains(page, "Nothing was changed.")
                self.assertEqual(page.context["page"].title, "Allow example-agent")
                self.assertContains(page, 'href="/agents/"')
                self.asked(sent)
                self.assertTrue(self.blocked())

    def test_a_proof_is_for_the_post_it_was_asked_for(self):
        AgentIdentity.objects.create(client_id="example-second", blocked_at=timezone.now())
        self.confirm(self.asked(self.press()))
        _page, sent = self.finish(__target="example-second")

        self.asked(sent)
        self.assertFalse(AgentIdentity.objects.filter(blocked_at=None).exists())

    def test_an_answer_sent_again_proves_nothing_more(self):
        question = self.asked(self.press())
        self.confirm(question)
        self.finish()
        AgentIdentity.objects.update(blocked_at=timezone.now())
        self.confirm(question)

        self.assertRedirects(self.finish()[0], "/", fetch_redirect_response=False)
        self.assertTrue(self.blocked())

    def test_another_person_signing_in_ends_the_press(self):
        self.confirm(self.asked(self.press()), sub="example-other")

        self.assertRedirects(self.finish()[0], "/", fetch_redirect_response=False)
        self.assertTrue(self.blocked())

    def test_a_refusal_that_comes_back_after_signing_out_starts_an_ordinary_sign_in(self):
        question = self.asked(self.press())
        self.client.logout()
        sent = {"error": "access_denied", "state": question["state"]}
        answer = self.client.get(reverse("oidc_authentication_callback"), sent, follow=True)

        self.assertNotIn("/passkey/", [url for url, _status in answer.redirect_chain])
        self.assertTrue(self.blocked())

    def test_a_press_waits_ten_minutes(self):
        self.confirm(self.asked(self.press()))
        later = timezone.now() + passkey.LIFETIME + timedelta(seconds=1)
        with mock.patch("django.utils.timezone.now", return_value=later):
            self.assertRedirects(self.finish()[0], "/", fetch_redirect_response=False)
        self.assertTrue(self.blocked())

    def test_taking_access_away_asks_nothing_and_neither_does_hq_without_single_sign_on(self):
        AgentIdentity.objects.update(blocked_at=None)
        self.assertRedirects(self.press(blocked="true"), "/agents/", fetch_redirect_response=False)
        self.assertTrue(self.blocked())

        with override_settings(SEVERINO_OIDC_ENABLED=False):
            self.assertRedirects(self.press(), "/agents/", fetch_redirect_response=False)
        self.assertFalse(self.blocked())

    def test_an_ask_is_recorded_as_refused(self):
        self.press()

        denied = AuditLog.objects.get(action=AuditLog.Action.DENIED)
        self.assertEqual(denied.metadata["actor"], "example-person")
