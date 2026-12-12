"""A Worker taken off workers.dev, and a name nothing answers at taken off its Access applications, as their findings name them."""

from django.test import TestCase, override_settings

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.observations.cloudflare import ACCESS_APP_KIND, WORKER_KIND
from hq.domains.control_plane.provider_adapters.cloudflare import ACCESS_NAMES_KIND, WORKERS_DEV_KIND
from hq.platform.core.testing import managing_everything

from ..capabilities import execute_capability
from ..cloudflare_fixes import CLOSE_WORKERS_DEV, REMOVE_ACCESS_NAME, close_workers_dev, remove_access_name
from ..inventory_testing import store
from ..record_errors import PolicyError, RecordNotFound
from ..resource_operations import OperationCommand
from ..security import cli_principal, mcp_principal
from .consent import consented

DNS = ("cloudflare_api", "example-dns")


def worker(*, on: bool) -> dict:
    return {
        "connection_ref": "example-dns",
        "account_id": "example-account",
        "name": "example-worker",
        "domains": ["app.example.com"],
        "on_workers_dev": on,
        "subdomain": "example" if on else "",
    }


def applied(kind: str) -> list[str]:
    return list(
        OperationRequest.objects.filter(resource__kind=kind, action=OperationRequest.Action.RECONCILE).values_list(
            "state", flat=True
        )
    )


@override_settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=True)
class CloseWorkersDevTests(TestCase):
    def setUp(self):
        managing_everything(DNS)

    def test_a_worker_on_workers_dev_is_kept_off_it_and_applied(self):
        store(WORKER_KIND, worker(on=True))

        close_workers_dev(OperationCommand(), consented=consented(cli_principal()), current_slug="example-worker")

        (declared,) = ManagedResource.objects.filter(kind=WORKERS_DEV_KIND)
        self.assertEqual(declared.spec, {"account_id": "example-account", "worker": "example-worker"})
        self.assertTrue(applied(WORKERS_DEV_KIND))
        # Pressed again once it is applied (the Worker redeployed onto
        # workers.dev), it is one declaration, applied again.
        OperationRequest.objects.update(state=OperationRequest.State.SUCCEEDED, completed_at=declared.updated_at)
        close_workers_dev(OperationCommand(), consented=consented(cli_principal()), current_slug="example-worker")
        self.assertEqual(ManagedResource.objects.filter(kind=WORKERS_DEV_KIND).count(), 1)
        self.assertEqual(len(applied(WORKERS_DEV_KIND)), 2)

    def test_a_worker_already_off_is_refused(self):
        store(WORKER_KIND, worker(on=False))

        with self.assertRaises(PolicyError):
            close_workers_dev(OperationCommand(), consented=consented(cli_principal()), current_slug="example-worker")
        self.assertFalse(ManagedResource.objects.filter(kind=WORKERS_DEV_KIND))

    def test_an_agent_waits_for_a_person(self):
        store(WORKER_KIND, worker(on=True))

        result = execute_capability(
            CLOSE_WORKERS_DEV, {"idempotency_key": "once"}, principal=mcp_principal(), target="example-worker"
        )

        self.assertEqual(result.get("status"), "awaiting_approval", result)
        self.assertFalse(ManagedResource.objects.filter(kind=WORKERS_DEV_KIND))


class RemoveAccessNameTests(TestCase):
    def setUp(self):
        managing_everything(DNS)
        store(
            ACCESS_APP_KIND,
            {
                "connection_ref": "example-dns",
                "account_id": "example-account",
                "id": "example-app",
                "name": "Example",
                "domain": "gone.example.com",
                "destinations": ["gone.example.com", "kept.example.com"],
            },
        )

    def test_the_name_is_kept_off_each_application_naming_it(self):
        remove_access_name(OperationCommand(), consented=consented(cli_principal()), current_slug="Gone.Example.com")

        (declared,) = ManagedResource.objects.filter(kind=ACCESS_NAMES_KIND)
        self.assertEqual(declared.spec["removed"], ["gone.example.com"])
        self.assertEqual(declared.spec["app_id"], "example-app")
        self.assertTrue(applied(ACCESS_NAMES_KIND))

    def test_a_name_no_application_names_is_refused(self):
        with self.assertRaises(RecordNotFound):
            remove_access_name(
                OperationCommand(), consented=consented(cli_principal()), current_slug="other.example.com"
            )

    def test_an_agent_waits_for_a_person(self):
        result = execute_capability(
            REMOVE_ACCESS_NAME, {"idempotency_key": "once"}, principal=mcp_principal(), target="gone.example.com"
        )

        self.assertEqual(result.get("status"), "awaiting_approval", result)
        self.assertFalse(ManagedResource.objects.filter(kind=ACCESS_NAMES_KIND))
