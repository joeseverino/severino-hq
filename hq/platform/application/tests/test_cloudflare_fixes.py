"""A Worker taken off workers.dev, and a name nothing answers at taken off its Access applications, as their findings name them."""

from django.test import TestCase, override_settings

from hq.domains.control_plane.models import ApprovalRequest, ManagedResource, OperationRequest
from hq.domains.control_plane.observations.cloudflare import ACCESS_APP_KIND, WORKER_KIND
from hq.domains.control_plane.provider_adapters.cloudflare import ACCESS_NAMES_KIND, DNS_RECORD_KIND, WORKERS_DEV_KIND
from hq.platform.core.testing import managing_everything

from ..approval_review import preview
from ..capabilities import execute_capability
from ..cloudflare_fixes import CLOSE_WORKERS_DEV, REMOVE_ACCESS_NAME
from ..controller import release_anchor
from ..inventory_testing import store
from ..security import cli_principal, mcp_principal
from .consent import pressed
from .test_paths import record

DNS = ("cloudflare_api", "example-dns")
APPLICATION = {
    "connection_ref": "example-dns",
    "account_id": "example-account",
    "id": "example-app",
    "name": "Example",
    "domain": "gone.example.com",
    "destinations": ["gone.example.com", "kept.example.com"],
}


def every_answer_read() -> None:
    """Each kind that can say a name answers, read, with one name of example.com answering."""

    store(DNS_RECORD_KIND, record("kept.example.com", "A", "198.51.100.20"))
    for kind in ("adguard.rewrite", WORKER_KIND):
        store(kind)


def worker(*, on: bool, domains: tuple[str, ...] = ("app.example.com",)) -> dict:
    return {
        "connection_ref": "example-dns",
        "account_id": "example-account",
        "name": "example-worker",
        "domains": list(domains),
        "on_workers_dev": on,
        "subdomain": "example" if on else "",
    }


def applied(kind: str) -> list[str]:
    return list(
        OperationRequest.objects.filter(resource__kind=kind, action=OperationRequest.Action.RECONCILE).values_list(
            "state", flat=True
        )
    )


def held_from_each_door(case: TestCase, name: str, target: str):
    """What the card of ``name`` on ``target`` compares, held for an agent and for the host's shell."""

    for asker in (mcp_principal(), cli_principal()):
        with case.subTest(asker=asker.interface):
            answer = execute_capability(name, {"idempotency_key": "once"}, principal=asker, target=target)
            case.assertEqual(answer.get("status"), "awaiting_approval", answer)
            yield preview(ApprovalRequest.objects.get(pk=answer["approval"]["id"])).rows


@override_settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=True)
class CloseWorkersDevTests(TestCase):
    def setUp(self):
        managing_everything(DNS)

    def test_a_held_close_shows_each_address_it_turns_off(self):
        """Its title names the workers.dev address alone."""

        store(WORKER_KIND, {**worker(on=True), "previews": True})
        for shown in held_from_each_door(self, CLOSE_WORKERS_DEV, "example-worker"):
            self.assertEqual(
                [(row.label, row.before, row.after) for row in shown],
                [("workers.dev address", "yes", "no"), ("Preview URLs", "yes", "no")],
            )

    def test_a_worker_on_workers_dev_is_kept_off_it_and_applied(self):
        store(WORKER_KIND, worker(on=True))
        self.assertTrue(pressed(CLOSE_WORKERS_DEV, "example-worker")["ok"])

        (declared,) = ManagedResource.objects.filter(kind=WORKERS_DEV_KIND)
        self.assertEqual(declared.spec, {"account_id": "example-account", "worker": "example-worker"})
        self.assertTrue(applied(WORKERS_DEV_KIND))
        # Pressed again once it is applied (the Worker redeployed onto
        # workers.dev), it is one declaration, applied again.
        OperationRequest.objects.update(state=OperationRequest.State.SUCCEEDED, completed_at=declared.updated_at)
        self.assertTrue(pressed(CLOSE_WORKERS_DEV, "example-worker")["ok"])
        self.assertEqual(ManagedResource.objects.filter(kind=WORKERS_DEV_KIND).count(), 1)
        self.assertEqual(len(applied(WORKERS_DEV_KIND)), 2)


@override_settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=True)
class RemoveAccessNameTests(TestCase):
    def setUp(self):
        managing_everything(DNS)
        store(ACCESS_APP_KIND, APPLICATION)
        every_answer_read()

    def test_a_held_removal_shows_each_application_s_names_and_what_it_is_left_with(self):
        for (row,) in held_from_each_door(self, REMOVE_ACCESS_NAME, "gone.example.com"):
            self.assertEqual(
                (row.label, row.before, row.after),
                ("Example", "gone.example.com, kept.example.com", "kept.example.com"),
            )

    def test_the_name_is_taken_off_each_application_once_and_never_again_once_routed(self):
        self.assertTrue(pressed(REMOVE_ACCESS_NAME, "Gone.Example.com")["ok"])

        (declared,) = ManagedResource.objects.filter(kind=ACCESS_NAMES_KIND)
        self.assertEqual((declared.spec["app_id"], declared.spec["removed"]), ("example-app", ["gone.example.com"]))
        (operation,) = OperationRequest.objects.filter(resource=declared)

        # The removal is spent once its apply ends, so nothing left standing
        # takes the name off the application it is put back on.
        operation.state, operation.completed_at = OperationRequest.State.SUCCEEDED, operation.created_at
        operation.save()
        release_anchor(operation)

        standing = ManagedResource.objects.filter(kind=ACCESS_NAMES_KIND)
        self.assertNotIn("gone.example.com", {name for each in standing for name in each.spec["removed"]})
