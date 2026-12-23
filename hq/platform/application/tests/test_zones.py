"""Public DNS: identity, the shape of each record type, and the zone view.

The property under test throughout is that a zone holds many records for one
name, so "the same hostname" and "the same record" are different things: a zone
apex with three TXT records, four CAA records and two MX records is the case
that separates them. Getting that wrong does not fail loudly: adoption silently
keeps one record of nine, and a reconciliation edits whichever the provider
happened to return first."""

from django.test import TestCase, override_settings
from django.urls import reverse
from pydantic import ValidationError

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.providers import validate_spec
from hq.platform.application.tests.consent import consented, pressed
from hq.platform.core.testing import declare, managing_everything, operator

from ..adoption import ADOPT, unmanaged, unmanaged_services
from ..infrastructure import save_managed_resource
from ..report_testing import bridged
from ..security import cli_principal
from ..services import prospects
from ..zones import adopt_zone_records, find_zone
from .zone_records import APEX, DNS_CONNECTIONS, RECORD_KIND, ZONE_KIND, ZONES, record, sweep


class SpecShapeTests(TestCase):
    """Rules Cloudflare enforces anyway, enforced at the form instead.

    Every one of these is a rejection the API would issue a minute later inside
    a job result. Caught here it is a red field next to the answer that caused
    it.
    """

    def test_each_rule_refuses_its_shape_at_the_form(self):
        def spec(**fields):
            return {
                "zone": "example.com",
                "name": "app.example.com",
                "record_type": "A",
                "content": "203.0.113.1",
                **fields,
            }

        refused = {
            "an MX record with no priority": spec(record_type="MX", content="mx.example.net"),
            "a priority on a type that has none": spec(priority=10),
            "a proxied TXT record": spec(record_type="TXT", content='"hello"', proxied=True),
            # Cloudflare drives a proxied record's TTL itself and reports 1 for it.
            "a proxied record with its own TTL": spec(proxied=True, ttl=300),
            "a CAA value that is not one": spec(record_type="CAA", content="letsencrypt.org"),
        }
        for case, fields in refused.items():
            with self.subTest(case), self.assertRaises(ValidationError):
                validate_spec(RECORD_KIND, fields)
        validate_spec(RECORD_KIND, spec(record_type="CAA", content='0 issue "letsencrypt.org"'))


@override_settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=True)
class UnmanagedTests(TestCase):
    def setUp(self):
        managing_everything(*DNS_CONNECTIONS)
        sweep()

    def test_they_do_not_appear_as_services(self):
        # A DMARC policy is not a service, and is never filed under an empty name.
        hostnames = {service.hostname for service in unmanaged_services()}
        self.assertNotIn("", hostnames)
        self.assertEqual(hostnames, {"example.com"})

    def test_a_record_is_adopted_by_identity_not_by_name(self):
        target = next(
            item
            for item in unmanaged()
            if item.kind == RECORD_KIND and item.spec["record_type"] == "MX" and item.spec["priority"] == 20
        )
        pressed(ADOPT, kind=RECORD_KIND, token=target.token)
        stored = ManagedResource.objects.get(kind=RECORD_KIND)
        self.assertEqual(stored.spec["content"], "mx02.mail.example.net")
        self.assertEqual(stored.spec["priority"], 20)


@override_settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=True)
class ZoneViewTests(TestCase):
    def setUp(self):
        managing_everything(*DNS_CONNECTIONS)
        sweep(
            records=[
                *APEX,
                record("_acme-challenge.example.net", "TXT", '"leftover-one"', zone="example.net", rid="s1"),
                record("_acme-challenge.example.net", "TXT", '"leftover-two"', zone="example.net", rid="s2"),
                record("example.net", "A", "203.0.113.9", zone="example.net", rid="s3"),
            ],
            zones=[*ZONES, {"zone": "example.net", "connection_ref": "cf-example"}],
        )

    def test_the_apex_sorts_above_its_own_subdomains(self):
        names = [r.name for r in find_zone("example.net").records]
        self.assertEqual(names[0], "example.net")

    def test_a_zone_with_no_caa_says_any_authority_may_issue(self):
        from ..zone_insights import certificates

        card = certificates(find_zone("example.net"))
        self.assertIn("any authority may issue", card.detail)

    def test_adopting_a_whole_zone_is_all_or_nothing(self):
        adopted = adopt_zone_records("example.com", principal=cli_principal())
        self.assertEqual(len(adopted), len(APEX))
        self.assertEqual(ManagedResource.objects.filter(kind=RECORD_KIND).count(), len(APEX))
        self.assertEqual(len(set(adopted)), len(APEX))


class PublicDNSPolicyTests(TestCase):
    """The switch that governs changing public DNS, and what it should govern.

    It exists because public DNS is the one surface where a mistake is
    immediately everybody's problem. It is not a reason to refuse a declaration
    that no controller can act on.
    """

    def setUp(self):
        from hq.platform.core.testing import managing_everything

        managing_everything()

    @override_settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=False)
    def test_what_changes_no_public_dns_can_be_declared_while_changing_it_is_switched_off(self):
        from ..infrastructure import ManagedResourceCommand

        address = {"zone": "example.com", "name": "hq.example.com", "record_type": "A", "content": "192.0.2.1"}
        for key, kind, spec, enabled in (
            # A domain declaration records what HQ is responsible for. Its
            # reconcile is locked, so there is nothing for the switch to protect
            # against, and refusing it would stop an operator saying what HQ owns
            # while preventing no change to anything.
            ("d", ZONE_KIND, {"zone": "example.com"}, True),
            # Nothing acts on a record declared switched off.
            ("r", RECORD_KIND, address, False),
        ):
            with self.subTest(kind):
                command = ManagedResourceCommand(key=key, kind=kind, spec=spec, enabled=enabled)
                save_managed_resource(command, consented=consented(cli_principal()))
                self.assertTrue(ManagedResource.objects.filter(key=key).exists())


@override_settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=True)
class EphemeralRecordTests(TestCase):
    """There is one owner of a declared domain, and it is HQ.

    An ACME challenge is not another system's record. HQ's own controller makes
    it, and HQ's own issuance deletes it seconds later. What separates it from
    the rest is not who made it but how long it is meant to last: working
    material inside one operation, rather than desired state HQ holds to.
    Declaring one would have HQ recreating it the moment issuance was finished
    with it: HQ fighting itself.
    """

    def setUp(self):
        managing_everything(*DNS_CONNECTIONS)
        sweep(
            records=[
                record("example.com", "A", "203.0.113.1", rid="a1"),
                record("_acme-challenge.example.com", "TXT", '"token-one"', rid="s1"),
                record("_acme-challenge.example.com", "TXT", '"token-two"', rid="s2"),
            ]
        )

    def test_taking_on_a_domain_neither_lists_nor_takes_on_its_working_material(self):
        self.assertEqual([r.name for r in find_zone("example.com").listed], ["example.com"])

        adopt_zone_records("example.com", principal=cli_principal())

        declared = ManagedResource.objects.filter(kind=RECORD_KIND)
        self.assertEqual([r.spec["name"] for r in declared], ["example.com"])


@override_settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=True)
class UnrepresentableRecordTests(TestCase):
    """Cloudflare holds record types HQ's model does not describe.

    SRV, NS, PTR, SVCB and more. HQ deliberately models the six it can act on,
    and the rest still exist in the zone. A sweep must not fail because of one
    of them: recording what a provider holds cannot depend on being able to
    declare all of it, and adoption runs inside that same sweep.
    """

    def setUp(self):
        managing_everything(*DNS_CONNECTIONS)
        declare("example-com", ZONE_KIND, {"zone": "example.com"}, enabled=True)
        self.records = [
            record("example.com", "A", "203.0.113.1", rid="a1"),
            record("_sip._tcp.example.com", "SRV", "10 5 5060 sip.example.com", rid="s1"),
            record("example.com", "NS", "ns1.example.net", rid="n1"),
        ]

    def test_the_sweep_records_and_takes_on_what_it_can_express(self):
        """One record HQ cannot model must not cost it the whole zone."""

        result = bridged(
            "inventory",
            {
                ZONE_KIND: {"ok": True, "records": ZONES},
                RECORD_KIND: {"ok": True, "records": self.records},
            },
        )

        self.assertIn(RECORD_KIND, result["recorded"])
        self.assertEqual(len(result["adopted"]), 1)
        declared = ManagedResource.objects.filter(kind=RECORD_KIND)
        self.assertEqual([r.spec["record_type"] for r in declared], ["A"])

        # The rest are still in the zone, and no work the page reports.
        listed = {(r.record_type, r.name) for r in find_zone("example.com").listed}
        self.assertIn(("SRV", "_sip._tcp.example.com"), listed)
        self.assertIn(("NS", "example.com"), listed)
        self.assertEqual(find_zone("example.com").adoptable, ())


class KnownHostTests(TestCase):
    """Who runs a name, read off the name, in one table both cards share."""

    def test_a_host_is_named_by_its_operator_else_its_domain_and_an_address_whole(self):
        from ..known_hosts import operator

        for host, said in (
            ("mx01.mail.icloud.com", "iCloud"),
            ("srv1.someplace.example", "someplace.example"),
            ("198.51.100.72", "198.51.100.72"),
        ):
            self.assertEqual(operator(host), said)


class AliasRecordPlacementTests(TestCase):
    """Where an alias's own declaration belongs.

    Dropped, the CNAME that makes www work appears on no service page at all: a
    real resource, still reconciled, invisible. Merged into the target's
    facets, the two CNAMEs read as two records competing for one name, and HQ
    calls a working site Incomplete.
    """

    def _record(self, key, name, content):
        declare(
            key,
            RECORD_KIND,
            {
                "zone": "example.com",
                "name": name,
                "record_type": "CNAME",
                "content": content,
                "proxied": False,
                "ttl": 1,
            },
            enabled=True,
        )

    def setUp(self):
        self._record("site", "example.com", "example.pages.dev")
        self._record("www", "www.example.com", "example.com")
        self.service = prospects(("example.com",))[0]

    def test_an_alias_stands_beside_the_name_it_serves_and_competes_with_nothing(self):
        self.assertEqual(self.service.faults, ())
        self.assertNotEqual(self.service.status_label, "Incomplete")
        dns = next(f for f in self.service.facets if f.id == "dns")
        self.assertEqual([claim.resource_key for claim in dns.claims], ["site"])
        ((alias, claim),) = self.service.alias_claims
        self.assertEqual((alias, claim.resource_key), ("www.example.com", "www"))

    def test_it_appears_on_the_page_it_belongs_to(self):
        operator(self.client)

        response = self.client.get(reverse("control_plane:service", kwargs={"hostname": "example.com"}))

        self.assertContains(response, reverse("control_plane:detail", args=["www"]))
