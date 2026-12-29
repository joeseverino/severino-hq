"""A person's GitHub account, connected through HQ's App: GitHub's answer, the grant kept, and its end."""

import json
from dataclasses import replace
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

from django.test import TestCase, override_settings
from django.urls import reverse

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.provider_adapters.github_account import ACCOUNT_KIND, CODE_SLOT, account_key
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application import roles
from hq.platform.application.capabilities import run_capability
from hq.platform.application.controller import ControllerReport, claim_next_operation, report_operation
from hq.platform.application.findings.derived import finding_key, raised_findings
from hq.platform.application.github_account import CONNECT, DISCONNECT
from hq.platform.application.inventory_testing import store
from hq.platform.application.linked_accounts import author, bind_sign_in, keep_grant
from hq.platform.application.report_testing import bridged
from hq.platform.application.role_choices import Role
from hq.platform.application.sealed_secrets_testing import SEAL_PUBLIC_KEY, opened
from hq.platform.application.security import (
    AGENT_SURFACES,
    CLI_INTERFACE,
    DEVICE_INTERFACE,
    Principal,
    decides_as,
    operator_capabilities,
    person_of,
    web_principal,
)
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

    def kept(self, *, user=None, of=None, wants="connect", was=None, now=GRANT, number=4242):
        """What HQ says of a grant for ``user``, made in the work that connects or ends the account of ``of``."""

        user = user or self.user
        account = None if was else {"id": number, "login": "example-person"}
        handed = {"person": user.pk, "was": was, "now": now, "account": account}
        work = ManagedResource(kind=ACCOUNT_KIND, spec={"person": (of or user).pk, "wants": wants})
        return keep_grant(OperationRequest(resource=work), handed)

    def connected(self):
        self.back(self.sent_to_github()["state"])
        claim = self.claimed()
        self.assertEqual(self.kept(), "")
        self.reported(claim, message="Connected as @example-person.")
        return LinkedAccount.objects.get(user=self.user, provider="github")

    def raised(self):
        return {finding_key(each) for each in raised_findings(principal=web_principal(self.user))}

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

    def test_work_keeps_a_grant_of_its_own_person_alone_and_a_new_account_only_as_it_connects_one(self):
        second = operator(username="second")
        self.assertNotEqual(self.kept(user=second, of=self.user), "")
        self.assertNotEqual(self.kept(wants="disconnect"), "")
        self.assertFalse(LinkedAccount.objects.filter(provider="github").exists())

        self.connected()
        for asker, done, account, kept in (
            (second, RENEWED, None, False),
            (self.user, RENEWED, {"id": 99, "login": "another"}, False),
            (self.user, RENEWED, None, True),
        ):
            merge = OperationRequest.objects.create(
                action=OperationRequest.Action.MERGE,
                requested_actor=asker.username,
                requested_interface="web",
                idempotency_key=new_key(),
            )
            handed = {"person": self.user.pk, "was": GRANT, "now": done, "account": account}
            with self.subTest(asker=asker.username, account=account):
                self.assertEqual(keep_grant(merge, handed) == "", kept)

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
        raised = self.raised()
        self.kept(was=GRANT, now=None)
        self.assertEqual(self.raised(), raised)
        page = self.client.get(reverse("connection"))
        self.assertContains(page, "Access ended on GitHub.")
        self.assertContains(page, reverse("github_connect"))

        # Connecting it again fails, which is what they read; and they can have HQ forget it, which asks nobody.
        self.back(self.sent_to_github()["state"])
        self.reported(self.claimed(), success=False, message="Example reason.")
        page = self.client.get(reverse("connection"))
        self.assertContains(page, "Example reason.")
        self.assertNotContains(page, "Access ended on GitHub.")
        self.client.post(reverse("github_disconnect"), {RETRY_KEY_FIELD: new_key()})
        self.assertIsNone(self.claimed()["operation"])
        self.assertFalse(LinkedAccount.objects.filter(provider="github").exists())
        self.assertContains(self.client.get(reverse("connection")), "Not connected.")

    def test_an_answer_that_connects_nothing_says_why_but_for_a_cancel(self):
        for error, said in (
            ("access_denied", ""),
            ("redirect_uri_mismatch", "http://testserver/github/callback/"),
            ("application_suspended", "GitHub Support"),
            ("example_error", "example_error"),
            ("", "Press Connect again"),
        ):
            with self.subTest(error):
                state = self.sent_to_github()["state"]
                page = self.client.get(reverse("github_callback"), {"state": state, "error": error}, follow=True)
                told = " ".join(map(str, page.context["messages"]))
                self.assertIn(said, told)
                self.assertEqual(bool(said), bool(told))
        self.assertIsNone(self.claimed()["operation"])

    def test_connect_pressed_once_the_app_lost_its_secret_says_so_where_it_was_pressed(self):
        ProviderInventory.objects.filter(kind="github.webhook").delete()
        page = self.client.post(reverse("github_connect"), follow=True)
        self.assertRedirects(page, reverse("connection"))
        self.assertIn("client secret", " ".join(map(str, page.context["messages"])))

    def test_a_person_who_revokes_it_on_github_ends_it_until_they_connect_again(self):
        linked = self.connected()
        for account_id, sent, held in (
            ("99", timedelta(minutes=1), GRANT),
            # One held up on its way since before they connected.
            ("4242", timedelta(minutes=-1), GRANT),
            ("4242", timedelta(minutes=1), ""),
        ):
            at = (linked.updated_at + sent).isoformat()
            revoked = {
                "provider": "github_app",
                "event": "github_app_authorization.revoked",
                "delivery_id": f"{account_id}/{at}",
                "received_at": at,
                "about": account_id,
                "said_at": "",
                "fact": {"login": "example-person"},
            }
            bridged("events", {"source": "worker", "events": [revoked]})
            linked.refresh_from_db()
            self.assertEqual(linked.grant, held)

    def test_disconnecting_forgets_the_account_though_github_does_not_answer(self):
        self.connected()
        raised = self.raised()
        self.client.post(reverse("github_disconnect"), {RETRY_KEY_FIELD: new_key()})
        claim = self.claimed()
        self.assertEqual(claim["input"], {"code": None, "grant": GRANT})
        self.reported(claim, success=False, message="GitHub did not confirm it.")
        self.assertFalse(LinkedAccount.objects.filter(provider="github").exists())
        self.assertEqual(self.raised(), raised)
        self.assertContains(self.client.get(reverse("connection")), "GitHub did not confirm it.")

    def test_no_agent_connects_or_ends_it_though_its_person_signed_it_in(self):
        self.connected()
        bind_sign_in(self.user, "example-key")
        for surface in AGENT_SURFACES:
            agent = Principal("example-agent", surface, operator_capabilities(), person_key="example-key")
            self.assertEqual(person_of(agent), self.user)
            for name, sent in ((DISCONNECT, {}), (CONNECT, {"code": "c", "verifier": "v", "redirect_uri": "u"})):
                refused = run_capability(name, sent, principal=agent, idempotency_key=new_key())
                self.assertEqual(refused.code, "forbidden")

    def test_a_change_is_the_persons_alone_whose_own_decision_it_is(self):
        self.connected()
        bind_sign_in(self.user, "example-key")
        second = operator(username="second")
        asks = {
            each: Principal("example-agent", each, operator_capabilities(), person_key="example-key")
            for each in (*AGENT_SURFACES, CLI_INTERFACE)
        }
        for surface, agent in asks.items():
            # Its person signed it in, and a standing rule let it run: neither is a decision of theirs.
            self.assertIsNone(author(agent), surface)
            self.assertIsNone(author(replace(agent, approved_by=self.user.username)), surface)

        # A device named as another person is still its own person's.
        device = Principal(second.username, DEVICE_INTERFACE, operator_capabilities(), person_key="example-key")
        for decider in (web_principal(self.user), device):
            own = author(decider)
            approved = author(replace(asks["mcp"], approved_by=decides_as(decider), approval="example"))
            self.assertEqual((own["login"], own["grant"], own["withheld"]), ("example-person", GRANT, None))
            self.assertEqual(approved, own)
        # What the first asked for and the second approved is the second's, who connected nothing.
        theirs = replace(web_principal(self.user), approved_by=decides_as(web_principal(second)), approval="example")
        self.assertEqual((author(theirs)["person"], author(theirs)["grant"]), (second.pk, None))
        self.assertEqual(author(theirs)["withheld"], "not_connected")

    def test_a_person_who_left_or_ended_it_lends_no_name(self):
        self.connected()
        deciding = web_principal(self.user)
        self.kept(was=GRANT, now=None)
        self.assertEqual((author(deciding)["grant"], author(deciding)["withheld"]), (None, "ended"))
        LinkedAccount.objects.filter(user=self.user, provider="github").update(grant=GRANT)
        # One who only reads HQ now asked for it while they operated it.
        roles.assign(self.user, Role.VIEWER)
        self.assertEqual((author(deciding)["grant"], author(deciding)["withheld"]), (None, "no_role"))
        roles.assign(self.user, Role.OPERATOR)
        self.assertEqual(author(deciding)["grant"], GRANT)
        self.user.is_active = False
        self.user.save()
        self.assertEqual((author(deciding)["grant"], author(deciding)["withheld"]), (None, "no_role"))
