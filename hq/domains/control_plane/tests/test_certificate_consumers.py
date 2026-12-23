"""Where a certificate goes: consumers derived from targets, confirmed by verifying, recorded in places."""

from datetime import timedelta

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from hq.platform.application.controller import ControllerReport, report_operation
from hq.platform.application.infrastructure import resolved_spec
from hq.platform.application.inventory_testing import store
from hq.platform.application.report_testing import certificate_served
from hq.platform.core.testing import connection, declare

from ..models import ManagedResource, OperationRequest
from ..provider_adapters.declarations import TLSDeliveryTargetSpec
from ..provider_spec import ProviderResolutionContext
from ..providers import resolve_provider_spec
from .certificate_cases import certificate_spec, declare_targets


class DerivedConsumerTests(TestCase):
    def test_a_covered_name_answering_at_the_target_is_a_consumer_beside_the_written_ones(self):
        """A list typed on the target misses a second name served from the same
        box, while that name's own page says the certificate covers it. A record
        HQ holds and has not applied is an intention, so it is no consumer yet."""

        declare_targets()
        declare("pending-dns", "adguard.rewrite", {"domain": "pending.example.com", "answer": "192.0.2.19"})
        certificate = declare("example-wildcard", "tls.certificate", certificate_spec())
        store(
            "adguard.rewrite",
            {"domain": "edge.example.com", "answer": "192.0.2.19"},
            {"domain": "status.example.com", "answer": "192.0.2.19"},
            # The same box and not covered, then covered and somewhere else.
            {"domain": "unrelated.invalid", "answer": "192.0.2.19"},
            {"domain": "elsewhere.example.com", "answer": "192.0.2.44"},
        )
        edge = connection("ssh", "edge")
        # A target reached by a name is on the machine the name answers at.
        for endpoint in ("192.0.2.19:7722", "https://edge.example.com"):
            with self.subTest(endpoint=endpoint):
                edge.endpoint = endpoint
                edge.save(update_fields=["endpoint"])

                consumers = {item["connection_ref"]: item for item in resolved_spec(certificate)["consumers"]}

                self.assertEqual(
                    set(consumers["edge"]["verify_domains"]),
                    {"edge.example.com", "status.example.com", "health.example.com"},
                )


class DeliveryTargetConfirmationTests(TestCase):
    def test_a_verified_certificate_confirms_only_the_targets_it_was_seen_at(self):
        """Nothing sweeps a target, so the reconcile that read back what it
        serves is the one evidence it was ever reached."""

        issued = declare("example-wildcard", "tls.certificate", certificate_spec())
        uploaded = declare(
            "uploaded", "tls.uploaded_certificate", {"certificate_name": "uploaded", "install_on": ["edge"]}
        )
        seen = certificate_served(consumers=[{"consumer": "edge-caddy", "domain": "health.example.com"}])
        edge = {"edge-certificate-target"}
        for case, certificate, status, confirmed in (
            ("nothing observed", issued, certificate_served(), set()),
            ("seen at one", issued, seen, edge),
            ("installed there", uploaded, {"certificate_name": "uploaded", "domains": []}, edge),
        ):
            with self.subTest(case):
                targets = ManagedResource.objects.filter(kind="tls.delivery_target")
                targets.delete()
                declare_targets()
                operation = OperationRequest.objects.create(
                    resource=certificate,
                    action=OperationRequest.Action.RECONCILE,
                    idempotency_key=case,
                    state=OperationRequest.State.CLAIMED,
                    claimed_by="example-controller",
                    lease_expires_at=timezone.now() + timedelta(minutes=5),
                    input={"generation": certificate.generation},
                )

                report_operation(
                    str(operation.pk),
                    ControllerReport(success=True, observed_generation=certificate.generation, status=status),
                    controller_id="example-controller",
                )

                observed = targets.filter(last_observed_at__isnull=False)
                self.assertEqual(set(observed.values_list("key", flat=True)), confirmed)


class RecordingTargetTests(SimpleTestCase):
    """A place that records a certificate rather than serving it.

    What is written there is fixed in the adapter; a declaration, which an
    operator edits, says only which connection, vault and item.
    """

    PROXY = {
        "kind": "npm",
        "connection_ref": "a-proxy",
        "name": "a-proxy-certificate",
        "certificate_resource": "",
        "verify_domains": ["shop.example.test"],
        "certificate_directory": "",
        "discover_covered_hosts": False,
        "install_domains": [],
        "vault": "",
        "item": "",
    }
    VAULT = {
        **PROXY,
        "kind": "onepassword",
        "connection_ref": "a-password-manager",
        "name": "where-certificates-are-noted",
        "verify_domains": [],
        "vault": "An Example Vault",
        "item": "An Example Certificate Item",
    }

    def resolve(self, *targets, kind="tls.certificate", **spec):
        spec |= {"certificate_name": "an-example", "install_on": [target["connection_ref"] for target in targets]}
        return resolve_provider_spec(kind, spec, context=ProviderResolutionContext(delivery_targets=targets))

    def issued(self, *targets):
        return self.resolve(*targets, domains=["shop.example.test", "*.shop.example.test"], renewal_window_days=30)

    def test_it_is_no_consumer_and_is_handed_addressing_alone(self):
        """As a consumer it would be probed for a certificate it never serves,
        and any other member of a publication would be content an operator's
        declaration chose."""

        resolved = self.issued(self.PROXY, self.VAULT)

        self.assertEqual([consumer["kind"] for consumer in resolved["consumers"]], ["npm"])
        (publication,) = resolved["publish_to"]
        self.assertEqual(set(publication), {"kind", "name", "connection_ref", "vault", "item"})

    def test_a_certificate_with_nothing_to_record_or_nowhere_to_serve_is_refused(self):
        with self.assertRaisesRegex(ValueError, "has no install target"):
            self.issued(self.VAULT)
        # One HQ did not issue has no observed facts to publish.
        with self.assertRaisesRegex(ValueError, "cannot be recorded in 1Password"):
            self.resolve(self.VAULT, kind="tls.uploaded_certificate")

    def test_a_setting_its_kind_of_target_never_reads_is_refused(self):
        for target, changed, refusal in (
            (self.VAULT, {"verify_domains": ["shop.example.test"]}, "never serves"),
            (self.VAULT, {"item": ""}, "needs a vault and an item"),
            (self.PROXY, {"vault": "An Example Vault"}, "only a 1Password target takes"),
        ):
            with self.subTest(refusal), self.assertRaisesRegex(ValueError, refusal):
                TLSDeliveryTargetSpec(**{**target, **changed})

    def test_a_shared_host_with_no_list_is_left_to_its_account(self):
        """Never every name the certificate covers, which would name domains
        the account does not host."""

        (consumer,) = self.issued({**self.PROXY, "kind": "cpanel"})["consumers"]

        self.assertEqual(consumer["install_domains"], [])
