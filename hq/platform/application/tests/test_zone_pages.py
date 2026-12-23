"""The zone and DNS resource pages, what they show and the verbs they offer, and publishing a name from one."""

from django.test import TestCase
from django.urls import reverse

from hq.platform.application.markup_testing import all_elements, hrefs
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.tests.consent import consented
from hq.platform.core.testing import declare, managing_everything, operator

from ..derivation_testing import frozen
from ..infrastructure import managed
from ..security import cli_principal
from .finding_examples import AT, visited
from .test_zone_fixes import domain, swept
from .zone_records import DNS_CONNECTIONS, RECORD_KIND, ZONE_KIND, record, sweep


class ZonePageTests(TestCase):
    def test_every_address_of_a_managed_domain_leads_to_its_one_page(self):
        sweep()
        operator(self.client, "op")
        declare("a-domain", ZONE_KIND, {"zone": "example.com"}, status={"connection_ref": "example-dns-api"})
        page = reverse("zones:detail", kwargs={"zone": "example.com"})

        for address in (reverse("zones:index"), reverse("control_plane:detail", kwargs={"key": "a-domain"})):
            self.assertRedirects(self.client.get(address), page)
        self.assertEqual(self.client.get(reverse("zones:detail", kwargs={"zone": "nope.example"})).status_code, 404)
        # Stopping tracking it says the connection that serves it.
        self.assertContains(
            self.client.get(reverse("control_plane:remove", kwargs={"key": "a-domain"})), "example-dns-api"
        )

    def test_the_domains_security_card_leads_with_the_weaker_posture_in_its_tone(self):
        """A card never reads calm over an open problem about what it says."""

        self.enterContext(frozen(AT))
        visited("example.com")
        swept(
            {"zone": "example.com", "posture": {"ssl": "full", "min_tls_version": "1.0"}},
            {"zone": "example.net", "posture": {"ssl": "strict", "min_tls_version": "1.2"}},
        )
        domain()
        domain("example.net")
        operator(self.client)

        page = all_elements(self.client.get(reverse("zones:detail", kwargs={"zone": "example.com"})))

        (security,) = [each for each in page if "fact" in each.classes and each.words.startswith("Security")]
        self.assertIn("tone-attention", security.classes)
        self.assertIn("weaker TLS", security.words)


class PublicDnsOffTests(TestCase):
    """With public DNS changes off the records are read-only, so the page
    offers no control that changes them: every edit and removal there would
    be refused."""

    def setUp(self):
        managing_everything(*DNS_CONNECTIONS)
        sweep(records=[record("app.example.com", "A", "203.0.113.1", rid="r1")])
        declare("example-com", ZONE_KIND, {"zone": "example.com"})
        # A record HQ manages, so its row carries the controls that change it.
        declare(
            "example-com-app",
            RECORD_KIND,
            {
                "zone": "example.com",
                "name": "app.example.com",
                "record_type": "A",
                "content": "203.0.113.1",
                "proxied": False,
                "ttl": 1,
            },
            enabled=True,
        )
        operator(self.client)

    def changes_offered(self):
        response = self.client.get(reverse("zones:detail", kwargs={"zone": "example.com"}))
        self.assertEqual(response.status_code, 200)
        # Letting HQ stop managing the domain leaves its records live, so it
        # stays offered; a record's removal and any edit change them.
        forget = reverse("control_plane:remove", args=["example-com"])
        return [href for href in hrefs(response) if "/edit/" in href or ("/remove/" in href and href != forget)]

    def test_a_record_offers_its_changes_only_while_public_dns_may_change(self):
        with self.settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=False):
            self.assertEqual(self.changes_offered(), [])

        with self.settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=True):
            offered = self.changes_offered()
        self.assertTrue(
            any(href.startswith(reverse("control_plane:edit", args=["example-com-app"])) for href in offered)
        )
        self.assertIn(reverse("control_plane:remove", args=["example-com-app"]), offered)
        # The domain is all a domain's declaration says, so it has no edit.
        domain_edit = reverse("control_plane:edit", args=["example-com"])
        self.assertFalse(any(href.startswith(domain_edit) for href in offered), offered)
        self.assertEqual(self.client.get(domain_edit).status_code, 404)


class CertificateEditFormTests(TestCase):
    def test_editing_a_certificate_asks_what_it_is_and_folds_a_setting_still_at_its_default(self):
        from ..provider_forms import spec_form_class

        def form(**initial):
            drawn = spec_form_class("tls.certificate", lock_identity=True)(
                initial={"certificate_name": "wildcard", **initial}
            )
            return {field.name for field in drawn.primary}, {field.name for field in drawn.advanced}

        asked, _ = form(domains=["example.com"])
        self.assertEqual(asked, {"certificate_name", "domains", "install_on"})
        self.assertIn("renewal_window_days", form(renewal_window_days=45)[0])
        self.assertIn("renewal_window_days", form(renewal_window_days=30)[1])


class PendingRemovalTests(TestCase):
    """A resource with a deletion in flight is on its way out: an apply queued
    now would race the deletion waiting for the same controller."""

    def test_a_queued_removal_withdraws_the_usual_actions_from_the_page_and_the_topology(self):
        from ..resource_operations import OperationCommand, request_removal
        from ..topology import derive_topology

        managing_everything()
        operator(self.client, "op")
        declare("going", "adguard.rewrite", {"domain": "app.example.com", "answer": "10.0.0.1"})

        def offered():
            page = self.client.get(reverse("control_plane:detail", kwargs={"key": "going"})).context
            nodes = derive_topology(principal=cli_principal()).nodes
            node = next(node for node in nodes if node.id == "resource:going")
            return (
                page["view"].record["removal"]["pending"],
                reverse("control_plane:reconcile", kwargs={"key": "going"})
                in {each.url for each in page["page"].actions},
                "reconcile" in {action.name for action in node.actions},
            )

        self.assertEqual(offered(), (False, True, True))

        request_removal(OperationCommand(), consented=consented(cli_principal()), current=managed().record("going"))

        self.assertEqual(offered(), (True, False, False))


class PublishAServiceTests(TestCase):
    """Starting from a name, which is the only thing HQ cannot work out.

    The name is typed once and seeds every resource the service needs.
    """

    def setUp(self):
        operator(self.client, "op")

    def test_a_name_is_all_it_asks_for_and_what_is_none_is_refused(self):
        start = reverse("control_plane:service_start")
        self.assertRedirects(
            self.client.get(start, {"hostname": "New.Example.com."}),
            reverse("control_plane:service", kwargs={"hostname": "new.example.com"}),
        )
        for sent in ("not a hostname", "an_app.example.com", "192.0.2.10"):
            with self.subTest(sent=sent):
                response = self.client.get(start, {"hostname": sent})

                self.assertEqual(response.status_code, 400)
                self.assertIn("hostname", response.context["form"].errors)

    def test_saving_returns_to_the_service_being_built(self):
        """Landing on each resource's own page made the next step a navigation
        problem. The service page is the thing being assembled."""

        managing_everything()
        response = self.client.post(
            reverse("control_plane:create") + "?kind=adguard.rewrite&hostname=new.example.com",
            {
                "domain": "new.example.com",
                "answer": "10.0.0.7",
                **form_keyed(),
            },
        )

        self.assertRedirects(
            response,
            reverse("control_plane:service", kwargs={"hostname": "new.example.com"}),
        )
