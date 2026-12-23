"""Adopting what the providers hold without changing it.

The safety property that makes one-click adoption defensible: the spec is read
back out of the live record, so the declaration starts equal to the world and
the first reconciliation is a no-op. Otherwise adopting a proxy host would
reset it to HQ's defaults (HSTS off, for one).
"""

from unittest import mock

from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.providers import PROVIDERS, controller_action_policy, validate_spec
from hq.platform.core.testing import declare, managing_everything

from .. import adoption
from ..adoption import ADOPT, ADOPT_SERVICE, adopt_discovered, unmanaged, unmanaged_services
from ..inventory import record_inventory
from ..report_testing import bridged, refused_part
from ..security import cli_principal
from .consent import pressed
from .inventory_records import A_PROXY, A_REWRITE, ANOTHER, a_sweep


class AdoptionTests(TestCase):
    def setUp(self):
        managing_everything()
        record_inventory(a_sweep(**{"npm.proxy_host": [A_PROXY], "adguard.rewrite": [A_REWRITE]}))

    def test_adopting_captures_the_record_exactly_as_it_is(self):
        """The whole safety argument: the first reconcile after this is a no-op.

        Every setting comes from the live record. Adopting with defaults would
        turn HSTS off on a host that had it on.
        """
        pressed(ADOPT, kind="npm.proxy_host", hostname="shop.example.com")

        spec = ManagedResource.objects.get(kind="npm.proxy_host").spec
        self.assertTrue(spec["hsts_enabled"])
        self.assertTrue(spec["hsts_subdomains"])
        self.assertTrue(spec["trust_forwarded_proto"])
        self.assertTrue(spec["websocket"])
        self.assertEqual(spec["forward_port"], 3000)
        self.assertEqual(validate_spec("npm.proxy_host", spec), spec)


class AdoptServiceTests(TestCase):
    """A hostname is one decision, even when it is several records."""

    def setUp(self):
        managing_everything()
        record_inventory(
            a_sweep(
                **{
                    "adguard.rewrite": [{"domain": "shop.example.com", "answer": "10.0.0.20"}],
                    "npm.proxy_host": [A_PROXY],
                }
            )
        )

    def test_adopting_a_hostname_takes_everything_behind_it(self):
        pressed(ADOPT_SERVICE, hostname="shop.example.com")

        self.assertEqual(ManagedResource.objects.count(), 2)
        self.assertEqual(unmanaged_services(), ())

    def test_a_failure_partway_adopts_nothing(self):
        """Half a service is worse than none: HQ would own the ingress and not
        the name, and the service page would show a gap that is not real."""
        take_on = adoption.take_on

        def second_fails(found, **asked):
            if ManagedResource.objects.exists():
                raise RuntimeError("boom")
            return take_on(found, **asked)

        with mock.patch.object(adoption, "take_on", second_fails):
            self.assertFalse(pressed(ADOPT_SERVICE, hostname="shop.example.com")["ok"])

        self.assertFalse(ManagedResource.objects.exists())


class NothingWaitsToBeOptedInTests(TestCase):
    """Through a connection that manages, everything adoptable is adopted.

    The one exception is a container no compose project declares: nobody
    decided it should exist, so it waits for a person and a finding says so.
    """

    def setUp(self):
        managing_everything(("cloudflare_api", "a-token"), ("portainer", "a-portainer"))

    def test_everything_adoptable_is_adopted_and_only_a_stackless_container_waits(self):
        bridged(
            "inventory",
            a_sweep(
                **{
                    "adguard.rewrite": [A_REWRITE, ANOTHER],
                    "npm.proxy_host": [A_PROXY],
                    "portainer.container": [A_COMPOSED_CONTAINER, A_STRAY_CONTAINER],
                    "cloudflare.zone": [{"zone": "example.com", "connection_ref": "a-token"}],
                }
            ),
        )

        self.assertTrue(ManagedResource.objects.filter(kind="cloudflare.zone").exists())
        waiting = unmanaged()

        self.assertEqual([item for item in waiting if item.adoptable], [])
        self.assertEqual(
            [(item.kind, item.identity) for item in waiting],
            [("portainer.container", ("a-docker-host", "a-stray"))],
        )


class ASweepConfirmsWhatItFindsTests(TestCase):
    """A sweep is HQ going and looking, so it may write down what it saw.

    Nothing queues a reconcile for a resource that has not drifted, so if only
    a reconcile recorded an observation, an untouched declaration would read
    "never reported" indefinitely while every part of its service is running.
    Adoption is the one write that starts in sync, so it says so too.
    """

    def setUp(self):
        managing_everything()
        bridged("inventory", a_sweep(**{"adguard.rewrite": [A_REWRITE]}))
        self.resource = ManagedResource.objects.get(kind="adguard.rewrite")

    def test_what_a_sweep_adopted_or_found_unchanged_is_observed_and_healthy(self):
        from hq.platform.application.infrastructure import resource_health

        for step in ("swept", "adopted again"):
            with self.subTest(step):
                if step == "adopted again":
                    adopt_discovered("adguard.rewrite", principal=cli_principal())
                    self.resource.refresh_from_db()
                self.assertEqual(self.resource.observed_generation, self.resource.generation)
                self.assertIsNotNone(self.resource.last_observed_at)
                self.assertEqual(self.resource.status.get("domain"), A_REWRITE["domain"])
                self.assertEqual(resource_health(self.resource)["state"], "healthy")

    def test_a_declaration_that_has_drifted_is_left_for_a_reconcile(self):
        """Calling drift "observed" hides the difference this model exists for."""

        self.resource.spec = {**self.resource.spec, "answer": "10.0.0.99"}
        self.resource.generation += 1
        self.resource.save(update_fields=["spec", "generation"])

        bridged("inventory", a_sweep(**{"adguard.rewrite": [A_REWRITE]}))

        self.resource.refresh_from_db()
        self.assertNotEqual(self.resource.observed_generation, self.resource.generation)

    def test_a_provider_that_could_not_be_reached_confirms_nothing(self):
        before = ManagedResource.objects.get(kind="adguard.rewrite").last_observed_at

        bridged("inventory", {"adguard.rewrite": {"ok": False, "records": [], "error": "timed out"}})

        self.assertEqual(ManagedResource.objects.get(kind="adguard.rewrite").last_observed_at, before)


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


class AContainerIsWhatAComposeProjectDeclaresTests(TestCase):
    """A container is taken on unasked only when a compose file declares it,
    and forgotten once its machine lists it no more: HQ cannot create one, so
    a declaration of a deleted one could never be met."""

    ELSEWHERE = {**A_COMPOSED_CONTAINER, "name": "b-web", "host": "b-docker-host"}
    ANOTHER = {**A_COMPOSED_CONTAINER, "name": "a-db"}

    def setUp(self):
        managing_everything(("portainer", "a-portainer"))

    def names(self):
        return {resource.spec.get("name") for resource in ManagedResource.objects.filter(kind="portainer.container")}

    def sweep(self, *records, **report):
        return bridged("inventory", {"portainer.container": {"ok": True, "records": list(records), **report}})

    def test_one_no_project_declares_waits_for_a_person_at_every_sweep(self):
        for _sweep in range(2):
            self.sweep(A_COMPOSED_CONTAINER, A_STRAY_CONTAINER)
            self.assertEqual(self.names(), {"a-web"})
        self.assertEqual(adopt_discovered("portainer.container", principal=cli_principal()), {"adopted": []})

        (item,) = unmanaged()
        pressed(ADOPT, kind="portainer.container", token=item.token)

        self.assertEqual(self.names(), {"a-web", "a-stray"})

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

    def test_a_partial_listing_or_one_on_demand_forgets_nothing(self):
        self.sweep(A_COMPOSED_CONTAINER)
        self.sweep(self.ANOTHER, refused_parts=[refused_part("")])
        self.assertIn("a-web", self.names())
        self.sweep(ok=False, error="down")
        self.assertIn("a-web", self.names())

        resource = ManagedResource.objects.get(spec__name="a-web")
        resource.spec = {**resource.spec, "on_demand": True}
        resource.save(update_fields=["spec"])
        self.sweep(self.ANOTHER)
        self.assertIn("a-web", self.names())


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
        from ..findings.derived import findings
        from ..infrastructure import ResourceState, resource_health

        names = ("example-ring.path", "example-job.timer", "example-job.service", "example-unit.socket")
        failed = {"active": "failed", "sub": "failed", "result": "unit-start-limit-hit"}

        def health():
            return {
                r.spec["unit"]: resource_health(r)["state"] for r in ManagedResource.objects.filter(kind="host.unit")
            }

        self.sweep(*(a_unit(name, **failed) for name in names))
        self.assertEqual(health(), dict.fromkeys(names, ResourceState.DEGRADED))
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
