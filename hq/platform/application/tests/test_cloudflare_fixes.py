"""A Worker taken off workers.dev, and a name nothing answers at taken off its Access applications, as their findings name them."""

from django.test import TestCase, override_settings

from hq.domains.control_plane.models import ApprovalRequest, ManagedResource, OperationRequest
from hq.domains.control_plane.observations.cloudflare import ACCESS_APP_KIND, WORKER_KIND
from hq.domains.control_plane.provider_adapters.cloudflare import ACCESS_NAMES_KIND, DNS_RECORD_KIND, WORKERS_DEV_KIND
from hq.platform.core.testing import READER, managing_everything

from ..approval_review import preview
from ..capabilities import command_spec, execute_capability
from ..cloudflare_fixes import ACCESS_NAME, CLOSE_WORKERS_DEV, REMOVE_ACCESS_NAME, close_workers_dev, remove_access_name
from ..command_targets import capability_target_options
from ..inventory_testing import store
from ..record_errors import PolicyError, RecordNotFound
from ..resource_operations import OperationCommand
from ..security import Principal, cli_principal, mcp_principal
from ..workers import WORKER
from .consent import consented
from .test_paths import record

DNS = ("cloudflare_api", "example-dns")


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

        close_workers_dev(
            OperationCommand(), consented=consented(cli_principal()), current=WORKER.record("example-worker")
        )

        (declared,) = ManagedResource.objects.filter(kind=WORKERS_DEV_KIND)
        self.assertEqual(declared.spec, {"account_id": "example-account", "worker": "example-worker"})
        self.assertTrue(applied(WORKERS_DEV_KIND))
        # Pressed again once it is applied (the Worker redeployed onto
        # workers.dev), it is one declaration, applied again.
        OperationRequest.objects.update(state=OperationRequest.State.SUCCEEDED, completed_at=declared.updated_at)
        close_workers_dev(
            OperationCommand(), consented=consented(cli_principal()), current=WORKER.record("example-worker")
        )
        self.assertEqual(ManagedResource.objects.filter(kind=WORKERS_DEV_KIND).count(), 1)
        self.assertEqual(len(applied(WORKERS_DEV_KIND)), 2)

    def test_a_target_answers_for_itself(self):
        """The Workers HQ holds are offered to a reader who may read them, and
        a name none has is refused as not found and never held."""

        store(WORKER_KIND, worker(on=True))
        spec = command_spec(CLOSE_WORKERS_DEV)
        nobody = Principal("example-nobody", "web", frozenset())

        offered = capability_target_options(spec, principal=READER)
        self.assertEqual([option.value for option in offered or ()], ["example-worker"])
        self.assertIsNone(capability_target_options(spec, principal=nobody))
        for asker in (mcp_principal(), cli_principal()):
            with self.subTest(asker=asker.interface):
                answer = execute_capability(
                    CLOSE_WORKERS_DEV, {"idempotency_key": "once"}, principal=asker, target="other-worker"
                )
                self.assertEqual(answer["error"]["code"], "not_found", answer)
        self.assertFalse(ApprovalRequest.objects.exists())
        # One who may not run it learns nothing of the name.
        answer = execute_capability(CLOSE_WORKERS_DEV, {}, principal=nobody, target="other-worker")
        self.assertEqual(answer["error"]["code"], "forbidden", answer)

    def test_a_worker_already_off_is_refused(self):
        store(WORKER_KIND, worker(on=False))

        with self.assertRaises(PolicyError):
            close_workers_dev(
                OperationCommand(), consented=consented(cli_principal()), current=WORKER.record("example-worker")
            )
        self.assertFalse(ManagedResource.objects.filter(kind=WORKERS_DEV_KIND))

    def test_a_worker_with_no_custom_domain_is_refused(self):
        """workers.dev is then the only address it answers at."""

        store(WORKER_KIND, worker(on=True, domains=()))

        with self.assertRaises(PolicyError):
            close_workers_dev(
                OperationCommand(), consented=consented(cli_principal()), current=WORKER.record("example-worker")
            )
        self.assertFalse(ManagedResource.objects.filter(kind=WORKERS_DEV_KIND))


@override_settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=True)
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

    def test_a_held_removal_shows_each_application_s_names_and_what_it_is_left_with(self):
        for (row,) in held_from_each_door(self, REMOVE_ACCESS_NAME, "gone.example.com"):
            self.assertEqual(
                (row.label, row.before, row.after),
                ("Example", "gone.example.com, kept.example.com", "kept.example.com"),
            )

    def test_the_name_is_kept_off_each_application_naming_it(self):
        remove_access_name(
            OperationCommand(),
            consented=consented(cli_principal()),
            current=ACCESS_NAME.record("Gone.Example.com"),
        )

        (declared,) = ManagedResource.objects.filter(kind=ACCESS_NAMES_KIND)
        self.assertEqual(declared.spec["removed"], ["gone.example.com"])
        self.assertEqual(declared.spec["app_id"], "example-app")
        self.assertTrue(applied(ACCESS_NAMES_KIND))

    def test_a_name_routed_again_after_its_removal_is_never_taken_off_again(self):
        """The removal is spent once its apply ends, so nothing left standing
        takes the name off the application it is put back on."""

        from ..controller import release_anchor

        remove_access_name(
            OperationCommand(),
            consented=consented(cli_principal()),
            current=ACCESS_NAME.record("gone.example.com"),
        )
        for operation in OperationRequest.objects.filter(resource__kind=ACCESS_NAMES_KIND):
            ended = {"state": OperationRequest.State.SUCCEEDED, "completed_at": operation.created_at}
            OperationRequest.objects.filter(pk=operation.pk).update(**ended)
            operation.refresh_from_db()
            release_anchor(operation)

        standing = {
            name for each in ManagedResource.objects.filter(kind=ACCESS_NAMES_KIND) for name in each.spec["removed"]
        }
        self.assertNotIn("gone.example.com", standing)

    def test_a_name_a_wildcard_record_answers_for_is_refused(self):
        store(DNS_RECORD_KIND, record("*.example.com", "A", "198.51.100.20"))

        with self.assertRaises(PolicyError):
            remove_access_name(
                OperationCommand(),
                consented=consented(cli_principal()),
                current=ACCESS_NAME.record("gone.example.com"),
            )
        self.assertFalse(ManagedResource.objects.filter(kind=ACCESS_NAMES_KIND))

    def test_a_name_no_application_names_is_refused(self):
        with self.assertRaises(RecordNotFound):
            remove_access_name(
                OperationCommand(),
                consented=consented(cli_principal()),
                current=ACCESS_NAME.record("other.example.com"),
            )
