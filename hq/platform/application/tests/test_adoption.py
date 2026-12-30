"""What HQ takes on of what the providers hold, exactly as each holds it and
only through a connection that manages, and what it lets go: an operator's
"not managed" and a record removed at its provider both stick."""

from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource, NotManaged, OperationRequest, ProviderConnection
from hq.domains.control_plane.observations.host import SystemdName
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.providers import PROVIDERS, controller_action_policy, validate_spec
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.tests.consent import consented, pressed
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import connection, declare, managing_everything, operator

from .. import adoption
from ..adoption import ADOPT, ADOPT_SERVICE, adopt_discovered, manages_through, unmanaged, unmanaged_services
from ..controller import ControllerReport, claim_next_operation, report_operation
from ..infrastructure import ManagedResourceCommand, ResourceState, managed, resource_health, save_managed_resource
from ..inventory import record_inventory
from ..notifications import PRESS_EACH
from ..record_errors import PolicyError
from ..report_testing import bridged, refused_part
from ..resource_operations import OperationCommand, request_removal
from ..security import cli_principal
from ..url_query import with_query
from ..zones import adopt_zone_records, find_zone
from .inventory_records import A_RECORD, A_REWRITE, ANOTHER, a_sweep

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
OTHER = {**RECORD, "record_id": "r2", "content": "192.0.2.20"}
CONTAINER = {
    "name": "example-web",
    "host": "example-host",
    "connection_ref": "example-portainer",
    "stack": "example-project",
}


def swept(**kinds):
    return bridged("inventory", {kind: {"ok": True, "records": records} for kind, records in kinds.items()})


def swept_dns(*records):
    zones = [{"zone": "example.com", "connection_ref": "example-dns"}]
    return swept(**{ZONE_KIND: zones, RECORD_KIND: records or [RECORD]})


def held():
    return sorted(ManagedResource.objects.values_list("kind", flat=True))


@override_settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=True)
class AdoptionTests(TestCase):
    def test_a_kind_no_provider_declares_is_managed_through_nothing(self):
        manages = ProviderConnection(provider="cloudflare_api", connection_ref="example-a", manages=True)
        self.assertFalse(manages_through([manages])("example.unknown"))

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

    def test_a_change_never_lands_on_the_record_another_declaration_holds(self):
        """One being changed holds its live record until the change is read back."""

        connection("cloudflare_api", "example-dns", manages=True)
        swept_dns(RECORD, OTHER)
        first, second = ManagedResource.objects.filter(kind=RECORD_KIND).order_by("spec__content")

        def says(content, over=None):
            key = over.key if over else "third"
            command = ManagedResourceCommand(key=key, kind=RECORD_KIND, spec={**first.spec, "content": content})
            return save_managed_resource(command, consented=consented(cli_principal()), current=over)

        with self.assertRaisesMessage(PolicyError, first.key):
            says(RECORD["content"], managed().record(second.key))
        says("192.0.2.30", managed().record(first.key))
        with self.assertRaisesMessage(PolicyError, first.key):
            says(RECORD["content"])
        self.assertFalse(OperationRequest.objects.exclude(resource__key=first.key).exists())

    def test_a_change_at_the_provider_that_makes_two_declarations_one_record_keeps_the_older(self):
        connection("cloudflare_api", "example-dns", manages=True)
        swept_dns(RECORD, OTHER)
        kept, let_go = ManagedResource.objects.filter(kind=RECORD_KIND).order_by("created_at")
        ids = {record["content"]: record["record_id"] for record in (RECORD, OTHER)}
        mine, theirs = ids[kept.spec["content"]], ids[let_go.spec["content"]]

        # Each took the other's value: both records are still there.
        swept_dns(
            {**RECORD, "content": kept.spec["content"], "record_id": theirs},
            {**RECORD, "content": let_go.spec["content"], "record_id": mine},
        )
        self.assertEqual(ManagedResource.objects.filter(kind=RECORD_KIND).count(), 2)

        # Then one of them alone, holding the other's value.
        swept_dns({**RECORD, "content": let_go.spec["content"], "record_id": theirs})
        self.assertEqual(ManagedResource.objects.get(kind=RECORD_KIND).key, kept.key)
        gone = AuditLog.objects.get(object_id=str(let_go.pk), action=AuditLog.Action.DELETED)
        self.assertIn(kept.key, gone.message)
        self.assertFalse(OperationRequest.objects.exists())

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

    def test_a_route_is_shown_and_never_adopted(self):
        """It is a line of its server's own files."""

        kind, on_edge = "caddy.route", {"connection_ref": "example-edge"}
        connection("ssh", "example-edge", manages=True)
        theirs = {**on_edge, "domain": "status.example.com", "upstream": "status:3001", "to_requested_host": False}

        self.assertEqual(swept(**{kind: [theirs]})["adopted"], [])

        (found,) = [item for item in unmanaged() if item.kind == kind]
        self.assertEqual((found.hostname, found.observed_only, found.adoptable), ("status.example.com", True, False))

    def test_a_record_hq_removed_is_not_taken_back_on_from_a_list_read_before(self):
        """Every path that writes a declaration reads the stored list, so the removal reaches the list itself."""

        connection("cloudflare_api", "example-dns", manages=True)
        swept_dns()
        record = ManagedResource.objects.get(kind=RECORD_KIND)
        request_removal(OperationCommand(), consented=consented(cli_principal()), current=record)
        claim = claim_next_operation("example-controller", capabilities=((RECORD_KIND, "delete"),))
        done = ControllerReport(success=True, observed_generation=record.generation, status={})
        report_operation(claim["operation"]["id"], done, controller_id="example-controller")
        self.assertEqual(held(), [ZONE_KIND])

        self.assertEqual(adopt_zone_records("example.com", principal=cli_principal()), [])

    def test_removal_through_a_connection_that_only_observes_forgets_and_deletes_nothing(self):
        operator(self.client)
        declare("app-dns", "adguard.rewrite", {"domain": "app.example.com", "answer": "10.0.0.10"})
        connection("adguard", manages=False)

        self.client.post(reverse("control_plane:remove", kwargs={"key": "app-dns"}), form_keyed({"reason": "Retired."}))

        self.assertEqual((held(), OperationRequest.objects.count()), ([], 0))


class AsItIsTests(TestCase):
    """The declaration starts equal to the world, so the first reconcile is a
    no-op: adopted with defaults, a record that was proxied would lose it."""

    def setUp(self):
        managing_everything(("portainer", "a-portainer"))

    def test_a_hostname_is_taken_on_whole_with_every_setting_it_has_or_not_at_all(self):
        rewrite = {"domain": "shop.example.com", "answer": "10.0.0.20"}
        record_inventory(a_sweep(**{"adguard.rewrite": [rewrite], "cloudflare.dns_record": [A_RECORD]}))
        take_on = adoption.take_on

        def second_fails(found, **asked):
            if ManagedResource.objects.exists():
                raise RuntimeError("boom")
            return take_on(found, **asked)

        with mock.patch.object(adoption, "take_on", second_fails):
            self.assertFalse(pressed(ADOPT_SERVICE, hostname="shop.example.com")["ok"])
        self.assertEqual(held(), [])

        pressed(ADOPT_SERVICE, hostname="shop.example.com")

        self.assertEqual(held(), ["adguard.rewrite", "cloudflare.dns_record"])
        self.assertEqual(unmanaged_services(), ())
        spec = ManagedResource.objects.get(kind="cloudflare.dns_record").spec
        self.assertEqual({**spec, **A_RECORD}, spec)
        self.assertEqual(validate_spec("cloudflare.dns_record", spec), spec)

    def test_a_sweep_takes_on_everything_adoptable_but_a_container_no_project_declares(self):
        records = {
            "adguard.rewrite": [A_REWRITE, ANOTHER],
            "portainer.container": [A_COMPOSED_CONTAINER, A_STRAY_CONTAINER],
        }
        # Nobody decided it should exist, so it waits for a person at every sweep.
        for _sweep in range(2):
            bridged("inventory", a_sweep(**records))
            waiting = unmanaged()
            self.assertEqual(
                [(item.identity, item.adoptable) for item in waiting], [(("a-docker-host", "a-stray"), False)]
            )
        self.assertEqual(adopt_discovered("portainer.container", principal=cli_principal()), {"adopted": []})

        pressed(ADOPT, kind="portainer.container", token=waiting[0].token)

        self.assertEqual(unmanaged(), ())

    def test_a_sweep_confirms_what_it_finds_as_declared_and_nothing_else(self):
        """Nothing queues a reconcile for what has not drifted, so a sweep is
        what says an untouched declaration was observed."""

        bridged("inventory", a_sweep(**{"adguard.rewrite": [A_REWRITE]}))
        resource = ManagedResource.objects.get(kind="adguard.rewrite")
        for step in ("swept", "adopted again"):
            with self.subTest(step):
                if step == "adopted again":
                    adopt_discovered("adguard.rewrite", principal=cli_principal())
                    resource.refresh_from_db()
                self.assertEqual(resource.observed_generation, resource.generation)
                self.assertEqual(resource.status.get("domain"), A_REWRITE["domain"])
                self.assertEqual(resource_health(resource)["state"], "healthy")

        before = resource.last_observed_at
        bridged("inventory", {"adguard.rewrite": {"ok": False, "records": [], "error": "timed out"}})
        resource.refresh_from_db()
        self.assertEqual(resource.last_observed_at, before)

        # One that drifted is left for a reconcile.
        resource.spec, resource.generation = {**resource.spec, "answer": "10.0.0.99"}, resource.generation + 1
        resource.save(update_fields=["spec", "generation"])
        bridged("inventory", a_sweep(**{"adguard.rewrite": [A_REWRITE]}))
        resource.refresh_from_db()
        self.assertNotEqual(resource.observed_generation, resource.generation)


A_COMPOSED_CONTAINER = {
    "name": "a-web",
    "host": "a-docker-host",
    "connection_ref": "a-portainer",
    "stack": "a-project",
}
A_STRAY_CONTAINER = {
    "name": "a-stray",
    "host": "a-docker-host",
    "connection_ref": "a-portainer",
    "stack": "",
}


class OnePressTests(TestCase):
    def test_one_press_on_several_says_one_toast_naming_each(self):
        operator(self.client)
        connection("portainer", "example-portainer", manages=True)
        swept(**{"portainer.container": [{**CONTAINER, "stack": "", "name": f"example-{n}"} for n in ("cache", "web")]})
        presses = [
            reverse("control_plane:adopt_record", args=["portainer.container", item.token]) for item in unmanaged()
        ]

        url = with_query(reverse(PRESS_EACH, kwargs={"name": ADOPT}), {"press": presses})
        answered = self.client.post(url, form_keyed({}), follow=True)

        self.assertEqual(
            [str(message) for message in answered.context["messages"]],
            ["HQ now manages “example-cache” and “example-web”."],
        )


class AContainerIsWhatAComposeProjectDeclaresTests(TestCase):
    """A container is forgotten once its machine lists it no more: HQ cannot
    create one, so a declaration of a deleted one could never be met."""

    ELSEWHERE = {**A_COMPOSED_CONTAINER, "name": "b-web", "host": "b-docker-host"}
    ANOTHER = {**A_COMPOSED_CONTAINER, "name": "a-db"}

    def setUp(self):
        managing_everything(("portainer", "a-portainer"))

    def names(self):
        return {resource.spec.get("name") for resource in ManagedResource.objects.filter(kind="portainer.container")}

    def sweep(self, *records, **report):
        return bridged("inventory", {"portainer.container": {"ok": True, "records": list(records), **report}})

    def test_one_its_machine_no_longer_lists_is_forgotten_until_it_returns(self):
        self.sweep(A_COMPOSED_CONTAINER, self.ELSEWHERE)
        declare("example-retired", "example.retired")

        # A machine the sweep did not list keeps its containers.
        result = self.sweep(self.ANOTHER)

        self.assertEqual(self.names(), {"a-db", "b-web"})
        # A record of a kind no provider declares goes with its adapter.
        self.assertEqual(len(result["retired"]), 2)
        self.assertIn("example-retired", result["retired"])
        self.sweep(A_COMPOSED_CONTAINER, self.ANOTHER)
        self.assertIn("a-web", self.names())

    def test_a_partial_listing_forgets_nothing(self):
        self.sweep(A_COMPOSED_CONTAINER)
        self.sweep(self.ANOTHER, refused_parts=[refused_part("")])
        self.assertIn("a-web", self.names())
        self.sweep(ok=False, error="down")
        self.assertIn("a-web", self.names())


class ADeploymentGoesWithItsRepositoryTests(TestCase):
    """HQ declares a deployment under the name its repository had, which a
    rename leaves behind and no later run writes again."""

    def test_one_of_a_renamed_repository_is_forgotten_by_a_whole_read_alone(self):
        managing_everything(("github", "example-github"))
        spec = {"environment": "a-docker-host", "sha": "a" * 40, "run": "0" * 8 + "-0000-0000-0000-" + "0" * 12}
        for name in ("example/new", "example/old"):
            declare(name.replace("/", "-"), "github.deployment", {**spec, "repository": name})

        def sweep(**report):
            records = [{"connection_ref": "example-github", "repository": "example/new"}]
            return bridged("inventory", {"github.repository": {"ok": True, "records": records, **report}})["retired"]

        self.assertEqual(sweep(refused_parts=[refused_part("")]), [])
        self.assertEqual(sweep(), ["example-old"])


def a_unit(name, **fields):
    return {
        "unit": name,
        "load": "loaded",
        "active": "active",
        "sub": "running",
        "read_at": "2026-01-01T00:00:00Z",
        **fields,
    }


class HQsOwnUnitsAreTheInstalledSetTests(TestCase):
    """The units HQ acts on are the ones its release installed, taken on and
    forgotten by the reading alone, with no connection and no click."""

    def sweep(self, *records):
        return bridged("inventory", {"host.unit": {"ok": True, "records": list(records)}})

    def units(self):
        return set(ManagedResource.objects.filter(kind="host.unit").values_list("spec__unit", flat=True))

    def test_a_shipped_unit_is_taken_on_and_forgotten_once_it_leaves(self):
        self.sweep(a_unit("example-job.service"), a_unit("example-job.timer"), a_unit("other.service", foreign=True))

        self.assertEqual(self.units(), {"example-job.service", "example-job.timer"})

        timer = ManagedResource.objects.get(spec__unit="example-job.timer")
        operation = OperationRequest.objects.create(
            resource=timer, action="start", requested_actor="example", idempotency_key="example-start"
        )
        self.sweep(a_unit("example-job.service"))

        self.assertEqual(self.units(), {"example-job.service", "example-job.timer"}, "an unfinished act keeps it")

        operation.state, operation.completed_at = OperationRequest.State.SUCCEEDED, timezone.now()
        operation.save(update_fields=["state", "completed_at"])
        result = self.sweep(a_unit("example-job.service"))

        self.assertEqual(self.units(), {"example-job.service"})
        self.assertEqual(result["retired"], [timer.key])

    def test_a_unit_of_any_type_that_failed_reads_failed_until_it_runs_again(self):
        from ..findings.read import findings

        names = ("example-ring.path", "example-job.timer", "example-job.service", "example-unit.socket")
        failed = {"active": "failed", "sub": "failed", "result": "unit-start-limit-hit"}

        def health():
            return {
                r.spec["unit"]: resource_health(r)["state"] for r in ManagedResource.objects.filter(kind="host.unit")
            }

        self.sweep(*(a_unit(name, **failed) for name in names))
        self.assertEqual(health(), dict.fromkeys(names, ResourceState.DEGRADED))
        # All records still opens on what a person declared.
        declare("example-host", "machine", {"name": "example-host", "addresses": ["192.0.2.10"]})
        operator(self.client)
        listed = self.client.get(reverse("control_plane:list")).content.decode()
        self.assertLess(listed.index("example-host"), listed.index(SystemdName(names[0]).said))
        # Each said once, by the rule that says why and how to start it again.
        rules = [finding["rule"] for finding in findings(principal=cli_principal())["findings"]]
        self.assertEqual((rules.count("unit-failed"), rules.count("reporting-a-fault")), (len(names), 0))

        self.sweep(*(a_unit(name) for name in names))
        self.assertEqual(health(), dict.fromkeys(names, ResourceState.HEALTHY))


class ADeclarationCanAlwaysBeGotRidOfTests(TestCase):
    """Removing a declaration must not depend on HQ being able to delete the
    thing it describes.

    A tailnet device joined by somebody running `tailscale up` on it. HQ never
    created it and has no delete for it, so removing the declaration forgets it.
    """

    def test_a_kind_can_be_removed_or_says_why_not_and_never_both(self):
        for kind, provider in sorted(PROVIDERS.items()):
            if provider.declaration_only:
                removable, explanation = True, ""  # removal forgets the declaration; always available
            else:
                removable, explanation = controller_action_policy(kind, OperationRequest.Action.DELETE)
            with self.subTest(kind=kind):
                self.assertNotEqual(
                    removable,
                    bool(provider.removal_gap),
                    f"{explanation} Implement the delete, mark it declaration-only, or say in `removal_gap` why "
                    "its declarations cannot be removed, and only while they cannot.",
                )
