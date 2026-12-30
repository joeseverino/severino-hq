"""What HQ notices about a domain: its certificate, its mail, its services, its TLS settings and its registration."""

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.reading_parts import clean_refused_parts
from hq.platform.core.testing import declare

from ..absence import NOT_SET_UP, NotRead, Unreadable
from ..freshness import never_read
from ..report_testing import refused_part
from ..zone_insights import registration, security
from ..zones import Zone, find_zone
from .zone_records import record, sweep


@override_settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=True)
class ZoneInsightTests(TestCase):
    """What the domain page says by joining the zone to what HQ holds elsewhere."""

    def card(self, label):
        return next(each for each in find_zone("example.com").insights if each.label == label)

    def test_email_names_each_provider_that_receives_the_mail_and_says_when_a_domain_is_forgeable(self):
        def mail(*hosts):
            rows = [
                record("example.com", "MX", host, rid=host, priority=priority) for priority, host in enumerate(hosts)
            ]
            sweep(records=rows or [record("example.com", "A", "203.0.113.1", rid="a1")])
            return self.card("Email").value

        # A domain with no mail records at all can be forged.
        self.assertEqual(mail(), NOT_SET_UP)
        self.assertEqual(mail("mx1.example.net", "mx2.example.net"), "example.net")
        # A recognized host is named the way people say it.
        self.assertEqual(mail("mx01.mail.icloud.com", "mx.other.example"), "iCloud and other.example")

    def test_services_are_counted_of_this_domain_alone_and_open_onto_the_list(self):
        sweep()
        for name in ("h0.example.com", "h1.example.com", "app.other.example"):
            declare(name.replace(".", "-"), "adguard.rewrite", {"domain": name, "answer": "pages.example.net"})

        card = self.card("Services")

        self.assertIn("2", card.value)
        self.assertEqual({row["title"] for row in card.rows}, {"h0.example.com", "h1.example.com"})
        # The dialog is an enhancement: behind it is a real address.
        self.assertEqual(card.url, reverse("control_plane:services"))


class AccountReadInsightTests(TestCase):
    """What only the account's credential reads, which is separate and may be refused:
    a read that failed or never came is not one that found nothing."""

    def zone(self, *refused, **read) -> Zone:
        ProviderInventory.objects.update_or_create(
            kind="cloudflare.zone",
            defaults={
                "records": [{"zone": "example.com", "connection_ref": "a-dns", **read}],
                "observed_at": timezone.now(),
                "refused_parts": clean_refused_parts("cloudflare.zone", refused),
            },
        )
        return Zone(zone="example.com", connection_ref="a-dns")

    def test_a_tls_read_refused_or_never_made_is_said_so_with_the_permission_to_grant(self):
        """Neither is "Off", which is a domain served over plain HTTP."""

        reason = "Cloudflare refused: 403"
        here = refused_part("posture", reason=reason, scope="example.com")
        self.assertEqual(security(self.zone()).value, never_read("cloudflare.zone"))
        for refused, said in ((here, "403"), (here | {"refusal": "permission"}, "Zone Settings Read")):
            card = security(self.zone(refused, posture={}))
            self.assertEqual(card.value, Unreadable("refused"))
            self.assertIn(said, card.note)

        elsewhere = refused_part("posture", reason=reason, scope="example.net")
        self.assertEqual(security(self.zone(elsewhere, posture={"ssl": "strict"})).value, "Full (strict)")

    def test_a_registration_nothing_has_read_keeps_its_card_and_says_what_refused_it(self):
        unread = NotRead("the public registry")
        self.assertEqual(registration(self.zone()).value, unread)

        refused = registration(
            self.zone(refused_part("registration", reason="Cloudflare refused: 403"), registration={})
        )
        self.assertEqual(refused.value, unread)
        # A refusal that names no permission is said with the reason kept.
        self.assertIn("Cloudflare refused: 403", refused.note)
