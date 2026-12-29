"""A person's GitHub account, connected through HQ's App: GitHub's answer, the grant kept, and its end."""

import json
from urllib.parse import parse_qs, urlsplit

from django.test import TestCase, override_settings
from django.urls import reverse

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.provider_adapters.github import ACCOUNT_KIND, CODE_SLOT, account_key
from hq.platform.application.capabilities import run_capability
from hq.platform.application.controller import ControllerReport, claim_next_operation, report_operation
from hq.platform.application.github_account import CONNECT, DISCONNECT
from hq.platform.application.inventory_testing import store
from hq.platform.application.linked_accounts import keep_grant
from hq.platform.application.sealed_secrets_testing import SEAL_PUBLIC_KEY, opened
from hq.platform.application.security import API_INTERFACE, Principal, operator_capabilities
from hq.platform.application.web_writes import RETRY_KEY_FIELD, new_key
from hq.platform.core.models import AuditLog, LinkedAccount
from hq.platform.core.testing import connection, operator, person

CONTROLLER = "example-controller"
GRANT, RENEWED = "hq2.00000000.Zmlyc3Q", "hq2.00000000.c2Vjb25k"


@override_settings(SEVERINO_SEAL_PUBLIC_KEY=SEAL_PUBLIC_KEY)
class GitHubAccountTests(TestCase):
    def setUp(self):
        self.user = operator(self.client)
        connection("github_app", "hq-app", manages=True)
        store(
            "github.webhook",
            {"connection_ref": "hq-app", "app": "example-app", "owner": "example", "client_id": "Iv23example"},
        )

    def sent_to_github(self):
        answer = self.client.post(reverse("github_connect"))
        self.assertTrue(answer["Location"].startswith("https://github.com/login/oauth/authorize?"))
        return {name: value for name, (value,) in parse_qs(urlsplit(answer["Location"]).query).items()}

    def back(self, state, code="example-code"):
        return self.client.get(reverse("github_callback"), {"state": state, "code": code})

    def claimed(self):
        return claim_next_operation(CONTROLLER, capabilities=((ACCOUNT_KIND, "reconcile"),))

    def reported(self, claim, *, success=True, message=""):
        report = ControllerReport(success, claim["resource"]["generation"], message=message, changed=success)
        report_operation(claim["operation"]["id"], report, controller_id=CONTROLLER)

    def kept(self, *, user=None, was=None, now=GRANT, number=4242):
        account = None if was else {"id": number, "login": "example-person"}
        handed = {"person": (user or self.user).pk, "was": was, "now": now, "account": account}
        return keep_grant(handed)

    def connected(self):
        self.back(self.sent_to_github()["state"])
        claim = self.claimed()
        self.assertEqual(self.kept(), "")
        self.reported(claim, message="Connected as @example-person.")
        return LinkedAccount.objects.get(user=self.user, provider="github")

    def test_githubs_code_reaches_only_the_controller_and_goes_with_its_work(self):
        asked = self.sent_to_github()
        self.back(asked["state"])

        claim = self.claimed()
        sent = json.loads(opened(claim["input"]["code"], account_key(self.user.pk), CODE_SLOT))
        self.assertEqual((sent["code"], sent["redirect_uri"]), ("example-code", asked["redirect_uri"]))
        self.assertNotIn("example-code", str(list(AuditLog.objects.values())))
        self.kept()
        self.reported(claim)
        self.assertFalse(ManagedResource.objects.filter(kind=ACCOUNT_KIND).exists())
        self.assertContains(self.client.get(reverse("connection")), "@example-person")

    def test_a_state_connects_once_and_only_in_the_session_that_asked(self):
        state = self.sent_to_github()["state"]
        self.back("another-state")
        self.back(state)
        self.assertIsNone(self.claimed()["operation"])

        state = self.sent_to_github()["state"]
        self.back(state)
        claim = self.claimed()
        self.kept()
        self.reported(claim)
        LinkedAccount.objects.all().delete()
        self.back(state)
        self.assertIsNone(self.claimed()["operation"])

    def test_an_account_is_one_persons_by_its_number(self):
        self.connected()
        self.assertIn("another person", self.kept(user=person(username="second")))
        # A login passed on to someone else is another account.
        self.assertEqual(self.kept(user=person(username="third"), number=99), "")

    def test_a_grant_is_kept_only_over_the_one_it_was_made_from(self):
        linked = self.connected()
        self.assertEqual(self.kept(was=GRANT, now=RENEWED), "")
        self.assertNotEqual(self.kept(was=GRANT, now="hq2.00000000.dGhpcmQ"), "")
        # One made from the old pair says nothing of the new one's end either.
        self.assertNotEqual(self.kept(was=GRANT, now=None), "")
        linked.refresh_from_db()
        self.assertEqual(linked.grant, RENEWED)

    def test_a_grant_github_ended_offers_connect_again(self):
        self.connected()
        self.kept(was=GRANT, now=None)
        page = self.client.get(reverse("connection"))
        self.assertContains(page, "GitHub ended this connection.")
        self.assertContains(page, reverse("github_connect"))

    def test_disconnecting_forgets_the_account_though_github_does_not_answer(self):
        self.connected()
        self.client.post(reverse("github_disconnect"), {RETRY_KEY_FIELD: new_key()})
        claim = self.claimed()
        self.assertEqual(claim["input"], {"code": None, "grant": GRANT})
        self.reported(claim, success=False, message="GitHub did not confirm it.")
        self.assertFalse(LinkedAccount.objects.filter(provider="github").exists())
        self.assertContains(self.client.get(reverse("connection")), "GitHub did not confirm it.")

    def test_no_agent_ends_it_whatever_it_was_granted(self):
        self.connected()
        agent = Principal("example-agent", API_INTERFACE, operator_capabilities())
        for name, sent in ((DISCONNECT, {}), (CONNECT, {"code": "c", "verifier": "v", "redirect_uri": "u"})):
            refused = run_capability(name, sent, principal=agent, idempotency_key=new_key())
            self.assertEqual(refused.code, "forbidden")
