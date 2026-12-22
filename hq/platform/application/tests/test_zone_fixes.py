"""A domain's TLS settings raised, and its left-over challenges cleared, as their findings name them."""

from django.test import TestCase, override_settings

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.platform.core.testing import declare, managing_everything

from ..capabilities import execute_capability
from ..inventory_testing import store
from ..security import cli_principal, mcp_principal
from ..zone_fixes import CLEAR_CHALLENGES, RAISE_TLS
from .consent import pressed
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


def renewing() -> None:
    """A certificate whose issuance is under way."""

    certificate = declare("example-wildcard", "tls.certificate", {"certificate_name": "example-wildcard"})
    OperationRequest.objects.create(
        resource=certificate, action=OperationRequest.Action.RENEW, idempotency_key="renew", requested_actor="x"
    )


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

        self.assertTrue(pressed(RAISE_TLS, KEY)["ok"])

        held = ManagedResource.objects.get(kind="cloudflare.zone_tls")
        self.assertEqual((held.spec["ssl"], held.spec["min_tls_version"]), ("strict", "1.2"))
        applies = OperationRequest.objects.filter(resource=held, action=OperationRequest.Action.RECONCILE)
        self.assertEqual(applies.count(), 1)
        # Pressed again once that apply ended (the domain lowered at
        # Cloudflare since), the unchanged declaration is applied again.
        applies.update(state=OperationRequest.State.SUCCEEDED, completed_at=held.updated_at)
        self.assertTrue(pressed(RAISE_TLS, KEY)["ok"])
        self.assertEqual(applies.count(), 2)

    def test_a_held_raise_shows_the_settings_it_raises_and_warns_what_strict_takes_down(self):
        swept(
            {"zone": "example.com", "posture": {"ssl": "full", "min_tls_version": "1.0"}},
            {"zone": "example.net", "posture": {"ssl": "strict", "min_tls_version": "1.2"}},
        )
        domain()

        for asker in (cli_principal(), mcp_principal()):
            answer = execute_capability(RAISE_TLS, {"idempotency_key": "once"}, principal=asker, target=KEY)
            self.assertEqual(answer.get("status"), "awaiting_approval", answer)

        from hq.domains.control_plane.models import ApprovalRequest

        from ..approval_review import review

        card = review(ApprovalRequest.objects.get(pk=answer["approval"]["id"]), cli_principal())
        raised = {row.label: (row.before, row.after) for row in card["preview"].rows}
        self.assertEqual(raised["Minimum TLS version"], ("1.0", "1.2"))
        self.assertIn("Encryption mode", raised)
        (warning,) = card["warnings"]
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
        result = pressed(CLEAR_CHALLENGES, KEY)

        deleting = OperationRequest.objects.filter(action=OperationRequest.Action.DELETE)
        self.assertEqual([operation.resource.spec["name"] for operation in deleting], ["_acme-challenge.example.com"])
        self.assertEqual(len(result["records"]), 1)
        # Asked again while it waits, the same deletion stands alone.
        pressed(CLEAR_CHALLENGES, KEY)
        self.assertEqual(OperationRequest.objects.filter(action=OperationRequest.Action.DELETE).count(), 1)
