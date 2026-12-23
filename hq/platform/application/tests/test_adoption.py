"""Only a connection that manages adopts, and an operator's "not managed" sticks."""

from django.test import TestCase, override_settings

from hq.domains.control_plane.models import ManagedResource, NotManaged, ProviderConnection
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application.tests.consent import consented, pressed
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import connection, declare

from ..adoption import ADOPT, unmanaged
from ..infrastructure import managed, resolved_spec
from ..report_testing import bridged
from ..resource_operations import OperationCommand, request_removal
from ..security import cli_principal
from ..zones import find_zone

ZONE_KIND = "cloudflare.zone"
RECORD_KIND = "cloudflare.dns_record"
RECORD = {
    "zone": "example.com",
    "record_id": "r1",
    "name": "www.example.com",
    "record_type": "A",
    "content": "192.0.2.10",
    "priority": None,
    "proxied": False,
    "ttl": 1,
}
CONTAINER = {
    "name": "example-web",
    "host": "example-host",
    "connection_ref": "example-portainer",
    "stack": "example-project",
}


def swept(**kinds):
    return bridged("inventory", {kind: {"ok": True, "records": records} for kind, records in kinds.items()})


def swept_dns():
    return swept(**{ZONE_KIND: [{"zone": "example.com", "connection_ref": "example-dns"}], RECORD_KIND: [RECORD]})


def held():
    return sorted(ManagedResource.objects.values_list("kind", flat=True))


@override_settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=True)
class AdoptionTests(TestCase):
    def test_a_sweep_adopts_only_through_a_connection_that_manages(self):
        declared_zone = ("example-com", ZONE_KIND, {"zone": "example.com"})
        for case, connections, declared, adopted in (
            ("none", {}, None, []),
            ("observing", {"example-dns": False}, None, []),
            ("managing", {"example-dns": True}, None, [RECORD_KIND, ZONE_KIND]),
            ("the one it names observes", {"example-dns": False, "example-other": True}, None, []),
            # A record names no connection, so every one of its kind has to manage.
            ("named by none", {"example-dns": True, "example-other": False}, declared_zone, [ZONE_KIND]),
        ):
            with self.subTest(case):
                ManagedResource.objects.all().delete()
                ProviderConnection.objects.all().delete()
                for ref, manages in connections.items():
                    connection("cloudflare_api", ref, manages=manages)
                if declared:
                    declare(*declared)
                swept_dns()

                self.assertEqual(held(), adopted)
                zone = find_zone("example.com")
                self.assertEqual((zone.managed, zone.adopt_token, len(zone.records)), (ZONE_KIND in adopted, "", 1))

    def test_a_record_read_before_its_declaration_s_change_applied_is_not_taken_on_again(self):
        connection("cloudflare_api", "example-dns", manages=True)
        swept_dns()
        declared = ManagedResource.objects.filter(kind=RECORD_KIND)
        declared.update(spec={**declared.get().spec, "content": "192.0.2.20"})

        self.assertEqual((swept_dns()["adopted"], declared.count()), ([], 1))

    def test_what_a_person_stopped_managing_stays_so_until_they_manage_it_again(self):
        connection("cloudflare_api", "example-dns", manages=True)
        connection("portainer", "example-portainer", manages=True)
        for kind, sweep, adopted in (
            (ZONE_KIND, swept_dns, [RECORD_KIND, ZONE_KIND]),
            ("portainer.container", lambda: swept(**{"portainer.container": [CONTAINER]}), ["portainer.container"]),
        ):
            with self.subTest(kind):
                ManagedResource.objects.all().delete()
                ProviderInventory.objects.all().delete()
                sweep()
                key = ManagedResource.objects.get(kind=kind).key
                request_removal(OperationCommand(), consented=consented(cli_principal()), current=managed().record(key))
                sweep()
                self.assertEqual(held(), [])
                self.assertTrue(NotManaged.objects.get(kind=kind).actor)

                (item,) = [item for item in unmanaged() if item.kind == kind]
                pressed(ADOPT, kind=kind, token=item.token)
                sweep()
                self.assertEqual(held(), adopted)
                self.assertFalse(NotManaged.objects.exists())
        audited = AuditLog.objects.filter(object_type="Not managed").values_list("action", flat=True)
        self.assertEqual(sorted(audited), sorted([AuditLog.Action.CREATED, AuditLog.Action.DELETED] * 2))

    def test_a_route_no_declaration_accounts_for_is_shown_and_neither_adopted_nor_written(self):
        """It is in the operator's own Caddyfile."""

        kind, on_edge = "caddy.route", {"connection_ref": "example-edge"}
        connection("ssh", "example-edge", manages=True)
        declared = declare("example-route", kind, {**on_edge, "domain": "app.example.com", "upstream": "app:8080"})
        theirs = {**on_edge, "domain": "status.example.com", "upstream": "status:3001", "to_requested_host": False}

        self.assertEqual(swept(**{kind: [theirs]})["adopted"], [])

        (found,) = [item for item in unmanaged() if item.kind == kind]
        self.assertEqual((found.hostname, found.observed_only, found.adoptable), ("status.example.com", True, False))
        self.assertEqual(resolved_spec(declared)["routes"], [{"domain": "app.example.com", "upstream": "app:8080"}])
