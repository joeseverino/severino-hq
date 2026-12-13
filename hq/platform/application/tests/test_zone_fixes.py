"""A domain's TLS settings raised, and its left-over challenges cleared, as their findings name them."""

from django.test import TestCase, override_settings

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.platform.core.testing import declare, managing_everything

from ..capabilities import execute_capability
from ..inventory_testing import store
from ..record_errors import PolicyError
from ..resource_operations import OperationCommand
from ..security import cli_principal, mcp_principal
from ..zone_fixes import CLEAR_CHALLENGES, RAISE_TLS, clear_challenges, raise_tls
from .consent import consented
from .test_paths import record

ZONE = "cloudflare.zone"
RECORD = "cloudflare.dns_record"
# The connection the domain is read and changed through.
DNS = ("cloudflare_api", "example-dns")
KEY = "example-com"


def swept(*zones: dict, records: tuple[dict, ...] = ()) -> None:
    store(ZONE, *({"connection_ref": "example-dns", **found} for found in zones))
    store(RECORD, *records)


def domain(name: str = "example.com") -> ManagedResource:
    return declare(name.replace(".", "-"), ZONE, {"zone": name})


@override_settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=True)
class RaiseTLSTests(TestCase):
    def setUp(self):
        managing_everything(DNS)

    def test_each_setting_rises_to_the_stronger_and_never_falls(self):
        """The strongest other domain has the stronger mode but a lower minimum,
        so the mode rises and the minimum stays where it was."""

        swept(
            {"zone": "example.com", "posture": {"ssl": "full", "min_tls_version": "1.2"}},
            {"zone": "example.net", "posture": {"ssl": "full_strict", "min_tls_version": "1.0"}},
        )
        domain()

        raise_tls(OperationCommand(), consented=consented(cli_principal()), current_key=KEY)

        held = ManagedResource.objects.get(kind="cloudflare.zone_tls")
        self.assertEqual((held.spec["ssl"], held.spec["min_tls_version"]), ("strict", "1.2"))
        applies = OperationRequest.objects.filter(resource=held, action=OperationRequest.Action.RECONCILE)
        self.assertEqual(applies.count(), 1)
        # Pressed again once that apply ended (the domain lowered at
        # Cloudflare since), the unchanged declaration is applied again.
        applies.update(state=OperationRequest.State.SUCCEEDED, completed_at=held.updated_at)
        raise_tls(OperationCommand(), consented=consented(cli_principal()), current_key=KEY)
        self.assertEqual(applies.count(), 2)

    def test_a_domain_none_is_stronger_than_is_refused(self):
        swept(
            {"zone": "example.com", "posture": {"ssl": "strict", "min_tls_version": "1.2"}},
            {"zone": "example.net", "posture": {"ssl": "full", "min_tls_version": "1.2"}},
        )
        domain()

        with self.assertRaises(PolicyError):
            raise_tls(OperationCommand(), consented=consented(cli_principal()), current_key=KEY)
        self.assertIsNone(ManagedResource.objects.get(key=KEY).spec.get("ssl"))

    def test_an_agent_waits_for_a_person(self):
        swept(
            {"zone": "example.com", "posture": {"ssl": "full", "min_tls_version": "1.0"}},
            {"zone": "example.net", "posture": {"ssl": "strict", "min_tls_version": "1.2"}},
        )
        domain()

        result = execute_capability(RAISE_TLS, {"idempotency_key": "once"}, principal=mcp_principal(), target=KEY)

        self.assertEqual(result["status"], "awaiting_approval")
        self.assertFalse(ManagedResource.objects.filter(kind="cloudflare.zone_tls").exists())
        # The raise is to strict, so the person deciding it is warned that a
        # site whose origin lacks a valid certificate goes down.
        from hq.domains.control_plane.models import ApprovalRequest

        from ..approval_review import review

        (warning,) = review(ApprovalRequest.objects.get(), cli_principal())["warnings"]
        self.assertIn("strict", warning.lower())
        self.assertIn("certificate", warning)


@override_settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=True)
class ClearChallengesTests(TestCase):
    def setUp(self):
        managing_everything(DNS)
        self.challenge = record("_acme-challenge.example.com", "TXT", '"example-token"', proxied=False)
        self.spf = record("example.com", "TXT", '"v=spf1 -all"', proxied=False)
        swept({"zone": "example.com"}, records=(self.challenge, self.spf))
        domain()

    def test_only_the_challenge_records_are_deleted(self):
        result = clear_challenges(OperationCommand(), consented=consented(cli_principal()), current_key=KEY)

        deleting = OperationRequest.objects.filter(action=OperationRequest.Action.DELETE)
        self.assertEqual([operation.resource.spec["name"] for operation in deleting], ["_acme-challenge.example.com"])
        self.assertEqual(len(result["records"]), 1)
        # Asked again while it waits, the same deletion stands alone.
        clear_challenges(OperationCommand(), consented=consented(cli_principal()), current_key=KEY)
        self.assertEqual(OperationRequest.objects.filter(action=OperationRequest.Action.DELETE).count(), 1)

    def test_nothing_is_deleted_while_a_certificate_is_issued(self):
        certificate = declare("example-wildcard", "tls.certificate", {"certificate_name": "example-wildcard"})
        OperationRequest.objects.create(
            resource=certificate, action=OperationRequest.Action.RENEW, idempotency_key="renew", requested_actor="x"
        )

        with self.assertRaises(PolicyError):
            clear_challenges(OperationCommand(), consented=consented(cli_principal()), current_key=KEY)
        self.assertFalse(OperationRequest.objects.filter(action=OperationRequest.Action.DELETE))

    def test_an_agent_waits_for_a_person(self):
        result = execute_capability(
            CLEAR_CHALLENGES, {"idempotency_key": "once"}, principal=mcp_principal(), target=KEY
        )

        self.assertEqual(result["status"], "awaiting_approval")
        self.assertFalse(ManagedResource.objects.filter(kind=RECORD))
